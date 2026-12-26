from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Barrier

import pytest

from clipper.store import Store


def test_duplicate_names_keep_upload_order(tmp_path):
    store = Store(tmp_path)
    batch = store.create_batch([("ep.mp4", BytesIO(b"A")), ("ep.mp4", BytesIO(b"B"))], {"highlight"})

    first, second = store.claim_next(), store.claim_next()

    assert first.id != second.id
    assert first.source.read_bytes() == b"A"
    assert second.source.read_bytes() == b"B"
    assert [e["id"] for e in store.snapshot(batch)["episodes"]] == [first.id, second.id]
    assert store.snapshot(batch)["counts"]["running"] == 2


@pytest.mark.parametrize(("files", "variants"), [([], {"highlight"}), ([("ep.mp4", BytesIO(b"A"))], set())])
def test_rejects_empty_batches(tmp_path, files, variants):
    store = Store(tmp_path)
    existing = set(tmp_path.iterdir())
    with pytest.raises(ValueError):
        store.create_batch(files, variants)

    assert set(tmp_path.iterdir()) == existing
    assert store.claim_next() is None


def test_concurrent_claims_assign_job_once(tmp_path):
    stores = [Store(tmp_path), Store(tmp_path)]
    batch = stores[0].create_batch([("ep.mp4", BytesIO(b"A"))], {"highlight"})
    synchronized = Barrier(2)

    def claim(store):
        synchronized.wait(timeout=5)
        return store.claim_next()

    with ThreadPoolExecutor(max_workers=2) as pool:
        claimed = [job for job in pool.map(claim, stores) if job is not None]

    assert len(claimed) == 1
    assert claimed[0].batch_id == batch


def test_stream_failure_discards_partial_batch(tmp_path):
    class Interrupted(BytesIO):
        def read(self, size=-1):
            if self.tell():
                raise OSError("upload interrupted")
            return super().read(1)

    store = Store(tmp_path)
    existing = set(tmp_path.rglob("*"))
    with pytest.raises(OSError, match="upload interrupted"):
        store.create_batch([("ep.mp4", BytesIO(b"A")), ("ep.mp4", Interrupted(b"B"))], {"highlight"})

    assert store.claim_next() is None
    assert set(tmp_path.rglob("*")) == existing


def test_interrupted_jobs_requeue_once_and_keep_checkpoints(tmp_path):
    store = Store(tmp_path)
    batch = store.create_batch([("ep.mp4", BytesIO(b"A"))], {"highlight"})
    job = store.claim_next()
    store.record(job.id, "narrative", {"duration_ms": 12})
    store.record(job.id, "decision", {"labels": ["review"]})

    reopened = Store(tmp_path)
    assert reopened.requeue_interrupted() == 1
    assert reopened.requeue_interrupted() == 0
    assert reopened.snapshot(batch)["episodes"][0]["state"] == "queued"
    assert reopened.claim_next() == job
    assert reopened.claim_next() is None
    assert reopened.checkpoint(job.id, "narrative") == {"duration_ms": 12}
    assert reopened.snapshot(batch)["episodes"][0]["labels"] == ["review"]


def test_verified_output_is_available_during_other_variant_and_stays_with_its_episode(tmp_path):
    store = Store(tmp_path)
    batch = store.create_batch(
        [("ep.mp4", BytesIO(b"A")), ("ep.mp4", BytesIO(b"B"))], {"highlight", "prefixed"}
    )
    first, second = store.claim_next(), store.claim_next()
    path = first.workdir / "highlight.mp4"
    path.write_bytes(b"verified")
    assert store.ready_output(first.id, "highlight") is None
    store.record(first.id, "export/highlight", {"state": "ready", "path": str(path)})
    store.record(first.id, "export/prefixed", {"state": "running"})

    assert store.ready_output(first.id, "highlight") == path
    assert store.ready_output(second.id, "highlight") is None
    with pytest.raises(ValueError):
        store.record(second.id, "export/highlight", {"state": "ready", "path": str(path)})
    assert store.ready_output(second.id, "highlight") is None

    store.record(first.id, "export/prefixed", {"state": "failed", "error": "cannot export"})
    store.record(first.id, "result", {"state": "partial"})
    snapshot = store.snapshot(batch)
    assert snapshot["counts"]["partial"] == 1
    assert snapshot["episodes"][0]["outputs"] == {
        "highlight": {"state": "ready", "error": None, "download_path": f"/episodes/{first.id}/outputs/highlight"},
        "prefixed": {"state": "failed", "error": "cannot export", "download_path": None},
    }
    assert store.ready_output(first.id, "prefixed") is None
    path.unlink()
    assert store.ready_output(first.id, "highlight") is None


