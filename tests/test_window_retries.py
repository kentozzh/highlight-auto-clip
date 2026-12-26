"""Ensure that only completed local video data are shared by story retries."""
from io import BytesIO
from subprocess import TimeoutExpired

import pytest

from clipper import batch, model, runner
from clipper.media import Span
from clipper.narrative import InvalidStoryEvidence, Narrative, Story
from clipper.store import Store
from clipper.timeline import Timeline, Track


@pytest.mark.parametrize("error", ["render", "evidence", "permanent"])
def test_window_retries_have_private_limited_lifetime(tmp_path, monkeypatch, error):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "local")
    monkeypatch.setattr(runner, "sleep", lambda seconds: None)
    store = Store(tmp_path / "jobs")
    store.create_batch([("episode.mp4", BytesIO(b"source"))], {"highlight"}, 1)
    job = store.claim_next()
    client = model.QwenModel()
    client.begin_batch()
    worker = batch.Batch(job, store, client)
    worker.timeline = Timeline(tracks=[Track(number=1, start=0, end=20000, audio=True,
                                            width=64, height=48, origin=0)],
                               ends=[20000], subtitles=[], issues=[])
    renders, analyses, encodes = [], [], []

    def render(sources, timeline, window, draft, *, proxy):
        assert proxy
        renders.append(draft)
        if error == "render" and len(renders) == 1:
            draft.write_bytes(b"partial")
            raise TimeoutExpired("ffmpeg", 10)
        draft.write_bytes(b"verified")
        return draft

    def analyze(path, *args, **kwargs):
        assert path.read_bytes() == b"verified"
        analyses.append(path)
        assert client._media_parts([path], Story) == [{"data": "encoded"}]
        if error == "permanent" or (error == "evidence" and len(analyses) == 1):
            raise InvalidStoryEvidence("invalid span")
        return Narrative(duration_ms=10000, shots=[], scenes=[], dialogue=[], characters=[])

    def video(path, *args):
        encodes.append(path)
        return {"data": "encoded"}

    monkeypatch.setattr(batch, "render", render)
    monkeypatch.setattr(batch, "analyze", analyze)
    monkeypatch.setattr(model, "_video", video)
    result, _, failure = worker._record_window(Span(0, 10000))
    assert (result is None) == bool(failure) == (error == "permanent")
    assert len(renders) == (2 if error == "render" else 1)
    assert len(analyses) == {"render": 1, "evidence": 2, "permanent": 3}[error]
    assert len(encodes) == 1 and client.usage.get("media_cache_hits", 0) == len(analyses)-1
    assert not worker._window_dirs and not any(p.exists() for p in renders + analyses)
    assert client._local.story_media is None
    worker._record_window(Span(10000, 20000))
    assert len(encodes) == 2 and encodes[0].parent != encodes[1].parent


def test_window_upload_cache_checks_source_bytes_and_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "local")
    client = model.QwenModel()
    client.begin_batch()
    path = tmp_path / "source.mp4"
    path.write_bytes(b"first")
    monkeypatch.setattr(model, "_video", lambda path, *a: path.read_bytes())
    with client.story_media_cache():
        assert client._media_parts([path], Story) == [b"first"]
        assert client._media_parts([path], Story) == [b"first"]
        path.write_bytes(b"other")
        assert client._media_parts([path], Story) == [b"other"]
    assert client._media_parts([path], Story) == [b"other"]
    assert client.usage["media_cache_hits"] == 1 and client.usage["media_prepared"] == 3


def test_split_only_failed_window_on_retry_and_keep_completed_halves(tmp_path, monkeypatch):
    import httpx

    class TimeoutModel:
        model = "model"

        def __init__(self):
            self.usage = dict(requests=0, timeouts=0)

    monkeypatch.setattr(runner, "sleep", lambda seconds: None)
    monkeypatch.setenv("CLIPPER_PRODUCTION_QC", "1")
    store = Store(tmp_path / "jobs")
    store.create_batch([(str(i)+".mp4", BytesIO(b"x")) for i in range(3)], {"highlight"}, 1)
    job = store.claim_next()
    ends = [161967, 247101, 400000]
    layout = Timeline(tracks=[Track(number=i+1, start=a, end=b, audio=True, width=64, height=48, origin=0)
                              for i, (a,b) in enumerate(zip([0]+ends, ends))],
                      ends=ends, subtitles=[], issues=[])
    monkeypatch.setattr(batch, "index_sources", lambda _: layout)
    calls = []

    def read(self, win):
        calls.append(win)
        self.model.usage["requests"] += 1
        if win == Span(0, 240000):
            self.model.usage["timeouts"] += 1
            raise httpx.ReadTimeout("offline timeout")
        if win.start_ms == 161967 and calls.count(win) == 1:
            raise ValueError("second half interrupted")
        duration = win.end_ms-win.start_ms
        return Narrative(duration_ms=duration, shots=[Span(0,duration)], characters=[], dialogue=[],
                         scenes=[dict(id="S1", span=Span(0,duration), event="scene", evidence="seen")])

    monkeypatch.setattr(batch.Batch, "read_window", read)
    first = batch.Batch(job, store, TimeoutModel())
    assert first.analyze().runs == [Span(240000,400000)]
    assert calls == [Span(0,240000)]*3 + [Span(240000,400000)]
    assert not first.timings.get("split_windows")
    second = batch.Batch(job, store, TimeoutModel())
    assert second.analyze().runs == [Span(0,161967), Span(240000,400000)]
    assert second.timings["split_windows"] == [[0,161967,240000]]
    assert calls[4:] == [Span(0,161967), Span(161967,240000)]
    assert second.timings["cached_windows"] == 1
    third = batch.Batch(job, store, TimeoutModel())
    restored = third.analyze()
    assert calls[6:] == [Span(161967,240000)]
    assert restored.runs == [Span(0,400000)]
    assert restored.order == ["W0-S1", "W161967-S1", "W240000-S1"]
    final = batch.Batch(job, store, TimeoutModel())
    assert final.analyze().runs == restored.runs
    assert len(calls) == 7 and final.timings["cached_windows"] == 3
