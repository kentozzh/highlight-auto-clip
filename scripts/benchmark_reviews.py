"""Time real local preview work under a fixed, offline review delay.

Use the accepted, aligned inputs of a paired replay. Only the model wait and
verdict are replayed. No request, credentials or outbound sockets are used.
"""
import argparse
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter, sleep
from types import SimpleNamespace

from clipper.batch import Batch
from clipper.dialogue import calibrate_dialogue
from clipper.media import Span
from clipper.model import _INLINE_BYTES, _video
from clipper.selection import Evidence, Ranking, Screening
from clipper.timeline import audio_join_mode
from scripts.benchmark_windows import inputs
from scripts.replay_contenders import _key, _read, _remaining, _save
from scripts.verify_outputs import verify


class _Memory:
    def __init__(self):
        self.stages = {}

    def checkpoint(self, _, name):
        return self.stages.get(name)

    def record(self, _, name, data):
        self.stages[name] = data


def _sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


class _Recorded:
    def __init__(self, reviews, delay, prefetch):
        self.reviews, self.delay = reviews, delay
        self.review_prefetch = prefetch
        self.on_ready = None
        self.calls = []

    @contextmanager
    def review_media_cache(self, on_ready=None):
        self.on_ready = on_ready
        try:
            yield
        finally:
            self.on_ready = None

    def ask(self, prompt, media, schema):
        if schema is not Screening or len(media) != 1:
            raise ValueError("Unexpected request during offline screening")
        digest = _sha(media[0])
        if digest not in self.reviews:
            raise ValueError("Unreviewed preview: " + digest)
        start = perf_counter()
        with TemporaryDirectory(dir=media[0].parent) as tmp:
            payload = _video(media[0], Path(tmp), 0, _INLINE_BYTES)
            size = len(payload["video_url"]["url"])
            del payload
        prep = perf_counter() - start
        if self.on_ready:
            self.on_ready()
        sleep(self.delay)
        self.calls.append(dict(sha256=digest, proxy_seconds=prep, inline_chars=size))
        print(len(self.calls), "reviewed", round(prep, 2), flush=True)
        return Screening.model_validate(self.reviews[digest])


class _FixedBatch(Batch):
    def _align(self, candidate, repair):
        # Keep the same approved inputs, including edits originally repaired.
        if not repair and candidate.pick in self.initial.highlights:
            return self.intervals[candidate.pick.event_id, candidate.pick.anchor_id]
        return super()._align(candidate, repair)

    def restore(self, name, schema, extra=None):
        if name == "candidates":
            return self.shortlist
        return super().restore(name, schema, extra)


def _highlights(report):
    return report["stages"]["decision"]["data"]["highlights"]


def benchmark(report, sources, timeline, reference, output, *, prefetch, delay_ms=None):
    stages = report["stages"]
    records = sorted((dict(offset_ms=int(k.split("/")[1]), **v["data"])
                      for k, v in stages.items() if k.startswith("narrative/") and v["state"] == "ready"),
                     key=lambda r: r["offset_ms"])
    evidence = Evidence(calibrate_dialogue(records)[0], timeline.runs())
    picks = Ranking.model_validate(stages["candidates"]["data"]).highlights
    originals = _highlights(report)
    initial = [next(p for p in picks if p.event_id == h["event_ids"][0] and p.anchor_id == h["anchor_id"])
               for h in originals]
    pending = _remaining(evidence, picks, originals)
    if delay_ms is None:
        waits = [v["usage"]["response_ms"] for k, v in stages.items() if k.startswith("review/")
                 and v.get("usage", {}).get("requests") == 1 and v["usage"].get("response_ms", 0) > 0]
        delay_ms = round(median(waits))
    if not 0 <= delay_ms <= 60000:
        raise ValueError("Delay must be between 0 and 60000 ms")
    reviews = {}
    for variant in ("baseline", "optimized"):
        group = reference / variant
        stored = _read(group / "edits.json")
        if stored["sha256"] != report["sha256"] or not stored["new_openings"]:
            raise ValueError("Use a matching replay_contenders --new-openings reference")
        expected = _highlights(stored)
        hashes = []
        for i, item in enumerate(expected, 1):
            digest = _sha(group / f"{i:02}-highlight.mp4")
            hashes.append(digest)
            review = dict(item["review"])
            if item.get("observations"):
                review["beats"] = item["observations"]
            reviews[digest] = review
    model = _Recorded(reviews, delay_ms / 1000, prefetch)
    output.mkdir(parents=True, exist_ok=False)
    job = SimpleNamespace(id="offline", workdir=output, source=sources[0], sources=sources,
                          highlight_count=report["count"], variants=["highlight"])
    store = _Memory()
    batch = _FixedBatch(job, store, model)
    batch.refinements = False
    batch.legacy_quality = not stored.get("quality_revision")
    batch.timeline = timeline
    batch.pacing = True
    batch.context.update(editor=6 if audio_join_mode() == "adaptive" else 5)
    batch.extra_reviews = stored["stages"]["decision"]["data"]["contenders"]["budget"]
    batch.initial = Ranking(highlights=initial)
    batch.shortlist = Ranking(highlights=initial + pending)
    batch.intervals = {(h["event_ids"][0], h["anchor_id"]): Span(h["start_ms"], h["end_ms"]) for h in originals}
    with TemporaryDirectory(dir=output) as tmp:
        start = perf_counter()
        results = batch.select(evidence, Path(tmp))
        ready = batch.publish(results)
        elapsed = perf_counter()-start
    store.stages.update(merge=dict(data=timeline.model_dump()), decision=dict(data=results))
    result = dict(batch="offline", stages=store.stages, variants=["highlight"], count=report["count"],
                  sha256=report["sha256"], cloud_calls=0, prefetch=prefetch, delay_ms=delay_ms,
                  calls=model.calls, timings=batch.timings, wall_seconds=elapsed, issues=batch.issues)
    _save(output / "edits.json", result)
    actual = _highlights(result)
    if ready != len(expected) or batch.issues or results["contenders"]["warnings"]:
        raise ValueError("Incomplete benchmark. Inspect edits.json")
    for i, (a, b, digest) in enumerate(zip(actual, expected, hashes, strict=True), 1):
        if (_key(a) != _key(b) or _sha(output / f"{i}-highlight.mp4") != digest
                or any(a[k] != b[k] for k in ("spans", "title", "quality_score"))
                or any(a["opening_check"].get(k) != v for k, v in b["opening_check"].items())):
            raise ValueError(f"Unexpected output at rank {i}")
    print("wall_seconds", elapsed, "previews", len(model.calls), batch.timings.get("prefetch"), flush=True)
    qa = verify(result, compare=True)
    _save(output / "qa.json", qa)
    if qa["summary"]["passed"] != report["count"]:
        raise ValueError("Incomplete QA")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("report", "reference", "output"):
        parser.add_argument("--"+arg, required=True, type=Path)
    parser.add_argument("--prefetch", action="store_true")
    parser.add_argument("--delay-ms", type=int, help="Default: median response time of single-request reviews")
    args = parser.parse_args()
    benchmark(*inputs(args.report), args.reference, args.output, prefetch=args.prefetch, delay_ms=args.delay_ms)


if __name__ == "__main__":
    main()
