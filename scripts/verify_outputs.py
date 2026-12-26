"""Audit the MP4s in a regress_batch.py JSON report, entirely offline.

Use --compare-source to sample original pictures as a separate diagnostic.
Only Python, ffmpeg and ffprobe are required. Exit 2 means a planned export
failed verification. Editorial review flags alone do not fail the run.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import re
import subprocess
from threading import Lock


_SCALE = "scale=32:32:flags=area,format=gray"
_PIXELS = 32 * 32
_FFMPEG = ["ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-xerror", "-threads", "2"]


def _run(command):
    result = subprocess.run(command, capture_output=True,
                            timeout=float(os.getenv("CLIPPER_MEDIA_TIMEOUT_SECONDS", "1800")))
    log = result.stderr.decode("utf-8", "replace")
    if result.returncode:
        raise ValueError(log.strip()[-800:] or f"{command[0]} failed")
    return result.stdout, log


def _probe(path, *args):
    raw, _ = _run(["ffprobe", "-v", "error", *args, "-of", "json", str(path)])
    return json.loads(raw)


def _short_tail(raw):
    """Flag a possible cut or fade-in in the last three frames for review only."""
    frames = len(raw) // _PIXELS
    for length in range(1, min(3, frames - 1) + 1):
        i = (frames - length) * _PIXELS
        a, b = raw[i-_PIXELS:i], raw[i:i+_PIXELS]
        if sum(b) < 8 * _PIXELS:
            continue
        delta = sum(abs(x-y) for x, y in zip(a, b)) / _PIXELS
        if delta > 35:
            return length, "cut"
        if i >= 3 * _PIXELS and all(sum(raw[j-_PIXELS:j]) <= 4 * _PIXELS
                                    for j in range(i, i - 3 * _PIXELS, -_PIXELS)):
            return length, "after_black"
    return 0, None


def _decode(path, audio, item):
    # Count actual decoded pictures and retain small luma planes for spot
    # checks. The null sink still decodes and meters the entire soundtrack.
    command = [*_FFMPEG, "-i", str(path), "-map", "0:V:0", "-vf",
               f"blackframe=amount=98:threshold=32,{_SCALE}", "-fps_mode", "passthrough",
               "-threads:v", "1", "-f", "rawvideo", "pipe:1"]
    if audio:
        command.extend(["-map", "0:a:0", "-af", "ebur128=peak=true:framelog=verbose",
                        "-f", "null", "-"])
    raw, log = _run(command)
    frames, remainder = divmod(len(raw), _PIXELS)
    if not frames or remainder:
        raise ValueError("No complete video frames")
    black = {int(n) for n in re.findall(r"frame:(\d+) pblack:", log)}
    head = tail = 0
    while head in black:
        head += 1
    while frames - 1 - tail in black:
        tail += 1
    item.update(decoded=True, decoded_frames=frames, black_head_frames=head,
                black_tail_frames=tail, black_frames=len(black))
    if head or tail:
        item["warnings"].append("black_frames_at_edge")
    else:
        length, transition = _short_tail(raw)
        if length:
            item.update(short_tail_frames=length, short_tail_transition=transition)
            item["warnings"].append("possible_short_last_shot")
    if audio:
        loudness = re.search(r"\bI:\s+([-+\d.]+|-inf) LUFS", log)
        peak = re.search(r"\bPeak:\s+([-+\d.]+|-inf) dBFS", log)
        if not loudness or not peak:
            raise ValueError("Cannot parse FFmpeg EBU R128 summary")
        level, maximum = float(loudness[1]), float(peak[1])
        item.update(integrated_lufs=level if math.isfinite(level) else None,
                    true_peak_dbtp=maximum if math.isfinite(maximum) else None)
        if not math.isfinite(maximum):
            item["warnings"].append("silent_audio")
        elif maximum >= 0:
            item["warnings"].append("true_peak_at_or_above_0_dbtp")
    return raw


def _spans(clip, ends):
    """Validate the global edit before probing files. Touching intervals are continuous."""
    if not isinstance(clip, dict) or not isinstance(ends, list) or not ends:
        raise ValueError("Missing clip span or episode timeline")
    start, end = clip["start_ms"], clip["end_ms"]
    if (any(type(t) is not int for t in (start, end, *ends, clip["first_episode"], clip["last_episode"]))
            or any(a > b for a, b in zip([0] + ends, ends)) or not 0 <= start < end <= ends[-1]):
        raise ValueError("Invalid clip span or episode timeline")
    episodes = [i for i, (a, b) in enumerate(zip([0] + ends, ends), 1)
                if a < b and start < b and end > a]
    if (episodes[0] != clip["first_episode"] or episodes[-1] != clip["last_episode"]
            or len(episodes) != episodes[-1] - episodes[0] + 1):
        raise ValueError("Clip span conflicts with episode numbers or crosses a missing episode")
    values = clip.get("spans")
    if values is None or values == []:
        return [(start, end)]
    if not isinstance(values, list):
        raise ValueError("Edit spans must be a list")
    spans = []
    for i, part in enumerate(values, 1):
        if not isinstance(part, dict):
            raise ValueError(f"Invalid edit span {i}")
        a, b = part.get("start_ms"), part.get("end_ms")
        if (type(a) is not int or type(b) is not int or not start <= a < b <= end
                or (spans and a < spans[-1][1])):
            raise ValueError(f"Invalid, overlapping or unordered edit span {i}")
        if spans and a == spans[-1][1]:
            a = spans.pop()[0]
        spans.append((a, b))
    if spans[0][0] != start or spans[-1][1] != end:
        raise ValueError("Edit spans disagree with the clip endpoints")
    return spans


def _index(path):
    data = _probe(path, "-select_streams", "V:0", "-show_packets", "-show_streams",
                  "-show_entries", "stream=time_base,start_pts,nb_frames:packet=pts,flags")
    video = data["streams"][0]
    packets = data["packets"]
    if (not packets or len(packets) != int(video.get("nb_frames", 0))
            or any("D" in p["flags"] or "C" in p["flags"] for p in packets)):
        raise ValueError("Original needs timestamp normalization")
    base = Fraction(video["time_base"])
    pts = sorted(p["pts"] for p in packets)
    if pts[0] != video["start_pts"] or len(set(pts)) != len(pts):
        raise ValueError("Ambiguous original timestamps")
    return [((p - pts[0]) * base * 1000, round(p * base * 1_000_000)) for p in pts]


def _signature(path):
    stat = path.stat()
    return path, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _picture(key, pts, dimensions):
    w, h = dimensions
    normalize = (f"scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2:reset_sar=1,"
                 f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2")
    command = [*_FFMPEG, "-v", "error", "-copyts"]
    if pts > 1_000_000:
        command.extend(["-seek_timestamp", "1", "-ss", f"{pts / 1e6 - 1:.6f}", "-noaccurate_seek"])
    original, _ = _run([*command, "-i", str(key[0]), "-map", "0:V:0", "-vf",
                        f"settb=AVTB,trim=start_pts={pts-1}:end_pts={pts+2},{normalize},{_SCALE}",
                        "-frames:v", "1", "-threads:v", "1", "-f", "rawvideo", "pipe:1"])
    if len(original) != _PIXELS:
        raise ValueError("Original picture not found at its expected timestamp")
    return original


class _SourceCache:
    """One report only. Never reuse an output probe, decode or comparison."""

    def __init__(self):
        self.index = lru_cache(maxsize=32)(lambda key: _index(key[0]))
        self.picture = lru_cache(maxsize=256)(_picture)
        # Prevent simultaneous misses from starting duplicate subprocesses.
        self.index_lock = Lock()
        self.picture_lock = Lock()


def _originals(source, ends, spans, cache):
    # A VFR cut can move the first picture, so sample by ordinal in the
    # retained sequence. Read packet timestamps only once for repeated sources.
    indices = {}
    for start, end in spans:
        frames = []
        for number, (a, b) in enumerate(zip([0] + ends, ends), 1):
            if a >= b or start >= b or end <= a:
                continue
            path = source if number == 1 else source.with_name(f"source-{number}.mp4")
            if path not in indices:
                key = _signature(path.resolve(strict=True))
                with cache.index_lock:
                    indices[path] = key, cache.index(key)
            key, index = indices[path]
            selected = [(number, key, pts) for ms, pts in index if start - a <= ms < end - a]
            if not selected:
                raise ValueError("Edit span contains no displayed frame")
            frames.extend(selected)
        yield frames


def _compare(source, ends, spans, jumps, dimensions, raw, cache):
    frames = []
    positions = set()
    for i, group in enumerate(_originals(source, ends, spans, cache)):
        if 0 < i <= len(jumps):
            jumps[i - 1].update(before_frame=len(frames) - 1, after_frame=len(frames))
            positions.update((len(frames) - 1, len(frames)))
        frames.extend(group)
    if not frames or len(frames) * _PIXELS != len(raw):
        raise ValueError("Original frame count differs, cannot align samples reliably")
    positions.update((0, len(frames) // 2, len(frames) - 1))
    samples = {}
    for n in sorted(positions):
        number, key, pts = frames[n]
        with cache.picture_lock:
            original = cache.picture(key, pts, dimensions)
        actual = raw[n * _PIXELS:(n + 1) * _PIXELS]
        mae = sum(abs(a - b) for a, b in zip(original, actual)) / _PIXELS
        samples[n] = dict(frame=n, episode=number, original_pts_us=pts, luma_mae=round(mae, 3))
    if any(_signature(key[0]) != key for key in {frame[1] for frame in frames}):
        raise ValueError("Original changed during source comparison")
    for jump in jumps:
        jump["max_luma_mae"] = max(samples[jump[key]]["luma_mae"] for key in ("before_frame", "after_frame"))
    return list(samples.values())


def _check(item, stage, clip, layout, cache):
    if stage.get("state") != "ready" or not stage.get("path"):
        raise ValueError(stage.get("error") or "Export is absent or not ready")
    path = Path(stage["path"])
    ends = layout["ends"]
    spans = _spans(clip, ends)
    jumps = []
    expected = 0
    for i, (a, b) in enumerate(spans):
        if i:
            jumps.append(dict(at_ms=expected, from_ms=spans[i - 1][1], to_ms=a))
        expected += b - a
    item.update(span_count=len(spans), jump_cuts=jumps,
                removed_ms=clip["end_ms"] - clip["start_ms"] - expected)
    hold = clip.get("tail_hold_ms", 0)
    if (type(hold) is not int or not (0 <= hold <= 120 or 160 <= hold <= 400)
            or hold >= spans[-1][1] - spans[-1][0]
            or (hold > 120 and (len(spans) != 1 or expected < 6000 or clip["first_episode"] != clip["last_episode"]))):
        raise ValueError("Invalid tail picture hold")
    if hold:
        # Only the picture selection changes. The final kept frame covers
        # the remaining audio and the episode restart must stay at expected.
        spans[-1] = (spans[-1][0], spans[-1][1] - hold)
        item["tail_hold_ms"] = hold
    first = clip["first_episode"]
    boundaries = list(jumps)
    if item["variant"] == "prefixed":
        a, b = ([0] + ends)[first - 1], ends[first - 1]
        item["prefix_boundary"] = dict(at_ms=expected, from_ms=spans[-1][1], to_ms=a)
        boundaries.append(item["prefix_boundary"])
        spans.append((a, b))
        expected += b - a
    item.update(path=str(path), expected_ms=expected,
                start_ms=clip["start_ms"], end_ms=clip["end_ms"])
    streams = _probe(path, "-show_streams")["streams"]
    video = next(s for s in streams if s["codec_type"] == "video")
    audio = next((s for s in streams if s["codec_type"] == "audio"), None)
    silence = any(t["number"] == first == clip["last_episode"] and not t["audio"]
                  for t in layout.get("tracks", []))
    errors = item["errors"]
    if len(streams) != 1 + int(bool(audio)) or video["codec_name"] != "h264":
        errors.append("unexpected_streams")
    if not audio and not silence:
        errors.append("missing_audio")
    if audio and (audio["codec_name"] != "aac" or int(audio["sample_rate"]) != 48000):
        errors.append("unexpected_audio")
    for name, stream, tolerance in (("video", video, 2), ("audio", audio, 25)):
        if not stream:
            continue
        duration = round(float(stream["duration"]) * 1000, 3)
        start = round(float(stream["start_time"]) * 1000, 3)
        item[name] = dict(codec=stream["codec_name"], duration_ms=duration, start_ms=start,
                          error_ms=round(duration - expected, 3))
        if abs(duration - expected) > tolerance or abs(start) > tolerance:
            errors.append(f"{name}_timing")
    item["video"].update(width=video["width"], height=video["height"],
                         avg_frame_rate=video["avg_frame_rate"], frames=int(video["nb_frames"]))
    if audio:
        item["audio"].update(channels=audio["channels"], sample_rate=int(audio["sample_rate"]))
    raw = _decode(path, audio, item)
    if item["decoded_frames"] != item["video"]["frames"]:
        errors.append("frame_count_mismatch")
    if cache is not None:
        try:
            item["source_samples"] = _compare(Path(stage["source"]), ends, spans, boundaries,
                                              (video["width"], video["height"]), raw, cache)
        except (OSError, ValueError, KeyError, IndexError, subprocess.TimeoutExpired) as error:
            item["warnings"].append(f"source_comparison_unavailable: {error}")


def verify(report, *, compare=False, max_sample_mae=None, workers=1):
    if type(workers) is not int or workers not in (1, 2):
        raise ValueError("workers must be 1 or 2")
    if max_sample_mae is not None and (not math.isfinite(max_sample_mae) or max_sample_mae < 0):
        raise ValueError("Source sample tolerance must be finite and non-negative")
    stages = report["stages"]
    clips = stages.get("decision", {}).get("data", {}).get("highlights", [])
    cache = _SourceCache() if compare or max_sample_mae is not None else None

    def check(task):
        rank, clip, variant = task
        name = f"export/{rank}/{variant}"
        item = dict(rank=rank, variant=variant, decoded=False, errors=[], warnings=[])
        try:
            _check(item, stages.get(name, {}), clip, stages["merge"]["data"], cache)
            if max_sample_mae is not None:
                if not item.get("source_samples"):
                    item["errors"].append("source_comparison_unavailable")
                elif any(s["luma_mae"] > max_sample_mae for s in item["source_samples"]):
                    item["errors"].append("source_sample_mismatch")
        except (OSError, ValueError, KeyError, IndexError, StopIteration, subprocess.TimeoutExpired) as error:
            item["errors"].append(str(error) or "Missing video stream")
        item["passed"] = not item["errors"]
        return item

    tasks = ((rank, clip, variant) for rank, clip in enumerate(clips, 1) for variant in report["variants"])
    if workers == 1:
        outputs = list(map(check, tasks))
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            outputs = list(pool.map(check, tasks))
    levels = [o["integrated_lufs"] for o in outputs if o.get("integrated_lufs") is not None]
    samples = [s["luma_mae"] for o in outputs for s in o.get("source_samples", [])]
    jumps = [j for o in outputs for j in o.get("jump_cuts", [])]
    compared = [j["max_luma_mae"] for j in jumps if "max_luma_mae" in j]
    seams = [o["prefix_boundary"] for o in outputs if "prefix_boundary" in o]
    checked = [s["max_luma_mae"] for s in seams if "max_luma_mae" in s]
    summary = dict(requested=report["count"], selected=len(clips), planned_exports=len(outputs),
                   decoded=sum(o["decoded"] for o in outputs), passed=sum(o["passed"] for o in outputs),
                   warnings=sum(bool(o["warnings"]) for o in outputs),
                   failed=sum(not o["passed"] for o in outputs),
                   max_video_error_ms=max((abs(o["video"]["error_ms"]) for o in outputs if "video" in o),
                                          default=None),
                   max_audio_error_ms=max((abs(o["audio"]["error_ms"]) for o in outputs if "audio" in o),
                                          default=None),
                   black_edges=sum(bool(o.get("black_head_frames") or o.get("black_tail_frames")) for o in outputs),
                   short_tails=sum(bool(o.get("short_tail_frames")) for o in outputs),
                   min_lufs=min(levels, default=None), max_lufs=max(levels, default=None),
                   max_true_peak_dbtp=max((o["true_peak_dbtp"] for o in outputs
                                           if o.get("true_peak_dbtp") is not None), default=None),
                   source_frames_compared=len(samples), max_luma_mae=max(samples, default=None),
                   prefix_boundaries=len(seams), prefix_boundaries_compared=len(checked),
                   max_prefix_luma_mae=max(checked, default=None),
                   jump_cuts=len(jumps), jump_cuts_compared=len(compared),
                   max_jump_luma_mae=max(compared, default=None))
    return dict(batch=report["batch"], summary=summary, outputs=outputs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, choices=(1, 2), default=1,
                        help="Concurrent output audits (default: 1). Each decodes the entire output.")
    parser.add_argument("--compare-source", action="store_true",
                        help="Compare first, middle, last and both sides of jump cuts and episode restarts")
    parser.add_argument("--max-sample-mae", type=float,
                        help="Require source comparison and fail if any sampled luma MAE exceeds this value")
    args = parser.parse_args()
    if args.report.resolve() == args.out.resolve() or args.out.suffix.lower() != ".json":
        parser.error("--out must be a separate JSON file")
    if args.max_sample_mae is not None and not 0 <= args.max_sample_mae < math.inf:
        parser.error("--max-sample-mae must be finite and non-negative")
    result = verify(json.loads(args.report.read_text(encoding="utf-8")), compare=args.compare_source,
                    max_sample_mae=args.max_sample_mae, workers=args.workers)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    print(json.dumps(result["summary"], ensure_ascii=False))
    if not result["outputs"] or result["summary"]["failed"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
