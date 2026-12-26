import subprocess
import sys
from collections import Counter
from contextlib import closing
from io import BytesIO
from threading import Event, Lock

import pytest

from clipper import runner, scheduler as scheduler_module
from clipper.editor import Decision
from clipper.media import Span
from clipper.narrative import Narrative
from clipper.scheduler import Scheduler
from clipper.store import Store


def add_batch(store, count, variants=None):
    return store.create_batch(
        [(f"{position}.mp4", BytesIO(b"source")) for position in range(count)],
        variants or {"highlight"},
    )


@pytest.mark.parametrize("across_batches,fail_second", [(False, False), (True, False), (False, True)])
def test_third_episode_starts_while_first_is_active(tmp_path, across_batches, fail_second):
    store = Store(tmp_path)
    batch = add_batch(store, 2 if across_batches else 3)
    first, second = (batch, 0), (batch, 1)
    third = (add_batch(store, 1), 0) if across_batches else (batch, 2)
    started = {key: Event() for key in (first, second, third)}
    finish = {key: Event() for key in started}
    lock = Lock()
    active = set()
    peak = 0

    def run(job):
        nonlocal peak
        key = job.batch_id, job.position
        with lock:
            active.add(key)
            peak = max(peak, len(active))
        started[key].set()
        try:
            assert finish[key].wait(5)
            if key == second and fail_second:
                raise ValueError("Unexpected episode failure")
            store.record(job.id, "result", {"state": "completed"})
        finally:
            with lock:
                active.remove(key)

    scheduler = Scheduler(store, run, limit=2)
    scheduler.start()
    try:
        assert started[first].wait(5)
        assert started[second].wait(5)
        finish[second].set()
        assert started[third].wait(5)
        with lock:
            assert active == {first, third}
            assert peak == 2
        if fail_second:
            row = store.snapshot(batch)["episodes"][1]
            assert row["state"] == "failed"
            assert "Unexpected episode failure" in row["error"]
    finally:
        for event in finish.values():
            event.set()
        scheduler.stop()


def test_notify_wakes_workers_when_batch_arrives(tmp_path):
    store = Store(tmp_path)
    empty_checked = Event()
    completed = Event()
    claim_next = store.claim_next

    def observe_claim():
        job = claim_next()
        if job is None:
            empty_checked.set()
        return job

    store.claim_next = observe_claim

    def run(job):
        store.record(job.id, "result", {"state": "completed"})
        completed.set()

    scheduler = Scheduler(store, run, limit=1)
    scheduler.start()
    try:
        assert empty_checked.wait(5)
        batch = add_batch(store, 1)
        scheduler.notify()
        assert completed.wait(5)
        assert store.snapshot(batch)["counts"]["completed"] == 1
    finally:
        scheduler.stop()


def test_restart_resumes_interrupted_episode_without_reexport(tmp_path, monkeypatch):
    store = Store(tmp_path)
    batch = add_batch(store, 1, {"highlight", "prefixed"})
    calls = Counter()
    interrupted = Event()
    completed = Event()
    span = Span(0, 1000)

    class Interrupted(BaseException):
        pass

    class Model:
        model = "test-model"

    def analyze(source, model):
        return Narrative(
            characters=[], dialogue=[], shots=[span], duration_ms=1000,
            scenes=[{"id": "S1", "span": span, "event": "Choice", "evidence": "Reaction"}],
        )

    def decide(source, narrative, model, workdir):
        return Decision(spans=[span], labels=[], candidates=[], reason="Choice")

    def export(source, spans, variant, output):
        calls[variant] += 1
        if variant == "prefixed" and calls[variant] == 1:
            raise Interrupted
        output.write_bytes(variant.encode())
        return output

    def run(job):
        try:
            runner.run_episode(job, store, Model())
        except Interrupted:
            interrupted.set()
        else:
            completed.set()

    monkeypatch.setattr(runner, "analyze", analyze)
    monkeypatch.setattr(runner, "select_highlight", decide)
    monkeypatch.setattr(runner, "export", export)
    scheduler = Scheduler(store, run, limit=1)
    scheduler.start()
    try:
        assert interrupted.wait(5)
    finally:
        scheduler.stop()
    row = store.snapshot(batch)["episodes"][0]
    assert row["state"] == "running"
    assert store.ready_output(row["id"], "highlight").read_bytes() == b"highlight"

    store = Store(tmp_path)
    scheduler = Scheduler(store, run, limit=1)
    scheduler.start()
    try:
        assert completed.wait(5)
    finally:
        scheduler.stop()
    assert calls == {"highlight": 1, "prefixed": 2}
    assert store.snapshot(batch)["episodes"][0]["state"] == "completed"


