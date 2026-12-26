"""Compare same-order review runs, verifying actual bytes and every retained join."""
import argparse
from pathlib import Path

from scripts.benchmark_reviews import _sha
from scripts.replay_contenders import _key, _read, _save


def _read_run(folder):
    run = _read(folder / "edits.json")
    qa = _read(folder / "qa.json")
    rows = run["stages"]["decision"]["data"]["highlights"]
    if (not rows or run["issues"] or run["cloud_calls"] or len(rows) != run["count"]
            or qa["summary"]["passed"] != len(rows) or qa["summary"]["failed"]):
        raise ValueError(f"Incomplete offline run in {folder}")
    return run, qa, rows


def _compare_cut(a, b):
    if _key(a) != _key(b):
        raise ValueError("Event or rank changed")
    old, new = a["spans"], b["spans"]
    for i, (s, t) in enumerate(zip(old, new, strict=True)):
        if ((i and s["start_ms"] != t["start_ms"])
                or (i+1 < len(old) and s["end_ms"] != t["end_ms"])):
            raise ValueError("Internal join changed")
    earlier = old[0]["start_ms"]-new[0]["start_ms"]
    removed = old[-1]["end_ms"]-new[-1]["end_ms"]
    if (not 0 <= removed <= 160 or not 0 <= earlier <= 3800 or earlier != b.get("restored_ms", 0)
            or b["duration_ms"]-a["duration_ms"] != earlier-removed):
        raise ValueError("Unexplained boundary change")
    return earlier, removed


def compare(before, after):
    old, qa1, left = _read_run(before)
    new, qa2, right = _read_run(after)
    for key in ("sha256", "delay_ms", "prefetch", "count", "variants"):
        if old[key] != new[key]:
            raise ValueError(f"Different {key}")
    if len(old["calls"]) != len(new["calls"]):
        raise ValueError("Review count changed")
    rows = []
    for n, (a, b, q1, q2) in enumerate(zip(left, right, qa1["outputs"], qa2["outputs"], strict=True), 1):
        added, removed = _compare_cut(a, b)
        hashes = [_sha(p / f"{n}-highlight.mp4") for p in (before, after)]
        for digest, run, qa, h in zip(hashes, (old, new), (q1, q2), (a, b), strict=True):
            if (digest not in {c["sha256"] for c in run["calls"]} or qa["rank"] != n or not qa["passed"]
                    or qa["expected_ms"] != h["duration_ms"]):
                raise ValueError(f"Unverified preview at rank {n}")
        if (hashes[0] == hashes[1]) != (not added and not removed):
            raise ValueError(f"Unexpected media change at rank {n}")
        rows.append(dict(rank=n, events=b["event_ids"], title=[a["title"], b["title"]],
                         needs_review=[h["title_check"]["needs_review"] for h in (a, b)],
                         reason=b["title_check"].get("rewrite_reason"), sha256=hashes,
                         added_ms=added, trimmed_ms=removed, attenuation_db=b.get("attenuation_db", 0),
                         duration_ms=[a["duration_ms"], b["duration_ms"]],
                         opening=[a["opening_check"], b["opening_check"]],
                         quality_score=[a["quality_score"], b["quality_score"]],
                         warnings=[q1["warnings"], q2["warnings"]],
                         true_peak_dbtp=[q1["true_peak_dbtp"], q2["true_peak_dbtp"]]))
    return dict(sources=len(new["sha256"]), calls=len(new["calls"]), delay_ms=new["delay_ms"], cloud_calls=0,
                wall_seconds=[old["wall_seconds"], new["wall_seconds"]],
                media_seconds=[sum(c["proxy_seconds"] for c in r["calls"]) for r in (old, new)],
                qa=[qa1["summary"], qa2["summary"]], rows=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for k in ("before", "after", "output"):
        parser.add_argument("--"+k, type=Path, required=True)
    args = parser.parse_args()
    _save(args.output, compare(args.before, args.after))


if __name__ == "__main__":
    main()
