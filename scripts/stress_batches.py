"""Offline queue benchmark with marked media, restart and missing-file recovery.

Run with python -m scripts.stress_batches --output <new directory>.
Timings cover the scheduler and production pipeline. Fixture generation, independent
decoding and recovery are separate. No credentials or external models are used.
"""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import subprocess
from threading import Event, Lock
from time import perf_counter

from clipper.batch import run_batch
from clipper.narrative import Story
from clipper.scheduler import Scheduler
from clipper.selection import Screening, Shortlist
from clipper.store import Store


class _Interrupted(BaseException):
    """Leave a real running checkpoint behind, simulating an interrupted worker."""


class _OfflineModel:
    def __init__(self, index):
        self.marker = f"fixture-{index:02d}"
        self.interrupt = False
        self.calls = Counter()

    def ask(self, prompt, media, schema):
        self.calls[schema.__name__] += 1
        if schema is Story:
            return Story.model_validate(dict(characters=[], dialogue=[], scenes=[
                dict(id="S1", span=dict(start_ms=600, end_ms=1800), event=self.marker,
                     evidence="The dark background changes to a light background.")]))
        if self.marker not in prompt:
            raise ValueError("Evidence belongs to a different job")
        if schema is Shortlist:
            return Shortlist.model_validate(dict(highlights=[dict(event_id="W0-S1")]))
        if schema is not Screening:
            raise ValueError("Unexpected model call")
        if self.interrupt:
            self.interrupt = False
            raise _Interrupted()
        return Screening(title=self.marker, matches_event=True, missing_payoff=False, broken_speech=False,
                         misleading=False, missing_referent=False, abrupt_audio=False, requires_backstory=False,
                         opening=4, conflict=4, ending=4, comment="Both markers are retained.")


def _ffmpeg(*args):
    return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-threads", "1", *args],
                          check=True, stdout=subprocess.PIPE, timeout=60).stdout


def _fixture(root, index):
    # Unique luma values with enough separation to reject a swapped job even after encoding.
    files = []
    for side, value in enumerate((24 + 12*index, 234 - 12*index)):
        path = root / f"{index}-{side}.mp4"
        _ffmpeg("-f", "lavfi", "-i", f"color=0x{value:02x}{value:02x}{value:02x}:s=64x96:r=10:d=1.2",
                "-f", "lavfi", "-i", f"sine=frequency={300 + value}:sample_rate=48000:duration=1.2",
                "-c:v", "libx264", "-preset", "ultrafast", "-threads:v", "1", "-c:a", "aac", str(path))
        files.append(path)
    return files


def _enqueue(store, files):
    with files[0].open("rb") as first, files[1].open("rb") as second:
        return store.create_batch([("one.mp4", first), ("two.mp4", second)], {"highlight", "prefixed"}, 1)


def _drain(store, cases, workers):
    complete = Event()
    lock = Lock()
    active = peak = 0
    rows = []

    def process(job):
        nonlocal active, peak
        begin = perf_counter()
        with lock:
            active += 1
            peak = max(active, peak)
        try:
            run_batch(job, store, cases[job.batch_id])
        finally:
            with lock:
                active -= 1
                rows.append(dict(batch=job.batch_id, marker=cases[job.batch_id].marker, queued_seconds=begin-start,
                                 run_seconds=perf_counter()-begin))
                if len(rows) >= len(cases):
                    complete.set()

    scheduler = Scheduler(store, process, limit=workers)
    start = perf_counter()
    scheduler.start()
    try:
        if not complete.wait(90 * len(cases)):
            raise TimeoutError("Timed out draining the offline queue")
    finally:
        if not scheduler.stop():
            raise RuntimeError("Queue did not shut down cleanly")
    if sorted(row["batch"] for row in rows) != sorted(cases) or peak != workers:
        raise ValueError("Unexpected concurrency or duplicate/missing batch")
    return dict(workers=workers, peak=peak, seconds=perf_counter()-start, jobs=rows)


