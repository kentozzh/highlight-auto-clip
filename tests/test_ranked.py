import time
import subprocess
from io import BytesIO

import pytest
from fastapi.testclient import TestClient

from clipper.media import probe
from clipper.web import create_app
from clipper import batch
from clipper.store import Store
from clipper.selection import Screening


def reviewed(title):
    return Screening(title=title, matches_event=True, missing_payoff=False, broken_speech=False,
                     misleading=False, missing_referent=False, abrupt_audio=False, requires_backstory=False,
                     opening=4, conflict=4, ending=4, comment="Reaction complete.")


def first_pixel(path, seconds):
    return subprocess.check_output([
        "ffmpeg", "-v", "error", "-ss", str(seconds), "-i", str(path), "-frames:v", "1",
        "-vf", "crop=8:8,scale=1:1", "-pix_fmt", "gray", "-f", "rawvideo", "-",
    ])[0]


def test_cross_episode_winner_and_first_episode_tail(tmp_path, marked_episode):
    calls = []
    second = tmp_path / "inverted.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(marked_episode), "-vf", "negate,scale=48:64",
                    "-an", "-c:v", "libx264", str(second)], check=True)

    class Cloud:
        def ask(self, prompt, media, schema):
            calls.append((schema.__name__, prompt))
            if schema is Screening:
                duration = probe(media[0]).duration_ms
                assert duration in (600, 800)
                return reviewed("Ending" if duration == 800 else "Crossing")
            if media:
                assert probe(media[0]).duration_ms == 4200
                return schema.model_validate({"characters": [], "dialogue": [], "scenes": [
                    {"id": "A", "span": {"start_ms": 2000, "end_ms": 2600},
                     "event": "crossing", "evidence": "turn"},
                    {"id": "B", "span": {"start_ms": 3000, "end_ms": 3800},
                     "event": "ending", "evidence": "wave"},
                ]})
            assert "crossing" in prompt and "ending" in prompt
            return schema.model_validate({"highlights": [
                {"event_id": "W0-S2", "anchor_id": "W0-S2"},
                {"event_id": "W0-S1", "anchor_id": "W0-S1"},
            ]})

    with TestClient(create_app(tmp_path / "jobs", Cloud())) as client:
        files = [("files", ("same.mp4", path.read_bytes())) for path in (marked_episode, second)]
        response = client.post("/batches", files=files, data={
            "variants": ["highlight", "prefixed"], "highlight_count": "2",
        })
        assert response.status_code == 202
        batch = response.json()["id"]
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            state = client.get("/batches/" + batch).json()
            if not (state["counts"]["queued"] or state["counts"]["running"]):
                break
            time.sleep(.05)
        assert state["counts"]["completed"] == 1, state
        assert [h["title"] for h in state["highlights"]] == ["Ending", "Crossing"]
        assert [h["first_episode"] for h in state["highlights"]] == [2, 1]
        for h, duration in zip(state["highlights"], [800, 600], strict=True):
            for variant, expected in [("highlight", duration), ("prefixed", duration + 2100)]:
                reply = client.get(h["outputs"][variant]["download_path"])
                assert reply.status_code == 200
                downloaded = tmp_path / "download.mp4"
                downloaded.write_bytes(reply.content)
                assert abs(probe(downloaded).duration_ms - expected) < 50
                if variant == "prefixed":
                    original = second if h["first_episode"] == 2 else marked_episode
                    assert abs(first_pixel(downloaded, duration / 1000 + .2) - first_pixel(original, .2)) < 8
                if h["title"] == "Crossing":
                    assert abs(first_pixel(downloaded, .3) - first_pixel(second, .2)) < 8
    assert [name for name, _ in calls] == ["Story", "Shortlist", "Screening", "Screening"]


@pytest.mark.parametrize("count", ["0", "-1", "2.5", "abc"])
def test_reject_invalid_count(tmp_path, count):
    with TestClient(create_app(tmp_path, object())) as client:
        assert client.post("/batches", files={"files": ("a.mp4", b"x")},
                           data={"variants": "highlight", "highlight_count": count}).status_code == 422


def test_long_timeline_ranks_all_windows_and_resumes_missing_file(tmp_path, marked_episode, monkeypatch):
    monkeypatch.setattr(batch, "_WINDOW_MS", 1100)
    calls = []

    class Cloud:
        def ask(self, prompt, media, schema):
            calls.append(schema.__name__)
            if schema is Screening:
                assert media[0].is_file()
                return reviewed("事件 " + str(len(calls)))
            if media:
                spans = [(100, 400), (600, 900)] if len(calls) == 1 else [(0, 200), (500, 800)]
                return schema.model_validate({"characters": [], "dialogue": [], "scenes": [
                    {"id": f"S{i}", "span": {"start_ms": a, "end_ms": b},
                     "event": f"event{len(calls)}", "evidence": "reaction"}
                    for i, (a, b) in enumerate(spans, 1)]})
            assert all(word in prompt for word in ("event1", "event2", "W1100-S1"))
            return schema.model_validate({"highlights": [
                {"event_id": key} for key in ("W1100-S1", "W1100-S2", "W0-S1", "W0-S2")],
                "shortage_reason": "素材仅有四个独立事件"})

    store = Store(tmp_path / "jobs")
    batch_id = store.create_batch([("one.mp4", BytesIO(marked_episode.read_bytes()))], {"highlight"}, 5)
    job = store.claim_next()
    batch.run_batch(job, store, Cloud())
    result = store.snapshot(batch_id)
    assert result["state"] == "partial" and "素材仅有四个独立事件" in result["error"]
    assert [item["start_ms"] for item in result["highlights"]] == [1100, 1600, 100, 600]
    kept = store.ready_output(job.id, "highlight", 1)
    stamp = kept.stat().st_mtime_ns
    store.ready_output(job.id, "highlight", 2).unlink()
    batch.run_batch(job, store, Cloud())
    assert kept.stat().st_mtime_ns == stamp
    assert store.ready_output(job.id, "highlight", 2).is_file()
    assert calls == ["Story", "Story", "Shortlist"] + ["Screening"] * 4