@pytest.mark.parametrize("replace", [False, True], ids=["truncate", "replace"])
def test_changed_published_output_loses_download_link(tmp_path, replace):
    store = Store(tmp_path)
    batch = store.create_batch([("episode.mp4", BytesIO(b"A"))], {"highlight"})
    job = store.claim_next()
    path = job.workdir / "highlight.mp4"
    path.write_bytes(b"verified")
    store.record(job.id, "export/highlight", {"state": "ready", "path": str(path)})
    assert store.ready_output(job.id, "highlight") == path

    if replace:
        replacement = path.with_suffix(".tmp")
        replacement.write_bytes(b"modified")
        replacement.replace(path)
    else:
        path.write_bytes(b"bad")

    assert store.ready_output(job.id, "highlight") is None
    output = store.snapshot(batch)["episodes"][0]["outputs"]["highlight"]
    assert output["state"] == "failed"
    assert output["download_path"] is None


def test_retry_only_requeues_ranked_job_with_unavailable_outputs(tmp_path):
    store = Store(tmp_path)
    batch = store.create_batch([("a.mp4", BytesIO(b"A"))], {"highlight", "prefixed"}, 1)
    job = store.claim_next()
    store.record(job.id, "decision", {"state": "ready", "data": {"highlights": [
        {"title": "重逢", "labels": ["建议复看"]},
    ]}})
    paths = []
    for variant in sorted(job.variants):
        path = job.workdir / f"{variant}.mp4"
        path.write_bytes(b"verified")
        paths.append(path)
        store.record(job.id, f"export/1/{variant}", {"state": "ready", "path": str(path)})
    store.record(job.id, "result", {"state": "completed", "retryable": False})
    assert not store.retry(batch)
    assert store.claim_next() is None

    paths[0].unlink()
    snapshot = store.snapshot(batch)
    assert snapshot["state"] == "partial" and snapshot["counts"]["partial"] == 1
    assert snapshot["ready_count"] == 1 and snapshot["output_count"] == 2
    assert snapshot["retryable"] and snapshot["highlights"][0]["labels"] == ["建议复看"]
    paths[1].write_bytes(b"changed")
    snapshot = store.snapshot(batch)
    assert snapshot["state"] == "failed" and snapshot["counts"]["failed"] == 1
    assert snapshot["ready_count"] == 0 and snapshot["retryable"]
    assert store.retry(batch)
    assert not store.retry(batch)
    assert store.claim_next() == job
    assert not store.retry(batch)
    assert store.checkpoint(job.id, "decision")["state"] == "ready"


@pytest.mark.parametrize("has_issues", [False, True])
def test_only_technical_failures_are_retryable_when_all_selected_files_are_ready(tmp_path, has_issues):
    store = Store(tmp_path)
    batch = store.create_batch([("a.mp4", BytesIO(b"A"))], {"highlight"}, 2)
    job = store.claim_next()
    issues = ["第 2 窗分析失败"] if has_issues else []
    store.record(job.id, "decision", {"state": "ready", "data": {
        "highlights": [{"title": "重逢"}], "issues": issues, "shortage_reason": "独立事件不足",
    }})
    path = job.workdir / "out.mp4"
    path.write_bytes(b"verified")
    store.record(job.id, "export/1/highlight", {"state": "ready", "path": str(path)})
    store.record(job.id, "result", {"state": "partial", "retryable": has_issues})
    snapshot = store.snapshot(batch)
    assert snapshot["issues"] == issues
    assert snapshot["retryable"] is has_issues
    assert store.retry(batch) is has_issues
    assert store.ready_output(job.id, "highlight", 1) == path


def test_zero_selection_due_to_no_events_does_not_offer_a_retry(tmp_path):
    store = Store(tmp_path)
    batch = store.create_batch([("a.mp4", BytesIO(b"A"))], {"highlight"}, 1)
    job = store.claim_next()
    store.record(job.id, "decision", {"state": "ready", "data": {
        "highlights": [], "shortage_reason": "没有可剪辑的事件",
    }})
    store.record(job.id, "result", {"state": "failed"})
    assert not store.snapshot(batch)["retryable"]
    assert not store.retry(batch)


def test_invalid_work_directory_fails_only_one_job(tmp_path):
    store = Store(tmp_path)
    broken = store.create_batch([("a.mp4", BytesIO(b"A"))], {"highlight"}, 1)
    valid = store.create_batch([("b.mp4", BytesIO(b"B"))], {"highlight"}, 1)
    folder = next((tmp_path / broken).glob("*/work"))
    folder.rmdir()
    folder.write_bytes(b"unrelated file")
    assert store.claim_next().batch_id == valid
    status = store.snapshot(broken)
    assert status["state"] == "failed" and status["retryable"]
    assert "目录" in status["error"]
    assert folder.read_bytes() == b"unrelated file"
    folder.unlink()
    assert store.retry(broken)
    job = store.claim_next()
    assert job.batch_id == broken and job.workdir.is_dir()
