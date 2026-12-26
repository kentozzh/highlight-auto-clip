"""Offline tests of publication, polling, and single-export repair."""
import hashlib
from io import BytesIO
import os

import pytest

from clipper import batch
from clipper.store import Store, published_file
from test_quality_gate import Reviewer, pick, pipeline, story, verdict


def output(tmp_path):
    store = Store(tmp_path / "jobs")
    identifier = store.create_batch([("episode.mp4", BytesIO(b"raw"))], {"highlight"}, 1)
    job = store.claim_next()
    store.record(job.id, "decision", {"state": "ready", "data": {"highlights": [{"title": "Reply"}]}})
    path = job.workdir / "1-highlight.mp4"
    path.write_bytes(b"original")
    return store, identifier, job, path


def test_snapshot_and_download_cache_by_file_version(tmp_path, monkeypatch):
    store, identifier, job, path = output(tmp_path)
    calls = []
    digest = hashlib.file_digest

    def count(stream, algorithm):
        calls.append(stream.name)
        return digest(stream, algorithm)

    monkeypatch.setattr(hashlib, "file_digest", count)
    record = published_file(path)
    assert record == dict(state="ready", path=str(path), sha256=hashlib.sha256(b"original").hexdigest(),
                          size_bytes=8, mtime_ns=path.stat().st_mtime_ns)
    store.record(job.id, "export/1/highlight", record)
    store.record(job.id, "result", {"state": "completed"})
    for _ in range(3):
        assert store.ready_output(job.id, "highlight", 1) == path
        assert store.snapshot(identifier)["ready_count"] == 1
    assert len(calls) == 1
    replacement = path.with_suffix(".tmp")
    replacement.write_bytes(b"original")
    replacement.replace(path)
    assert store.ready_output(job.id, "highlight", 1) == path
    assert store.snapshot(identifier)["state"] == "completed"
    assert len(calls) == 2
    path.write_bytes(b"bad")
    assert store.ready_output(job.id, "highlight", 1) is None
    assert store.snapshot(identifier)["retryable"]
    assert len(calls) == 2


def test_same_size_rewrite_with_original_mtime_is_detected(tmp_path):
    store, identifier, job, path = output(tmp_path)
    record = published_file(path)
    store.record(job.id, "export/1/highlight", record)
    store.record(job.id, "result", {"state": "completed"})
    assert store.ready_output(job.id, "highlight", 1) == path
    path.write_bytes(b"modified")
    os.utime(path, ns=(path.stat().st_atime_ns, record["mtime_ns"]))
    assert path.stat().st_mtime_ns == record["mtime_ns"]
    assert store.ready_output(job.id, "highlight", 1) is None
    snap = store.snapshot(identifier)
    assert snap["state"] == "failed" and snap["retryable"]
    assert snap["highlights"][0]["outputs"]["highlight"]["download_path"] is None


def test_legacy_identity_and_publication_races(tmp_path):
    store, _, job, path = output(tmp_path)
    store.record(job.id, "export/1/highlight", dict(state="ready", path=str(path)))
    assert store.ready_output(job.id, "highlight", 1) == path
    record = published_file(path)
    path.write_bytes(b"")
    with pytest.raises(ValueError):
        published_file(path)
    path.write_bytes(b"short")
    with pytest.raises(ValueError, match="changed before publication"):
        store.record(job.id, "export/1/highlight", record)
    assert store.ready_output(job.id, "highlight", 1) is None


def test_integrity_repair_reuses_selection_without_model_calls(pipeline, monkeypatch):
    store, job, renders = pipeline(story((2000, 8000), (12000, 22000)), 2, {"highlight", "prefixed"})
    model = Reviewer([pick(1, 2000, 8000), pick(2, 12000, 22000)],
                     verdict(title="first"), verdict(title="second"))
    batch.run_batch(job, store, model)
    assert store.snapshot(job.batch_id)["ready_count"] == 4
    before = store.checkpoint(job.id, "decision")
    damaged = store.ready_output(job.id, "prefixed", 2)
    contents = damaged.read_bytes()
    damaged.write_bytes(b"x" * len(contents))
    status = store.snapshot(job.batch_id)
    assert status["state"] == "partial" and status["retryable"]
    assert status["ready_count"] == 3
    assert status["highlights"][1]["outputs"]["prefixed"]["download_path"] is None
    assert store.retry(job.batch_id)
    retry = store.claim_next()
    monkeypatch.setattr(model, "ask", lambda *a, **kw: pytest.fail("unexpected model request"))
    renders.clear()
    batch.run_batch(retry, store, model)
    assert len(renders) == 1
    assert damaged.read_bytes() == contents
    assert store.checkpoint(job.id, "decision") == before
    result = store.snapshot(job.batch_id)
    assert result["state"] == "completed" and result["ready_count"] == 4
    assert result["timings"]["exports"]["highlight"]["reused"] == 2
    assert result["timings"]["exports"]["prefixed"]["reused"] == 1
    assert not store.retry(job.batch_id)
