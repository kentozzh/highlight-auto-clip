import stat
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from clipper import web
from clipper.store import Store


def submit(store, ranked=True):
    return store.create_batch([("a.mp4", BytesIO(b"first")), ("b.mov", iter([b"second"]))],
                              {"highlight"}, 1 if ranked else None, force=False)


@pytest.mark.parametrize("state", ["completed", "partial", "failed"])
def test_terminal_cleanup_preserves_only_delivered_media_and_history(tmp_path, state):
    store = Store(tmp_path / "jobs", auto_cleanup=True)
    batch = submit(store)
    job = store.claim_next()
    assert [p.read_bytes() for p in job.sources] == [b"first", b"second"]
    if state != "failed":
        item = {"first_episode": 1, "last_episode": 1}
        store.record(job.id, "decision", {"data": {"highlights": [item]}})
        staged = job.workdir / "1-highlight.mp4"
        staged.write_bytes(b"official")
        delivered = store.deliver(job, staged, item, 1, "highlight", False)
        store.record(job.id, "export/1/highlight", {"state": "ready", "path": str(delivered)})
    temp = job.workdir / "tmp12345678"
    temp.mkdir()
    (temp / "proxy.mp4").write_bytes(b"private")
    for name in ["merged.mp4", "2-prefixed.mp4", f"previous-{uuid4().hex}.mp4", ".export-test.mp4"]:
        (job.workdir / name).write_bytes(b"discard")
    store.record(job.id, "result", {"state": state, "retryable": state != "completed"})
    assert not any(p.exists() for p in job.sources)
    assert not (store.root / batch).exists()
    assert store.history(20, 0)["batches"][0]["cleanup_status"] == "cleaned"
    assert not store.retry(batch)
    if state != "failed":
        assert store.ready_output(job.id, "highlight", 1).read_bytes() == b"official"
    assert (submit(store) == batch) is (state == "completed")


def test_whole_batch_barrier_and_old_work_exports(tmp_path):
    store = Store(tmp_path, auto_cleanup=True)
    batch = submit(store, ranked=False)
    first = store.claim_next()
    path = first.workdir / "highlight.mp4"
    path.write_bytes(b"keep")
    store.record(first.id, "export/highlight", {"state": "ready", "path": str(path)})
    store.record(first.id, "result", {"state": "completed"})
    store.recover_cleanup()
    assert first.source.exists() and store.snapshot(batch)["counts"]["queued"]
    second = store.claim_next()
    store.recover_cleanup()
    assert first.source.exists() and second.source.exists()
    store.record(second.id, "result", {"state": "failed"})
    assert not first.source.exists() and not second.source.exists()
    assert store.ready_output(first.id, "highlight") == path


def test_startup_legacy_and_interrupted_upload(tmp_path):
    old = Store(tmp_path)
    batch = submit(old)
    job = old.claim_next()
    path = job.workdir / "1-highlight.mp4"
    path.write_bytes(b"keep")
    old.record(job.id, "export/1/highlight", {"state": "ready", "path": str(path)})
    old.record(job.id, "result", {"state": "partial"})
    upload = uuid4().hex
    with old._connect() as db:
        db.execute("INSERT INTO media_cleanup VALUES (?, 'uploading')", (upload,))
    orphan = tmp_path / upload / uuid4().hex / "source.mp4"
    orphan.parent.mkdir(parents=True)
    orphan.write_bytes(b"interrupted")
    other = tmp_path / "source.mp4"
    other.write_bytes(b"unrelated")
    with TestClient(web.create_app(tmp_path, object())) as client:
        assert client.get(f"/batches/{batch}").json()["cleanup_status"] == "cleaned"
        assert client.get(f"/episodes/{job.id}/outputs/1/highlight").content == b"keep"
    assert not job.source.exists() and not orphan.exists() and other.exists()


def test_locked_source_is_retried(tmp_path, monkeypatch):
    store = Store(tmp_path, auto_cleanup=True)
    batch = submit(store)
    job = store.claim_next()
    unlink = Path.unlink

    def busy(path, *args, **kwargs):
        if path == job.source:
            raise PermissionError("busy")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", busy)
        store.record(job.id, "result", {"state": "failed", "retryable": True})
    assert store.snapshot(batch)["cleanup_status"] == "pending"
    assert job.source.exists() and not job.sources[1].exists()
    assert not store.retry(batch)
    store.retry_cleanup()
    assert store.snapshot(batch)["cleanup_status"] == "cleaned"
    assert not any(p.exists() for p in job.sources)


def test_disk_guard(tmp_path, monkeypatch):
    with TestClient(web.create_app(tmp_path, object())) as client:
        monkeypatch.setattr(web.shutil, "disk_usage", lambda p: SimpleNamespace(free=1))
        for endpoint in ("/batches", "/batches/urls", "/batches/xlsx"):
            assert client.post(endpoint).status_code == 507
        assert client.get("/api/batches").json()["total"] == 0


def test_interrupted_stream_is_cleaned_before_returning_error(tmp_path):
    def interrupted():
        yield b"partial download"
        raise ConnectionError("broken")

    store = Store(tmp_path, auto_cleanup=True)
    with pytest.raises(ConnectionError, match="broken"):
        store.create_batch([("a.mp4", interrupted())], {"highlight"}, 1)
    assert not any(p.is_dir() for p in tmp_path.iterdir())
    assert store.history(20, 0)["total"] == 0


def test_reparse_point_is_not_traversed(tmp_path, monkeypatch):
    store = Store(tmp_path, auto_cleanup=True)
    batch = submit(store)
    job = store.claim_next()
    external = job.workdir / "merged.mp4"
    external.write_bytes(b"external")
    original = Path.lstat

    def reparse(path):
        if path == job.workdir:
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return original(path)

    monkeypatch.setattr(Path, "lstat", reparse)
    store.record(job.id, "result", {"state": "failed"})
    assert external.read_bytes() == b"external"
    assert store.snapshot(batch)["cleanup_status"] == "pending"
    assert not any(p.exists() for p in job.sources)
