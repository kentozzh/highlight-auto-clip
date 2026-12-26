"""Compare real shows offline without pooling old screenings with new runs.

Repeat --run SERIES REPORT QA for each saved regression or replay. SERIES is
a user-supplied show identifier, not an episode number. Supply only real media.
Source hashes detect duplicates and inconsistent labels, not unrelated edits of
the same show. The QA input must come from scripts.verify_outputs on the run.
"""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
from statistics import mean

from scripts.verify_outputs import _spans


def _hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _titles(names):
    # Only use explicit episode suffixes. Numeric filenames alone do not
    # identify a series, so the caller's identifier remains authoritative.
    for name in names:
        match = re.fullmatch(r"(.+?)[ _.-]+(?:s\d+)?(?:e|ep|episode)[ _.-]*\d+", Path(name).stem, re.I)
        if match:
            yield match[1].strip().casefold()


def _metrics(report, stages):
    snapshot = report.get("snapshot", {})
    timings = snapshot.get("timings", report.get("timings", {}))
    phases = timings.get("model_usage", {})
    totals = Counter()
    for values in phases.values():
        totals.update(values)
    # Older logs have cumulative per-stage counters only. A resumed run
    # cannot be priced or timed as if it were a fresh run.
    if report.get("mode") == "legacy_single":
        kind = "legacy_single"
    elif report.get("cloud_calls") == 0 or report.get("model_calls") == 0:
        kind = "offline"
        totals = Counter(requests=0, retries=0, total_tokens=0)
    elif report.get("resumed") or report.get("reused") or timings.get("cached_windows"):
        kind = "resumed_or_cached"
    elif (snapshot.get("state") == "completed" and not timings.get("review_cache_hits")
          and all(phases.get(key, {}).get("requests", 0) > 0 for key in ("analysis", "ranking", "review"))
          and not any(v.get("reused_from") for v in stages.values())):
        kind = "fresh"
    else:
        kind = "other"
    return dict(kind=kind, state=snapshot.get("state"), wall_seconds=report.get("wall_seconds"),
                requests=totals.get("requests"), reported_tokens=totals.get("total_tokens"),
                retries=totals.get("retries"),
                estimated_cny=None if kind == "offline" else timings.get("model_cost", {}).get("estimated_cny"),
                legacy_tokens=report.get("provenance", {}).get("old_usage", {}).get("total_tokens"))


