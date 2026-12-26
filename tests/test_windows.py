from contextlib import contextmanager
from io import BytesIO
import threading

import pytest

from clipper import batch
from clipper.media import Span
from clipper.narrative import Narrative
from clipper.store import Store
from clipper.timeline import Timeline, Track
from clipper.windows import map_windows, worker_count


class Adapter:
    def __init__(self):
        self.transfer = object()
        self.local = threading.local()

    @property
    def usage(self):
        return dict(requests=getattr(self.local, "requests", 0))

    @contextmanager
    def window_context(self, transfer):
        assert transfer is self.transfer
        self.local.requests = 0
        yield


def test_default_is_three_only_for_thread_safe_adapters(monkeypatch):
    monkeypatch.delenv("CLIPPER_WINDOW_WORKERS", raising=False)
    assert worker_count(Adapter()) == 3
    assert worker_count(object()) == 1


def test_workers_bounded_and_windows_not_ordered_by_completion(monkeypatch):
    model = Adapter()
    monkeypatch.setenv("CLIPPER_WINDOW_WORKERS", "2")
    assert worker_count(model) == 2 and worker_count(object()) == 1
    early = threading.Event()
    together = threading.Barrier(2)
    lock = threading.Lock()
    done = []
    active = peak = 0

    def read(n):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(active, peak)
        if n < 2:
            together.wait(5)
        if n == 0:
            assert early.wait(5)
        with lock:
            done.append(n)
            active -= 1
        early.set()
        return n

    assert map_windows(model, range(6), read, 2) == list(range(6))
    assert peak == 2 and done[0] == 1


@pytest.mark.parametrize("invalid", ["0", "-1", "5", "1.5"])
def test_invalid_window_count_rejected_before_work(invalid, monkeypatch):
    monkeypatch.setenv("CLIPPER_WINDOW_WORKERS", invalid)
    with pytest.raises(ValueError, match="CLIPPER_WINDOW_WORKERS"):
        worker_count(Adapter())


def test_parallel_failure_keeps_evidence_gap_and_only_retries_failed_window(tmp_path, monkeypatch):
    store = Store(tmp_path/"jobs")
    store.create_batch([("movie.mp4", BytesIO(b"movie"))], {"highlight"}, 1)
    job = store.claim_next()
    model = Adapter()
    timeline = Timeline(tracks=[Track(number=1, start=0, end=30000, audio=False,
                                      width=64, height=48, origin=0)],
                        ends=[30000], subtitles=[], issues=[])
    monkeypatch.setattr(batch, "index_sources", lambda _: timeline)
    monkeypatch.setattr(batch, "_WINDOW_MS", 10000)
    monkeypatch.setenv("CLIPPER_WINDOW_WORKERS", "2")
    calls = []

    def read(self, window):
        calls.append(window.start_ms)
        model.local.requests = window.start_ms // 10000 + 1
        if window.start_ms == 10000 and calls.count(10000) == 1:
            raise ValueError("bad middle")
        return Narrative(duration_ms=10000, shots=[Span(0, 10000)], characters=[],
                         dialogue=[], scenes=[dict(id="A", span=Span(0, 10000),
                                                  event="reveal", evidence="line")])

    monkeypatch.setattr(batch.Batch, "read_window", read)
    ctrl = batch.Batch(job, store, model)
    evidence = ctrl.analyze()
    assert sorted(calls) == [0, 10000, 20000] and "bad middle" in ctrl.issues[0]
    assert evidence.runs == [Span(0, 10000), Span(20000, 30000)]
    assert [store.checkpoint(job.id, f"narrative/{n}")["usage"]["requests"]
            for n in (0, 10000, 20000)] == [1, 2, 3]
    again = batch.Batch(job, store, model)
    fixed = again.analyze()
    assert calls[3:] == [10000] and again.timings["cached_windows"] == 2
    assert fixed.runs == [Span(0, 30000)]
    assert fixed.order == ["W0-S1", "W10000-S1", "W20000-S1"]
