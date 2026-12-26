import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient

from clipper import web
from clipper.narrative import Story
from clipper.selection import Nomination, Shortlist, Screening


class Viewer:
    def ask(self, prompt, media, schema):
        if schema is Shortlist:
            return Shortlist(highlights=[Nomination(event_id="W0-S1")])
        if schema is Screening:
            assert len(media) == 1 and media[0].is_file()
            return schema(title="转折", matches_event=True, missing_payoff=False,
                          broken_speech=False, misleading=False, missing_referent=False,
                          abrupt_audio=False, requires_backstory=False, opening=4, conflict=4,
                          ending=4, comment="visible reaction")
        assert schema is Story
        return schema.model_validate({"characters": [], "dialogue": [], "scenes": [
            {"id": "S", "span": {"start_ms": 0, "end_ms": 1000}, "event": "reaction", "evidence": "turn"}
        ]})


def submit(client, contents, variants):
    return client.post("/batches", files=[("files", ("episode.mp4", content, "video/mp4"))
                                         for content in contents], data={"variants": variants})


def finished(client, batch):
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        data = client.get("/batches/" + batch).json()
        if not (data["counts"]["running"] or data["counts"]["queued"] or data.get("cleanup_status") == "pending"):
            return data
        time.sleep(.05)
    pytest.fail("Batch did not finish")


@pytest.mark.parametrize("variants,count", [(["highlight"], 1), (["prefixed"], 1),
                                           (["highlight", "prefixed"], 2)])
def test_formats(tmp_path, marked_episode, variants, count):
    with TestClient(web.create_app(tmp_path, Viewer())) as client:
        response = submit(client, [marked_episode.read_bytes()] * 3, variants)
        assert response.status_code == 202
        snapshot = finished(client, response.json()["id"])
        assert snapshot["state"] == "completed", snapshot
        episodes = snapshot["highlights"]
        outputs = [out for e in episodes for out in e["outputs"].values()]
        assert len(outputs) == count
        for ep in episodes:
            assert set(ep["outputs"]) == set(variants)
            for out in ep["outputs"].values():
                result = client.get(out["download_path"])
                assert result.status_code == 200 and b"ftyp" in result.content[:32]


def test_empty_selection(tmp_path):
    with TestClient(web.create_app(tmp_path, Viewer())) as client:
        assert submit(client, [b"test"], []).status_code == 422
        assert submit(client, [b""], ["highlight"]).status_code == 422
        assert not list(tmp_path.glob("*/"))


def test_simultaneous_uploads_and_restart(tmp_path, monkeypatch):
    release = Event()
    entered = Event()

    def run(job, store, model):
        entered.set()
        release.wait(10)
        if job.source.read_bytes() == b"bad":
            raise RuntimeError("bad episode")
        store.record(job.id, "result", {"state": "completed"})

    monkeypatch.setattr(web, "run_batch", run)
    app = web.create_app(tmp_path, Viewer(), limit=1)
    with TestClient(app) as client, ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(lambda content: submit(client, [content], ["highlight"]), [b"ok", b"bad"]))
        assert all(r.status_code == 202 for r in responses)
        assert entered.wait(5)
        ids = [r.json()["id"] for r in responses]
        states = [client.get("/batches/" + batch).json() for batch in ids]
        assert sorted(ep["state"] for ep in states) == ["queued", "running"]
        assert client.get(f"/episodes/{states[0]['job_id']}/outputs/1/highlight").status_code == 404
        release.set()
        assert [finished(client, batch)["state"] for batch in ids] == ["completed", "failed"]
        scheduler = app.state.scheduler
    with TestClient(app):
        assert app.state.scheduler is scheduler


def test_restart_waits_for_timed_out_workers(tmp_path, monkeypatch, caplog):
    from clipper import scheduler

    started, release = Event(), Event()

    def slow(job, store, model):
        started.set()
        release.wait(10)
        store.record(job.id, "result", {"state": "completed"})

    monkeypatch.setattr(web, "run_batch", slow)
    monkeypatch.setattr(scheduler, "_SHUTDOWN_GRACE_SECONDS", 0.05)
    app = web.create_app(tmp_path, Viewer(), limit=1)
    try:
        with TestClient(app) as client:
            batch = submit(client, [b"one"], ["highlight"]).json()["id"]
            assert started.wait(5)
        with pytest.raises(RuntimeError, match="still stopping"), TestClient(app):
            pass
        assert "before restarting" in caplog.text
    finally:
        release.set()
    deadline = time.monotonic() + 5
    while not app.state.scheduler.stop() and time.monotonic() < deadline:
        time.sleep(.01)
    with TestClient(app) as client:
        assert finished(client, batch)["state"] == "completed"