def _check(report, audit):
    if report.get("synthetic") or report.get("mode") in {"synthetic", "fixture", "stress"}:
        raise ValueError("Synthetic fixtures cannot count toward real-show coverage")
    if not report["batch"] or audit["batch"] != report["batch"]:
        raise ValueError("QA belongs to a different batch")
    stages = report["stages"]
    ends = stages["merge"]["data"]["ends"]
    hashes = report["sha256"]
    if not hashes or len(hashes) != len(ends) or len(report.get("names", hashes)) != len(hashes):
        raise ValueError("Input list does not match the episode timeline")
    source = Path(stages["merge"].get("source") or stages["export/1/highlight"]["source"])
    for n, digest in enumerate(hashes, 1):
        path = source if n == 1 else source.with_name(f"source-{n}.mp4")
        if _hash(path) != digest:
            raise ValueError(f"Source SHA-256 mismatch at episode {n}")

    clips = stages["decision"]["data"]["highlights"]
    variants = report["variants"]
    if (not clips or not variants or len(set(variants)) != len(variants)
            or not set(variants) <= {"highlight", "prefixed"}):
        raise ValueError("No clips, duplicate or unknown output variant")
    expected = {(rank, mode) for rank in range(1, len(clips)+1) for mode in variants}
    rows = audit["outputs"]
    if len(rows) != len(expected) or {(o["rank"], o["variant"]) for o in rows} != expected:
        raise ValueError("Missing, extra or duplicate audit output")
    warnings = Counter()
    verified = 0
    cuts = []
    for rank, clip in enumerate(clips, 1):
        spans = _spans(clip, ends)
        duration = sum(b - a for a, b in spans)
        if clip.get("duration_ms", duration) != duration:
            raise ValueError("Reported duration disagrees with the retained spans")
        cuts.append(dict(rank=rank, episodes=[clip["first_episode"], clip["last_episode"]],
                         spans_ms=spans, duration_ms=duration))
    files = set()
    for row in rows:
        rank, mode = row["rank"], row["variant"]
        stage = stages[f"export/{rank}/{mode}"]
        path = Path(stage["path"])
        clip = clips[rank - 1]
        first = clip["first_episode"]
        restart = ends[first-1] - ([0] + ends)[first-1] if mode == "prefixed" else 0
        if (stage["state"] != "ready" or Path(stage["source"]).resolve() != source.resolve()
                or not path.is_file() or path.resolve() != Path(row["path"]).resolve()
                or path.resolve() in files
                or (row["start_ms"], row["end_ms"]) != (clip["start_ms"], clip["end_ms"])
                or row["expected_ms"] != cuts[rank-1]["duration_ms"] + restart
                or row.get("tail_hold_ms", 0) != clip.get("tail_hold_ms", 0)):
            raise ValueError(f"Audit does not match the output at rank {rank}, {mode}")
        files.add(path.resolve())
        # Device and inode can be hidden by the read-only Windows sandbox.
        metadata = path.stat()
        fingerprint = stage.get("file_fingerprint")
        if not metadata.st_size or (fingerprint and fingerprint[2:4] != [metadata.st_size, metadata.st_mtime_ns]):
            raise ValueError(f"Export changed after publication at rank {rank}, {mode}")
        warnings.update(row["warnings"])
        samples = {s["frame"]: s["luma_mae"] for s in row.get("source_samples", [])}
        frames = row.get("decoded_frames", 0)
        spans = cuts[rank-1]["spans_ms"]
        boundaries = row.get("jump_cuts", [])
        offsets = [sum(b-a for a, b in spans[:i]) for i in range(1, len(spans))]
        if mode == "prefixed":
            boundaries = [*boundaries, row.get("prefix_boundary", {})]
            offsets.append(cuts[rank-1]["duration_ms"])
        if (row["passed"] and row["decoded"] and frames
                and {0, frames // 2, frames - 1} <= samples.keys()
                and all(0 <= value <= 5 for value in samples.values())
                and [b.get("at_ms") for b in boundaries] == offsets
                and all(b.get("before_frame") in samples and b.get("after_frame") in samples
                        and b["before_frame"] + 1 == b["after_frame"] for b in boundaries)):
            verified += 1

    reviews = [h["review"] for h in clips if h.get("review")]
    scores = [h["quality_score"] for h in clips if h.get("quality_score") is not None]
    return dict(batch=report["batch"], episodes=len(hashes), requested=report["count"],
                selected=len(cuts), cuts=cuts, verified_files=verified, planned_files=len(expected),
                warnings=dict(warnings), warned_files=sum(bool(o["warnings"]) for o in rows),
                mean_recorded_score=round(mean(scores), 2) if scores else None,
                recorded_reviews=len(reviews), needs_backstory=sum(bool(r.get("requires_backstory")) for r in reviews),
                **_metrics(report, stages))


def catalog(runs):
    """Check saved artifacts. Keep per-run timings and scores separate."""
    owners = {}
    episodes = {}
    rows = []
    fresh = set()
    for series, report, audit in runs:
        series = series.strip()
        if not series:
            raise ValueError("Missing series label")
        row = _check(report, audit)
        hashes = set(report["sha256"])
        titles = set(_titles(report.get("names", [])))
        if len(titles) > 1:
            raise ValueError("A batch appears to mix different series")
        for scope, keys in (("episode", hashes), ("show", titles)):
            for key in keys:
                if owners.setdefault((scope, key), series) != series:
                    raise ValueError("The same source or show appears under different series labels")
        seen = episodes.setdefault(series, set())
        rows.append(dict(series=series, new_sources=len(hashes - seen), **row))
        seen.update(hashes)
        if (row["kind"] == "fresh" and row["verified_files"] == row["planned_files"]
                and row["selected"] == row["requested"]):
            fresh.add(series)
    if not rows:
        raise ValueError("At least one report is required")
    return dict(series_count=len(episodes), unique_sources=sum(map(len, episodes.values())),
                episodes_by_series={key: len(values) for key, values in episodes.items()},
                fresh_verified_series=sorted(fresh), cross_series_fresh_verified=len(fresh) >= 2,
                runs=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="append", nargs=3, required=True, metavar=("SERIES", "REPORT", "QA"))
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.out.suffix.lower() != ".json":
        parser.error("Use a new JSON output path")

    def read(path):
        return json.loads(Path(path).read_text(encoding="utf8"))

    result = catalog((series, read(report), read(audit)) for series, report, audit in args.run)
    payload = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("x", encoding="utf8") as stream:
        stream.write(payload)
    print(json.dumps({k: v for k, v in result.items() if k != "runs"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
