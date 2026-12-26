"""Lightweight final-picture checks on a rendered, standalone MP4."""
from pathlib import Path
import re
import subprocess

from .media import media_timeout


_PIXELS = 32 * 32


def _result(kind, *, black=0, length=0, transition=None, ms=None):
    warnings = ["black_frames_at_edge"] if black else ["possible_short_last_shot"] if length else []
    return dict(checked=kind != "unavailable", kind=kind, warnings=warnings,
                high_confidence=kind in ("hard_cut", "black"),
                black_tail_frames=black, short_tail_frames=length,
                short_tail_transition=transition, short_tail_ms=ms)


def _delta(a, b):
    return sum(abs(x-y) for x, y in zip(a, b)) / _PIXELS


def _analyze(raw, log):
    count, extra = divmod(len(raw), _PIXELS)
    if extra or count < 1:
        return _result("unavailable")
    dark = {int(n) for n in re.findall(rb"frame:(\d+) pblack:", log)}
    black = 0
    while count-1-black in dark:
        black += 1
    if black:
        return _result("black", black=black)
    if count < 6:
        return _result("unavailable")
    frames = [raw[i:i+_PIXELS] for i in range(0, len(raw), _PIXELS)]
    # Match scripts.verify_outputs._short_tail, including its last-frame-first
    # precedence. The installed clipper package does not include scripts.
    for length in range(1, 4):
        i = count-length
        a, b = frames[i-1], frames[i]
        if sum(b) < 8 * _PIXELS:
            continue
        delta = _delta(a, b)
        after_black = all(sum(f) <= 4*_PIXELS for f in frames[i-3:i])
        if delta <= 35 and not after_black:
            continue
        # The last encoded picture may be a fraction of a millisecond. Use
        # actual presentation timestamps, never nominal or average frame rate.
        timing = [(int(t), int(d)) for t, d in re.findall(
            rb"\bn:\s*\d+\s+pts:\s*(-?\d+)\s+pts_time:\S+\s+duration:\s*(\d+)", log)]
        ms = None
        if (len(timing) == count and timing[-1][1] > 0
                and all(x[0] < y[0] for x, y in zip(timing, timing[1:]))):
            micros = sum(timing[-1]) - timing[i][0]
            ms = (micros + 999) // 1000
        # Abrupt exposure shifts, rapid motion and fades from black merit
        # a notice only. A strong cut is not permission to remove any audio.
        certain = (ms is not None and 0 < ms <= 120 and delta >= 42
                   and min(sum(a), sum(b)) >= 28*_PIXELS
                   and abs(sum(a)-sum(b)) < .75 * delta * _PIXELS
                   and sum(abs(x-y) >= 28 for x, y in zip(a, b)) >= _PIXELS // 2
                   and all(_delta(frames[j-1], frames[j]) < 16
                           for j in range(i-2, count) if j != i))
        result = _result("hard_cut" if certain else "uncertain", length=length,
                         transition="cut" if delta > 35 else "after_black", ms=ms)
        if not certain and length == 1 and ms and ms <= 60 and count >= 9:
            levels = [sum(f) / _PIXELS for f in frames[-5:]]
            if levels[-1] >= 215 and all(b-a >= 18 for a, b in zip(levels, levels[1:])):
                result["white_rise"] = True  # Require original footage beyond the out point.
        if (not certain and length == 2 and ms and 40 <= ms <= 85 and delta > 35
                and abs(sum(a)-sum(b)) < .4 * delta * _PIXELS
                and all(_delta(frames[j-1], frames[j]) <= 6 for j in range(i-2, count) if j != i)):
            # A hint only. Verify both shots outside the preview before any change.
            result["two_frame_cut"] = True
        return result
    return _result("clean")


def inspect_tail(path: Path) -> dict:
    """Inspect only the rendered tail. The opening check owns the first frames."""
    command = [
        "ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-xerror", "-threads", "2",
        "-sseof", "-0.8", "-i", str(path), "-map", "0:V:0", "-an", "-vf",
        "blackframe=amount=98:threshold=32,settb=AVTB,scale=32:32:flags=area,format=gray,showinfo",
        "-fps_mode", "passthrough", "-threads:v", "1", "-frames:v", "120", "-f", "rawvideo", "pipe:1",
    ]
    try:
        result = subprocess.run(command, capture_output=True, check=True, timeout=min(15, media_timeout()))
        if len(result.stdout) >= 120 * _PIXELS:
            return _result("unavailable")
        return _analyze(result.stdout, result.stderr)
    except (OSError, ValueError, subprocess.SubprocessError):
        return _result("unavailable")
