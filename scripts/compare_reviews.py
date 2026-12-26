"""Compare paired, fully verified offline review runs under the same delay."""
import argparse
import json
from pathlib import Path
from statistics import mean

from scripts.benchmark_reviews import _sha
from scripts.replay_contenders import _read, _save


def _verified(folder, prefetch):
    run = _read(folder / "edits.json")
    qa = _read(folder / "qa.json")["summary"]
    decision = run["stages"]["decision"]["data"]
    count = run["count"]
    if (run["prefetch"] is not prefetch or run["cloud_calls"] or run["issues"]
            or run["wall_seconds"] <= 0 or count <= 0 or not run["calls"]
            or qa["passed"] != count or qa["failed"] or len(decision["highlights"]) != count):
        raise ValueError(f"Incomplete or incompatible run in {folder}")
    stats = run["timings"].get("prefetch", {})
    if (prefetch and not stats.get("used")) or (not prefetch and stats.get("scheduled")):
        raise ValueError(f"Incorrect prefetch mode in {folder}")
    # The encoder's bitrate control can vary the length of the inline copy.
    # Compare the reviewed edits and publishable files byte for byte, and
    # report payload lengths separately to expose transfer-size variance.
    checks = dict(sources=run["sha256"], delay_ms=run["delay_ms"],
                  previews=[c["sha256"] for c in run["calls"]],
                  exports=[_sha(folder / f"{i}-highlight.mp4") for i in range(1, count+1)],
                  decision=decision, qa=qa)
    return checks, dict(directory=folder.name, seconds=run["wall_seconds"],
                        inline_chars=[c["inline_chars"] for c in run["calls"]],
                        media_seconds=sum(c["proxy_seconds"] for c in run["calls"]), prefetch=stats)


def compare(serial, pipeline):
    if len(serial) != len(pipeline) or not serial:
        raise ValueError("Provide matching pairs")
    ref, pairs = None, []
    for pair in zip(serial, pipeline, strict=True):
        rows = []
        for mode, folder in enumerate(pair):
            checks, row = _verified(folder, bool(mode))
            if ref is None:
                ref = checks
            for key, value in checks.items():
                if value != ref[key]:
                    raise ValueError(f"Mismatched {key} in {folder}")
            rows.append(row)
        a, b = rows
        pairs.append(dict(serial=a, pipeline=b, saved_seconds=a["seconds"]-b["seconds"],
                          reduction_pct=100*(1-b["seconds"]/a["seconds"])))
    before, after = (mean(p[k]["seconds"] for p in pairs) for k in ("serial", "pipeline"))
    sizes = [p[k]["inline_chars"] for p in pairs for k in ("serial", "pipeline")]
    spans = [100*(max(col)-min(col))/min(col) for col in zip(*sizes, strict=True)]
    return dict(pairs=pairs, serial_seconds=before, pipeline_seconds=after,
                saved_seconds=before-after, reduction_pct=100*(1-after/before),
                source_count=len(ref["sources"]), delay_ms=ref["delay_ms"],
                inline_size_ranges_pct=spans,
                preview_sha256=ref["previews"], export_sha256=ref["exports"],
                qa=ref["qa"], cloud_calls=0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("serial", "pipeline"):
        parser.add_argument("--"+arg, required=True, nargs="+", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    result = compare(args.serial, args.pipeline)
    _save(args.output, result)
    print(f"{len(result['pairs'])} pairs, {result['serial_seconds']:.2f}s to "
          f"{result['pipeline_seconds']:.2f}s, reduction {result['reduction_pct']:.2f}%")


if __name__ == "__main__":
    main()