def test_corrupt_episode_is_reported_without_losing_valid_highlights(tmp_path, marked_episode):
    with TestClient(web.create_app(tmp_path, Viewer())) as client:
        video = marked_episode.read_bytes()
        batch = submit(client, [video, b"invalid media", video], ["highlight"]).json()["id"]
        result = finished(client, batch)
        assert result["state"] == "partial"
        assert any("第 2 集" in issue for issue in result["issues"])
        assert len(result["highlights"]) == 1
        item = result["highlights"][0]
        assert item["first_episode"] == item["last_episode"] == 1
        assert client.get(item["outputs"]["highlight"]["download_path"]).status_code == 200


def test_failed_batch_requires_new_submission(tmp_path, monkeypatch):
    jobs = []
    release = Event()

    def run(job, store, model):
        jobs.append(job)
        if len(jobs) == 1:
            raise TimeoutError("model timeout")
        assert release.wait(10)
        store.record(job.id, "decision", {"state": "ready", "data": {
            "highlights": [{"title": "转折", "first_episode": 1, "last_episode": 1}],
        }})
        path = job.workdir / "out.mp4"
        path.write_bytes(job.source.read_bytes())
        store.record(job.id, "export/1/highlight", {"state": "ready", "path": str(path)})
        store.record(job.id, "result", {"state": "completed"})

    monkeypatch.setattr(web, "run_batch", run)
    with TestClient(web.create_app(tmp_path, Viewer())) as client, ThreadPoolExecutor(2) as pool:
        assert client.post("/batches/missing/retry").status_code == 404
        batch = submit(client, [b"video"], ["highlight"]).json()["id"]
        failed = finished(client, batch)
        assert not failed["retryable"] and failed["state"] == "failed"
        assert not jobs[0].source.exists() and "timeout" in failed["error"]
        url = f"/batches/{batch}/retry"
        try:
            replies = list(pool.map(client.post, [url, url]))
            assert all(reply.status_code == 202 and reply.json()["id"] == batch for reply in replies)
            assert not any(reply.json()["queued"] for reply in replies)
            replacement = submit(client, [b"video"], ["highlight"]).json()["id"]
            assert replacement != batch
        finally:
            release.set()
        state = finished(client, replacement)
        assert state["state"] == "completed" and not state["retryable"]
        assert client.post(url).json()["queued"] is False
        assert len(jobs) == 2 and jobs[0] != jobs[1]
        assert not jobs[1].source.exists()


def test_missing_output_after_cleanup_requires_resubmission(tmp_path, marked_episode):
    viewer = Viewer()
    app = web.create_app(tmp_path, viewer)
    with TestClient(app) as client:
        batch = submit(client, [marked_episode.read_bytes()], ["highlight", "prefixed"]).json()["id"]
        first = finished(client, batch)
        assert first["state"] == "completed", first
        job = first["job_id"]
        kept = app.state.store.ready_output(job, "highlight", 1)
        stamp = kept.stat().st_mtime_ns
        lost = app.state.store.ready_output(job, "prefixed", 1)
        lost.unlink()

        assert not client.post(f"/batches/{batch}/retry").json()["queued"]
        assert not finished(client, batch)["retryable"]
        replacement = submit(client, [marked_episode.read_bytes()], ["highlight", "prefixed"]).json()["id"]
        assert replacement != batch
        repaired = finished(client, replacement)
        assert repaired["state"] == "completed" and repaired["ready_count"] == 2, repaired
        assert repaired["job_id"] != job and kept.stat().st_mtime_ns == stamp
        assert app.state.store.ready_output(job, "prefixed", 1) is None


def test_cleaned_batch_stays_closed_after_restart(tmp_path, marked_episode, monkeypatch):
    viewer = Viewer()
    app = web.create_app(tmp_path, viewer)
    with TestClient(app) as client:
        batch = submit(client, [marked_episode.read_bytes()], ["highlight", "prefixed"]).json()["id"]
        first = finished(client, batch)
        assert first["state"] == "completed"
        job = first["job_id"]
        store = app.state.store
        decision = store.checkpoint(job, "decision")
        files = [store.ready_output(job, variant, 1) for variant in first["variants"]]
    for path in files:
        path.unlink()
    files[0].parent.rmdir()

    repeated = Event()

    def unexpected_call(*args, **kwargs):
        repeated.set()
        raise AssertionError("Recovery must not repeat paid stages")

    monkeypatch.setattr(viewer, "ask", unexpected_call)
    restarted = web.create_app(tmp_path, viewer)
    with TestClient(restarted) as client:
        assert not client.get(f"/batches/{batch}").json()["retryable"]
        assert not client.post(f"/batches/{batch}/retry").json()["queued"]
        repaired = finished(client, batch)
        assert not repeated.is_set()
        assert repaired["state"] == "failed" and repaired["ready_count"] == 0, repaired
        assert not any(path.exists() for path in files)
        assert restarted.state.store.checkpoint(job, "decision") == decision
