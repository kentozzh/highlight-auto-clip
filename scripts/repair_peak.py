"""Re-export both variants of a peak warning from verified local source media.

python -m scripts.repair_peak production.json --series label --rank 1 --out new_directory
"""
import argparse
import json
import math
from pathlib import Path
import subprocess
from time import perf_counter
from types import SimpleNamespace

from clipper.batch import Batch
from clipper.media import Span
from clipper.store import published_file
from clipper.timeline import Timeline
from scripts.check_catalog import _hash
from scripts.package_production import _inside, _read, _verified
from scripts.verify_outputs import verify


_PEAK = "true_peak_at_or_above_0_dbtp"


def _level(old, audits):
    if type(old) is not int or not 0 <= old <= 6 or set(audits) != {"highlight", "prefixed"}:
        raise ValueError("Expected both exports with a valid common gain")
    peaks = []
    for item in audits.values():
        peak = item["true_peak_dbtp"]
        if (not item["passed"] or not item["decoded"] or item["errors"]
                or type(peak) not in (int, float) or not math.isfinite(peak)
                or item["warnings"] != ([_PEAK] if peak >= 0 else [])):
            raise ValueError("Only verified, isolated true peak warnings can be repaired")
        peaks.append(peak)
    # Leave 1 dB for intersample peaks, then verify the actual encoded files.
    level = old + math.ceil(max(peaks) + 1)
    if max(peaks) < 0 or level > 6:
        raise ValueError("No peak warning or insufficient automatic gain range")
    return level


def _video_hash(path):
    return subprocess.check_output([
        "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(path), "-map", "0:v:0",
        "-c:v", "copy", "-f", "hash", "-hash", "sha256", "-",
    ], text=True, timeout=180).strip()


def _write(path, data):
    with path.open("x", encoding="utf8") as stream:
        json.dump(data, stream, ensure_ascii=False, allow_nan=False, indent=2)


def repair(production, label, rank, out):
    start = perf_counter()
    production = production.resolve(strict=True)
    folder = (production.parent / label).resolve(strict=True)
    if folder.parent != production.parent or folder.name != label or type(rank) is not int or rank < 1:
        raise ValueError("Invalid series or rank")
    pair, = [p for p in _read(production)["pairs"] if p["id"] == label]
    run = _read(_inside(folder, "after.json"))
    stages = run["stages"]
    item, _, files = list(_verified(folder, pair))[rank-1]
    original = stages["decision"]["data"]["highlights"][rank-1]
    if item["rank"] != rank or original["spans"] != run["snapshot"]["highlights"][rank-1]["spans"]:
        raise ValueError("Original cut mismatch")
    old = original.get("attenuation_db", 0)
    level = _level(old, {v: q for v, (_, q) in files.items()})
    source = _inside(folder, stages["merge"]["source"])
    paths = [source] + [_inside(folder, source.with_name(f"source-{n}.mp4"))
                        for n in range(2, len(run["sha256"]) + 1)]
    if [_hash(p) for p in paths] != run["sha256"]:
        raise ValueError("Source fingerprints changed")

    worker = Batch(SimpleNamespace(sources=paths), None, None)
    worker.timeline = Timeline.model_validate(stages["merge"]["data"])
    worker.context = stages["decision"]["context"]
    revised = dict(original, attenuation_db=level, rank=1)
    updated = {"merge": stages["merge"], "decision": {"data": {"highlights": [revised]}}}
    out = out.resolve()
    out.mkdir()
    for mode, (path, _) in files.items():
        target = out / f"{mode}.mp4"
        worker.render_spans(tuple(Span(**s) for s in original["spans"]), target,
                            variant=mode, attenuation_db=level, tail_fade_ms=original.get("tail_fade_ms", 0),
                            tail_hold_ms=original.get("tail_hold_ms", 0))
        digest = _video_hash(path)
        if not digest.startswith("SHA256=") or digest != _video_hash(target):
            raise ValueError(f"Video packets changed in {mode}, check the encoders")
        updated[f"export/1/{mode}"] = dict(**published_file(target), source=str(source),
                                          original=_hash(path), video_digest=digest)

    local = dict(batch=f"{run['batch']}-peak-{rank}", count=1, stages=updated, variants=run["variants"],
                 cloud_calls=0, origin_batch=run["batch"], origin_rank=rank, old_attenuation_db=old,
                 render_seconds=round(perf_counter()-start, 3))
    audit = verify(local, compare=True, max_sample_mae=5, workers=2)
    audit["elapsed_seconds"] = round(perf_counter()-start, 3)
    _write(out / "qa.json", audit)
    if (audit["summary"]["passed"] != 2 or audit["summary"]["warnings"]
            or any(o["true_peak_dbtp"] is None or o["true_peak_dbtp"] >= 0 for o in audit["outputs"])):
        raise ValueError("Repaired pair still requires review, see qa.json")
    _write(out / "local.json", local)
    return dict(rank=rank, old_db=old, new_db=level, seconds=audit["elapsed_seconds"],
                peaks={o["variant"]: o["true_peak_dbtp"] for o in audit["outputs"]})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("production", type=Path)
    parser.add_argument("--series", required=True)
    parser.add_argument("--rank", type=int, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(repair(args.production, args.series, args.rank, args.out)))
    except (OSError, KeyError, IndexError, ValueError, TypeError, subprocess.SubprocessError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
