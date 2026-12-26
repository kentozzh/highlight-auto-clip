"""Remove a few leaked pictures of the next shot at a proposed out point."""
from array import array
from bisect import bisect_left
from fractions import Fraction
import re
import subprocess
from dataclasses import dataclass, replace
from itertools import pairwise
from pathlib import Path

from .audio_joins import _db
from .media import Span, _cuts, _read_timeline, container_start_ms, media_timeout
from .speech import _FRAME_BYTES, _RATE, _audio, _detector, speech_near_tail


_SIZE = 32 * 32
_FLASH_MS = 160


@dataclass(frozen=True)
class _Frame:
    ms: int
    pixels: bytes

    @property
    def dark(self):
        return sum(v < 18 for v in self.pixels) >= _SIZE * 0.98 and sum(self.pixels) < _SIZE * 7

    @property
    def visible(self):
        return sum(self.pixels) > _SIZE * 28


def _frames(source: Path, origin: int, end: int, *, lookbehind_ms: int = 2400) -> list[_Frame]:
    """Decode a short window on the original clock, including the next shot."""
    try:
        base = container_start_ms(source)
    except ValueError as exc:
        if str(exc) == "Source contains no video stream":
            return []
        raise
    if base is None:
        return []
    seek = max(0, origin + end - base - lookbehind_ms)
    result = subprocess.run([
        "ffmpeg", "-nostdin", "-nostats", "-hide_banner", "-xerror", "-copyts",
        "-ss", f"{seek / 1000:.3f}", "-t", f"{(lookbehind_ms + 800) / 1000:.3f}",
        "-threads", "2", "-i", str(source),
        "-map", "0:V:0", "-vf", "settb=AVTB,scale=32:32:flags=area,format=gray,showinfo",
        "-fps_mode", "passthrough", "-threads:v", "1", "-f", "rawvideo", "pipe:1",
    ], capture_output=True, check=True, timeout=media_timeout())
    pts = [int(p) // 1000 - origin for p in re.findall(rb"\bn:\s*\d+\s+pts:\s*(-?\d+)", result.stderr)]
    if len(pts) * _SIZE != len(result.stdout) or any(a >= b for a, b in zip(pts, pts[1:])):
        return []
    return [_Frame(t, result.stdout[i * _SIZE:(i + 1) * _SIZE]) for i, t in enumerate(pts)]


def _distance(a: _Frame, b: _Frame) -> float:
    return sum(abs(x - y) for x, y in zip(a.pixels, b.pixels)) / _SIZE


def _quiet_seam(sources, left, right, overrun):
    """Require an already quiet ending and a speech-free episode change."""
    if not (left.audio or right.audio):
        return True
    context = 3200
    if min(left.end - left.start, right.end - right.start) < context:
        return False
    unit = _RATE // 1000
    size = context * unit * 4
    before = (_audio(sources[left.number - 1], left.origin + left.end - left.start - context, context)
              if left.audio else bytes(size))
    after = (_audio(sources[right.number - 1], right.origin, context) if right.audio else bytes(size))
    if len(before) != size or len(after) != size:
        return False
    if not (_db(array("f", before)[-80*unit:]) < -40 and _db(array("f", after)[:overrun*unit]) < -40):
        return False
    vad = _detector()
    vad.reset()
    raw = before + after
    for index in range(0, size + (overrun + 160)*unit*4, _FRAME_BYTES):
        score = vad.process(raw[index:index+_FRAME_BYTES])
        if index >= size - 160*unit*4 and not 0 <= score < .2:
            return False
    return True


def trim_visual_overrun(sources, timeline, candidate, evidence):
    """Clamp a coarse visual event to its episode when the next scene leaked in."""
    pick, span, core = candidate.pick, candidate.span, candidate.core
    if (candidate.events != [pick.event_id] or pick.anchor_id != pick.event_id
            or pick.through_event_id or core != evidence.events.get(pick.event_id)
            or pick.end_ms != core.end_ms or span.end_ms != core.end_ms):
        return candidate
    parts = timeline.pieces(span)
    if len(parts) != 2:
        return candidate
    (left, _), (right, local) = parts
    stop = left.end
    # A continuing event, an explicit extension or an ambiguous scene end
    # cannot be shortened on the strength of an episode boundary alone.
    if (not 0 < local.end_ms <= 120 or stop - core.start_ms < 1200
            or not any(s.start_ms == span.end_ms for s in evidence.events.values())
            or any(s.start_ms < span.end_ms + 160 and s.end_ms > stop - 160
                   for s in evidence.lines.values())
            or any(s["start_ms"] < span.end_ms + 160 and s["end_ms"] > stop - 160
                   for s in timeline.subtitles)):
        return candidate
    try:
        previous, following = sources[left.number - 1], sources[right.number - 1]
        cut, = _cuts(_read_timeline(following), [local], "highlight")
        count = cut.past_frame - cut.first_frame
        if not 1 <= count <= 3:
            return candidate
        # Verify the last outgoing picture and the new shot with the original
        # timestamps. A brief flash or matching shot across files stays intact.
        a = _frames(previous, left.origin, stop - left.start)
        b = _frames(following, right.origin, local.end_ms)
        if (len(a) < 2 or len(b) < count + 1 or abs(b[0].ms) > 1
                or not 0 < stop - left.start - a[-1].ms <= 80
                or not a[-1].visible or _distance(a[-2], a[-1]) >= 18
                or any(not f.visible or _distance(a[-1], f) < 42 for f in b[:count+1])
                or sum(abs(x-y) >= 28 for x, y in zip(a[-1].pixels, b[0].pixels)) < _SIZE // 2
                or not _quiet_seam(sources, left, right, local.end_ms)):
            return candidate
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
        return candidate
    # Retain the original pick for audit, but prevent repair from extending
    # the edit back into the rejected frames.
    return replace(candidate, span=Span(span.start_ms, stop), core=Span(core.start_ms, stop),
                   bounds=Span(candidate.bounds.start_ms, stop))


def _black_hold(frames: list[_Frame], n: int, end: int) -> tuple[int, int] | None:
    """A cut just inside the black pause between a fade-out and a new shot."""
    i = n - 1
    while i and frames[i-1].dark:
        i -= 1
    if i < 3 or end - frames[i].ms > _FLASH_MS:
        return None
    j = n
    while j < len(frames) and frames[j].dark:
        j += 1
    # Require a sustained hold and a visible return, not a terminal fade,
    # a transient exposure dip or a timestamp gap.
    if (j-i < 5 or j == len(frames)
            or frames[j].ms - frames[i].ms < 400
            or any(b.ms-a.ms > _FLASH_MS for a, b in pairwise(frames[i-3:j+1]))
            or not any(a.visible and b.visible for a, b in pairwise(frames[j:j+5]))):
        return None
    # Keep every frame of the fade. A dim image or a hard cut to black is
    # insufficient evidence to shorten a deliberate ending.
    a, b, c = (sum(f.pixels) / _SIZE for f in frames[i-3:i])
    if a < 28 or a-b < 3 or b-c < 3 or any(any(f.pixels) for f in frames[i:n]):
        return None
    return frames[i].ms, frames[j].ms


def _proposal(frames: list[_Frame], end: int, *, trim_black: bool = True) -> tuple[int, int] | None:
    """Return (new end, start of next shot), both relative to first picture."""
    n = sum(f.ms < end for f in frames)
    if n < 5 or len(frames) < n + 2:
        return None
    if frames[n-1].dark:
        return _black_hold(frames, n, end) if trim_black else None
    for i in range(n-1, max(1, n-5), -1):
        if end - frames[i].ms > _FLASH_MS:
            break
        if frames[i-1].dark and not frames[i].dark:
            # The picture has already faded out, then a new scene starts to
            # appear. Keep every visible fade frame, omit the black hold.
            j = i-1
            while j and frames[j-1].dark:
                j -= 1
            if (frames[i].ms - frames[j].ms >= 400 and i-j >= 5
                    and any(f.visible for f in frames[:j] if frames[j].ms - f.ms <= 400)
                    and any(f.visible for f in frames[i:n+3])):
                return frames[j].ms, frames[i].ms
            continue
        # Require two internally stable shots separated by a large, spatially
        # broad change. A flash, camera motion or subtitle is insufficient.
        before, after = frames[i-1], frames[i]
        if before.dark or not after.visible or _distance(before, after) < 42:
            continue
        changed = sum(abs(a - b) >= 28 for a, b in zip(before.pixels, after.pixels))
        if (changed >= _SIZE * 0.5 and _distance(frames[i-2], before) < 18
                and all(_distance(after, f) < 20 for f in frames[i+1:n+2])):
            return after.ms, after.ms
    return None


def _white_transition(frames: list[_Frame], end: int) -> int | None:
    """Find a short fade through white into a different, stable shot."""
    nearby = [f for f in frames if end - 600 <= f.ms <= end + 320]
    levels = [sum(f.pixels) / _SIZE for f in nearby]
    peaks = [i for i, v in enumerate(levels) if v >= 230]
    if not 1 <= len(peaks) <= 2 or peaks[-1] - peaks[0] != len(peaks) - 1:
        return None
    a, b = peaks[0], peaks[-1]
    if nearby[b].ms >= end or any(sum(v >= 204 for v in nearby[i].pixels) < .95 * _SIZE for i in peaks):
        return None
    left, right = a, b
    while left and levels[left] - levels[left-1] >= 18:
        left -= 1
    while right+1 < len(levels) and levels[right] - levels[right+1] >= 18:
        right += 1
    if (min(a-left, right-b) < 3 or left < 2 or right+2 >= len(levels)
            or not 0 < end-nearby[right].ms <= 100
            or any(not 15 <= y.ms-x.ms <= 60 for x, y in pairwise(nearby[left-2:right+3]))):
        return None
    # Exclude flashes returning to the same picture and abrupt camera motion.
    first, last = nearby[left], nearby[right]
    if (not first.visible or not last.visible or _distance(first, last) < 42
            or any(_distance(first, x) >= 16 for x in nearby[left-2:left])
            or any(_distance(last, x) >= 16 for x in nearby[right+1:right+3])):
        return None
    # A uniform exposure change preserves the spatial pattern.
    offset = levels[left] - levels[right]
    if sum(abs(x-y-offset) for x, y in zip(first.pixels, last.pixels)) < 32 * _SIZE:
        return None
    return nearby[left+1].ms


def _picture_hold(source, boundary, end, *, transition=False, expected_frames=None):
    """Resolve a rounded probe time on the exact clock used by media.export."""
    if boundary is None:
        return 0
    times = _read_timeline(source).frames
    first = bisect_left(times, Fraction(boundary-1, 1000))
    past = bisect_left(times, Fraction(end, 1000))
    if not 0 < first < past or (expected_frames is not None and past-first != expected_frames):
        return 0
    aligned = int(times[first]*1000)
    if (abs(aligned-boundary) > 1 or not 0 < aligned-times[first-1]*1000 <= 80
            or first+1 < past and int(times[first+1]*1000) <= boundary+1):
        return 0
    duration = end-aligned
    if transition:
        return duration if 5 <= past-first <= 12 and 160 <= duration <= 400 else 0
    return duration if 1 <= past-first <= 3 and 0 < duration <= 120 else 0


def _transition_hold(source, frames, end):
    return _picture_hold(source, _white_transition(frames, end), end, transition=True)


def _fractional_hold(source, frames, end):
    # A frame at e.g. 80416 2/3 ms belongs to a cut ending at 80417 ms.
    # The rounded probe clock may place it at the (exclusive) end instead.
    if not any(f.ms == end for f in frames):
        return 0
    if _proposal(frames, end+1, trim_black=False) != (end, end):
        return 0
    return _picture_hold(source, end, end, expected_frames=1)


def refine_tail(sources, timeline, cut: Span, core: Span, *, visual_anchor: bool = False,
                trim_black: bool = True, guarded_hold: list[int] | None = None,
                protect_transition: bool = False) -> Span:
    """Shorten a confirmed shot leak without deleting a line or a required beat."""
    track, local = timeline.pieces(cut)[-1]
    source = sources[track.number - 1]
    if local.end_ms - local.start_ms < 500 or not source.is_file():
        return cut
    frames = _frames(source, track.origin, local.end_ms)
    if (protect_transition and guarded_hold is not None and not visual_anchor and track.audio
            and cut.start_ms >= track.start and local.end_ms-local.start_ms >= 6000):
        hold = _transition_hold(source, frames, local.end_ms)
        if (hold and core.start_ms < cut.end_ms-hold
                and not any(cut.end_ms-hold <= s["start_ms"] < cut.end_ms for s in timeline.subtitles)):
            guarded_hold.append(hold)
            return cut
    proposal = _proposal(frames, local.end_ms, trim_black=trim_black)
    if proposal is None:
        if (guarded_hold is not None and not visual_anchor and track.audio
                and cut.start_ms >= track.start and cut.end_ms-core.start_ms > 1):
            hold = _fractional_hold(source, frames, local.end_ms)
            if hold:
                guarded_hold.append(hold)
        return cut
    end, next_shot = proposal
    absolute = track.start + end
    if (end <= local.start_ms + 250 or absolute <= core.start_ms
            or cut.end_ms - absolute > min(1800, (cut.end_ms - cut.start_ms) // 6)):
        return cut
    # Only independently verified black frames may extend the adjustment
    # beyond a visual anchor's tolerance. Spoken anchors are always strict.
    protected = track.start + min(next_shot, local.end_ms) + 350 if visual_anchor else absolute
    if protected < core.end_ms or (track.audio and speech_near_tail(source, track.origin, end, local.end_ms)):
        # Preserve the full soundtrack and anchor. Only a verified hard cut
        # (not a fade or black hold) can use the previous picture as a bridge.
        hold = local.end_ms - end
        if (guarded_hold is not None and not visual_anchor and track.audio and end == next_shot
                and 0 < hold <= 120 and end-local.start_ms >= 500
                and 1 <= sum(end <= f.ms < local.end_ms for f in frames) <= 3
                and any(0 < end-f.ms <= 80 for f in frames)):
            aligned = _picture_hold(source, end, local.end_ms)
            if aligned:
                guarded_hold.append(aligned)
        return cut
    return Span(cut.start_ms, absolute)