def test_limit_must_be_positive(tmp_path):
    with pytest.raises(ValueError):
        Scheduler(Store(tmp_path), lambda job: None, limit=0)


def test_stop_is_bounded_and_start_waits_for_old_workers(tmp_path, monkeypatch):
    monkeypatch.setattr(scheduler_module, "_SHUTDOWN_GRACE_SECONDS", 0)
    store = Store(tmp_path)
    batch = add_batch(store, 2)
    started = Event()
    release = Event()

    def run(job):
        started.set()
        assert release.wait(5)
        store.record(job.id, "result", {"state": "completed"})

    scheduler = Scheduler(store, run, limit=1)
    scheduler.start()
    try:
        assert started.wait(5)
        assert scheduler.stop() is False
        with pytest.raises(RuntimeError):
            scheduler.start()
        assert store.snapshot(batch)["counts"]["queued"] == 1
    finally:
        release.set()
        monkeypatch.setattr(scheduler_module, "_SHUTDOWN_GRACE_SECONDS", 5)
        assert scheduler.stop() is True
    assert store.snapshot(batch)["counts"]["queued"] == 1


def test_second_service_cannot_steal_active_job_even_while_stopping(tmp_path, monkeypatch):
    monkeypatch.setattr(scheduler_module, "_SHUTDOWN_GRACE_SECONDS", 0)
    store = Store(tmp_path)
    batch = add_batch(store, 1)
    entered, release = Event(), Event()
    duplicate = Event()

    def run(job):
        entered.set()
        assert release.wait(10)
        store.record(job.id, "result", {"state": "completed"})

    first = Scheduler(store, run, limit=1)
    second = Scheduler(Store(tmp_path), lambda job: duplicate.set(), limit=2)
    independent = Scheduler(Store(tmp_path / "another"), lambda job: None, limit=1)
    first.start()
    try:
        assert entered.wait(5)
        independent.start()
        with pytest.raises(RuntimeError, match="任务目录"):
            second.start()
        assert first.stop() is False
        with pytest.raises(RuntimeError, match="任务目录"):
            second.start()
        assert not duplicate.is_set()
        assert store.snapshot(batch)["counts"]["running"] == 1
        release.set()
        # A timed-out service may never get another call to stop().
        for worker in first._workers:
            worker.join(timeout=5)
        assert store.snapshot(batch)["counts"]["completed"] == 1
        second.start()
        assert not duplicate.is_set()
    finally:
        release.set()
        monkeypatch.setattr(scheduler_module, "_SHUTDOWN_GRACE_SECONDS", 5)
        first.stop()
        second.stop()
        independent.stop()


def test_failed_start_releases_queue_ownership(tmp_path, monkeypatch):
    store = Store(tmp_path)
    scheduler = Scheduler(store, lambda job: None, limit=1)

    def broken():
        raise OSError("startup failed")

    monkeypatch.setattr(store, "requeue_interrupted", broken)
    with pytest.raises(OSError, match="startup failed"):
        scheduler.start()
    replacement = Scheduler(Store(tmp_path), lambda job: None, limit=1)
    replacement.start()
    assert replacement.stop()


def test_crashed_process_releases_queue_and_preserves_checkpoints(tmp_path):
    store = Store(tmp_path)
    batch = add_batch(store, 1)
    code = """
import os
import sys
from pathlib import Path
from clipper.store import Store
store = Store(Path(sys.argv[1]))
try:
    owner = store.acquire_queue_lock()
except RuntimeError:
    os._exit(18)
job = store.claim_next()
store.record(job.id, "narrative", {"state": "ready"})
os._exit(17)
"""
    command = [sys.executable, "-B", "-c", code, str(tmp_path)]
    with closing(store.acquire_queue_lock()):
        assert subprocess.run(command, timeout=20).returncode == 18
        assert store.snapshot(batch)["counts"]["queued"] == 1
    crashed = subprocess.run(command, timeout=20)
    assert crashed.returncode == 17
    assert store.snapshot(batch)["counts"]["running"] == 1
    recovered = Event()

    def run(job):
        assert store.checkpoint(job.id, "narrative") == {"state": "ready"}
        store.record(job.id, "result", {"state": "completed"})
        recovered.set()

    scheduler = Scheduler(store, run, limit=1)
    scheduler.start()
    try:
        assert recovered.wait(5)
    finally:
        scheduler.stop()