def _verify_frames(path, index, variant):
    # Decode all video frames and require a decodable audio stream. The first
    # episode should occur again in full only in the prefixed edition.
    pixels = _ffmpeg("-i", str(path), "-map", "0:v:0", "-vf", "scale=2:2,format=gray",
                     "-fps_mode", "passthrough", "-threads:v", "1", "-f", "rawvideo", "pipe:1",
                     "-map", "0:a:0", "-f", "null", "-")
    first, second = 24 + 12*index, 234 - 12*index
    expected = [first]*6 + [second]*6
    if variant == "prefixed":
        expected.extend([first]*12)
    if len(pixels) != len(expected)*4 or any(abs(p-expected[i//4]) > 4 for i, p in enumerate(pixels)):
        raise ValueError(f"Wrong frame count or mixed-up media in {path}")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _verify_batch(store, batch, index, model):
    state = store.snapshot(batch)
    if (state["state"] != "completed" or state["ready_count"] != 2 or state["retryable"]
            or len(state["highlights"]) != 1 or state["highlights"][0]["title"] != model.marker):
        raise ValueError(f"Unexpected result for {batch}: {state.get('error')}")
    result = {}
    for variant in ("highlight", "prefixed"):
        path = store.ready_output(state["job_id"], variant, 1)
        if path is None or path.parent != store.finished_root / state["folder"]:
            raise ValueError("Output is unavailable or outside its own delivery directory")
        result[variant] = _verify_frames(path, index, variant)
    return result


def _queue(root, fixtures, workers):
    store = Store(root)
    cases = {_enqueue(store, files): _OfflineModel(i) for i, files in enumerate(fixtures)}
    run = _drain(store, cases, workers)
    outputs = []
    for i, (batch, model) in enumerate(cases.items()):
        outputs.append(_verify_batch(store, batch, i, model))
        if model.calls != Counter(Story=1, Shortlist=1, Screening=1):
            raise ValueError(f"Unexpected duplicate processing of {batch}")
    run.update(completed=len(outputs), verified_exports=len(outputs)*2, hashes=outputs)
    return run


def _recover(root, files):
    store = Store(root)
    batch = _enqueue(store, files)
    model = _OfflineModel(0)
    job = store.claim_next()
    model.interrupt = True
    try:
        run_batch(job, store, model)
    except _Interrupted:
        pass
    else:
        raise RuntimeError("Did not reach the simulated interruption")
    if store.snapshot(batch)["state"] != "running":
        raise RuntimeError("Interrupted job was not left running")
    store = Store(root)
    resumed = _drain(store, {batch: model}, 1)
    expected = _verify_batch(store, batch, 0, model)
    cached = store.snapshot(batch)["timings"]["cached_windows"]
    if cached != 1 or model.calls != Counter(Story=1, Shortlist=1, Screening=2):
        raise ValueError("Lost completed work during restart")
    calls = model.calls.copy()
    healthy = store.checkpoint(job.id, "export/1/highlight")
    path = store.ready_output(job.id, "prefixed", 1)
    path.rename(path.with_suffix(".withheld"))
    if store.snapshot(batch)["state"] != "partial" or not store.retry(batch) or store.retry(batch):
        raise ValueError("Missing export did not enable a single recovery attempt")
    repaired = _drain(store, {batch: model}, 1)
    actual = _verify_batch(store, batch, 0, model)
    if (model.calls != calls or expected != actual
            or healthy != store.checkpoint(job.id, "export/1/highlight")):
        raise ValueError("Repair repeated a model call, rewrote a healthy file or changed the output")
    return dict(batch=batch, restart_seconds=resumed["seconds"], cached_windows=cached,
                calls_including_interruption=dict(calls), repair_seconds=repaired["seconds"],
                repair_model_calls=0, intact_export_unchanged=True, repaired_bytes_identical=True)


def stress(output, batches=4):
    if not 2 <= batches <= 8:
        raise ValueError("Use between two and eight distinct marked batches")
    output.mkdir(parents=True, exist_ok=False)
    fixtures = [_fixture(output, i) for i in range(batches)]
    serial = _queue(output / "serial", fixtures, 1)
    parallel = _queue(output / "parallel", fixtures, 2)
    report = dict(scope="Offline synthetic clips, 2 x 1.2 seconds per batch, 10 fps, 64x96 pixels",
                  cloud_calls=0, serial=serial, parallel=parallel,
                  throughput_ratio=serial["seconds"]/parallel["seconds"],
                  identical_exports=serial["hashes"] == parallel["hashes"],
                  recovery=_recover(output / "recovery", fixtures[0]))
    (output / "stress.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--batches", type=int, choices=range(2, 9), default=4)
    args = parser.parse_args()
    report = stress(args.output, args.batches)
    print(json.dumps(report["recovery"]))
    for key in ("serial", "parallel"):
        result = report[key]
        print(key, result["completed"], "batches", result["verified_exports"], "outputs",
              round(result["seconds"], 3), "seconds, peak", result["peak"])
    print("identical exports:", report["identical_exports"])
    if not report["identical_exports"]:
        raise SystemExit("Serial and parallel output bytes differ. Inspect stress.json.")


if __name__ == "__main__":
    main()
