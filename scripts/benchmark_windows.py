"""Measure real proxy generation and scanning with recorded stories, strictly offline."""
import argparse
from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
from threading import local
from time import perf_counter
from types import SimpleNamespace

from clipper.batch import Batch
from clipper.narrative import Story
from clipper.timeline import Timeline
from clipper.windows import map_windows


def inputs(path):
    report = json.loads(path.read_text(encoding="utf-8"))
    stages = report["stages"]
    source = Path(stages["merge"]["source"])
    sources = [source if i == 1 else source.with_name(f"source-{i}.mp4")
               for i in range(1, len(report["names"]) + 1)]
    for p, expected in zip(sources, report["sha256"], strict=True):
        with p.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != expected:
                raise ValueError(f"Source differs from recorded SHA-256: {p.name}")
    return report, sources, Timeline.model_validate(stages["merge"]["data"])


class Replay:
    transfer = None

    def __init__(self, report):
        self.records = report["stages"]
        self.current = local()

    def window_context(self, transfer):
        return nullcontext()

    def ask(self, prompt, media, schema):
        assert schema is Story and len(media) == 1
        self.current.size = media[0].stat().st_size
        with media[0].open("rb") as f:
            self.current.video_hash = hashlib.file_digest(f, "sha256").hexdigest()
        return Story.model_validate(self.records[f"narrative/{self.current.start}"]["data"])


def benchmark(report, sources, timeline, directory, workers):
    model = Replay(report)
    pipeline = Batch(SimpleNamespace(workdir=directory, sources=sources), None, model)
    pipeline.timeline = timeline
    windows = list(timeline.windows(report["stages"]["merge"]["context"]["window_ms"]))
    started = perf_counter()

    def read(window):
        model.current.start = window.start_ms
        t = perf_counter()
        record = pipeline.read_window(window)
        done = perf_counter()
        row = dict(start_ms=window.start_ms, seconds=done-t, offset=t-started,
                   shots=len(record.shots), scenes=len(record.scenes), lines=len(record.dialogue),
                   video_bytes=model.current.size, video_digest=model.current.video_hash,
                   boundaries_ms=[shot.start_ms for shot in record.shots],
                   digest=hashlib.sha256(record.model_dump_json().encode()).hexdigest())
        print(workers, window.start_ms, round(done-t, 2), flush=True)
        return row

    rows = map_windows(model, windows, read, workers)
    return dict(workers=workers, wall_seconds=perf_counter()-started, windows=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--workers", type=int, choices=(2, 3, 4), default=2)
    args = parser.parse_args()
    report, sources, timeline = inputs(args.report)
    args.output.mkdir(parents=True, exist_ok=False)
    data = dict(source_count=len(sources), cloud_calls=0, scope="Local window processing only", runs=[])
    for workers in (1, args.workers):
        run = benchmark(report, sources, timeline, args.output, workers)
        data["runs"].append(run)
        print("wall", workers, round(run["wall_seconds"], 2), flush=True)
        if workers != 1:
            data["identical"] = [r["digest"] for r in run["windows"]] == [
                r["digest"] for r in data["runs"][0]["windows"]]
            data["identical_media"] = [r["video_digest"] for r in run["windows"]] == [
                r["video_digest"] for r in data["runs"][0]["windows"]]
        (args.output/"timing.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
    if not data["identical"] or not data["identical_media"]:
        raise ValueError("Window results differed")


if __name__ == "__main__":
    main()
