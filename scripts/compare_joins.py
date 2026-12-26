"""Compare local audio levels and video payloads for two replays of identical cuts."""
import argparse
from array import array
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess

from clipper.media import media_timeout


def _decode(path):
    # Hash the compressed video and decode the final, audible AAC in one pass.
    result = subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(path),
        "-map", "0:v:0", "-c:v", "copy", "-f", "hash", "-hash", "sha256", "pipe:2",
        "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "48000", "-f", "f32le", "pipe:1",
    ], check=True, capture_output=True, timeout=media_timeout())
    digest = re.fullmatch(rb"SHA256=([a-f0-9]{64})", result.stderr.strip())
    if not digest or not result.stdout:
        raise ValueError(f"Missing video hash or audio samples in {path}")
    return digest[1].decode(), array("f", result.stdout)


def _levels(pcm, at_ms):
    center = at_ms * 48
    if min(center, len(pcm) - center) < 500 * 48:
        raise ValueError("Need 500 ms of audio around each join")

    def rms(a, b):
        block = pcm[center+a*48:center+b*48]
        return 10 * math.log10(max(1e-12, sum(x*x for x in block)/len(block)))

    result = {}
    for width in (40, 100):
        left, right = rms(-width, 0), rms(0, width)
        result[f"gap_{width}ms_db"] = round(abs(left-right), 3)
        result[f"left_{width}ms_dbfs"] = round(left, 3)
        result[f"right_{width}ms_dbfs"] = round(right, 3)
    result["earlier_dbfs"] = round(rms(-500, -200), 3)
    result["later_dbfs"] = round(rms(200, 500), 3)
    return result


def _files(directory):
    report = json.loads((directory/"edits.json").read_text(encoding="utf-8"))
    entries = report["stages"]["decision"]["data"]["highlights"]
    index = {h["original_rank"]: (rank, h) for rank, h in enumerate(entries, 1)}
    if not index or len(index) != len(entries) or not report["sha256"]:
        raise ValueError("Expected one original rank per clip and verified inputs")
    return report["sha256"], index


def _sha256(path):
    with path.open("rb") as media:
        return hashlib.file_digest(media, "sha256").hexdigest()


def compare(before, after):
    a, old = _files(before)
    b, new = _files(after)
    if a != b or old.keys() != new.keys():
        raise ValueError("Mismatched sources or ranks")
    clips = []
    for key, (rank, item) in new.items():
        old_rank, prior = old[key]
        if any(item[k] != prior[k] for k in ("spans", "event_ids", "anchor_id")):
            raise ValueError(f"Different cut for original rank {key}")
        paths = [before/f"{old_rank:02}-highlight.mp4", after/f"{rank:02}-highlight.mp4"]
        identical = _sha256(paths[0]) == _sha256(paths[1])
        joins = []
        video_same = True
        if not identical or len(item["spans"]) > 1:
            v1, x = _decode(paths[0])
            v2, y = (v1, x) if identical else _decode(paths[1])
            video_same = v1 == v2
            elapsed = 0
            for part, following in zip(item["spans"], item["spans"][1:]):
                elapsed += part["end_ms"] - part["start_ms"]
                if part["end_ms"] < following["start_ms"]:
                    joins.append(dict(at_ms=elapsed, before=_levels(x, elapsed), after=_levels(y, elapsed)))
        clips.append(dict(rank=rank, previous_rank=old_rank, original_rank=key,
                          identical_file=identical, identical_video=video_same, joins=joins))
    return dict(inputs=len(a), clips=clips)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("--before", "--after", "--out"):
        parser.add_argument(option, type=Path, required=True)
    args = parser.parse_args()
    result = compare(args.before, args.after)
    with args.out.open("x", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
    if not all(c["identical_video"] for c in result["clips"]):
        raise SystemExit("Video payload changed, check the report")


if __name__ == "__main__":
    main()
