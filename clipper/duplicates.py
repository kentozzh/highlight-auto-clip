"""Remove at most one verified replay. Repeating the same words is not sufficient."""
import logging
import re
import unicodedata
from array import array
from subprocess import SubprocessError

from .edges import _distance, _frames
from .media import Span
from .speech import _RATE, _audio, _detector, _speech

_MARGIN = 192
_MAX_CHECKS = 2


def _words(text):
    return " ".join(re.findall(r"\w+", unicodedata.normalize("NFKC", text).casefold()))


def _same_sound(samples, period):
    """Check local waveform agreement, including timing and level, across the whole replay."""
    lively = 0
    block = _RATE // 4
    for i in range(0, period, block):
        stop = min(i + block, period)
        a = samples[i:stop]
        b = samples[period + i:period + stop]
        energy = sum(x*x + y*y for x, y in zip(a, b))
        if energy < len(a) * 0.00005:
            continue
        if sum((x-y)**2 for x, y in zip(a, b)) > energy * 0.045:
            return False
        lively += len(a)
    return lively >= _RATE // 2


def _confirmed(source, track, left, gap):
    """Verify two contiguous periods including the pauses around the second line."""
    period = gap.end_ms - gap.start_ms
    origin = track.origin + left - track.start
    context = min(_MARGIN * 2, left - track.start)
    length = 2 * period + context + _MARGIN * 2
    audio = _audio(source, origin - context, length)
    per_ms = _RATE // 1000
    if len(audio) != length * per_ms * 4:
        return False
    samples = array("f", audio)[context * per_ms:]
    if not _same_sound(samples, period * per_ms):
        return False
    runs = _speech(_detector(), audio, left - context)
    for edge in (gap.start_ms, gap.end_ms):
        if any(s.start_ms < edge + _MARGIN and edge - _MARGIN < s.end_ms for s in runs):
            return False
    for start in (left, gap.start_ms):
        if sum(max(0, min(s.end_ms, start + period) - max(s.start_ms, start)) for s in runs) < 600:
            return False

    frames = _frames(source, track.origin, gap.end_ms - track.start, lookbehind_ms=2 * period)
    first = [f for f in frames if left <= f.ms + track.start < gap.start_ms]
    second = [f for f in frames if gap.start_ms <= f.ms + track.start < gap.end_ms]
    if len(first) != len(second) or len(first) < 12:
        return False
    # A static card plus repeated speech can be deliberate emphasis. Require
    # motion and compare every decoded picture to protect brief reaction shots.
    if not any(_distance(first[0], f) > 4 for f in first):
        return False
    return all(abs(b.ms - a.ms - period) <= 3 and _distance(a, b) <= 2.5
               and sum(abs(x-y) > 16 for x, y in zip(a.pixels, b.pixels)) <= 12
               for a, b in zip(first, second))


def duplicate_gap(sources, timeline, cut: Span, core: Span,
                  lines: list[tuple[Span, str, str]]) -> Span | None:
    """Return the second copy as a removable global interval, or leave the cut intact."""
    checks = 0
    for i, ((a, speaker, text), (b, other, again)) in enumerate(zip(lines, lines[1:])):
        if not speaker.strip() or speaker != other or not cut.start_ms < a.start_ms < b.end_ms < cut.end_ms:
            continue
        pause = b.start_ms - a.end_ms
        duration = a.end_ms - a.start_ms
        if not (500 <= pause <= 1600 and 1500 <= duration <= 8000
                and abs(b.end_ms - b.start_ms - duration) <= 50):
            continue
        words = _words(text)
        if len(words.replace(" ", "")) < 16 or words != _words(again):
            continue
        # Delete exactly one period, from the midpoint of one pause to
        # the same phase of the next. Keep both edit handles and the anchor.
        period = b.start_ms - a.start_ms
        left = a.start_ms - pause // 2
        gap = Span(left + period, left + 2 * period)
        if (left < cut.start_ms or gap.end_ms + 500 > cut.end_ms
                or (core.start_ms < gap.end_ms and gap.start_ms < core.end_ms)):
            continue
        if any(j not in (i, i+1) and s.start_ms < gap.end_ms + _MARGIN and s.end_ms > left
               for j, (s, _, _) in enumerate(lines)):
            continue
        try:
            parts = timeline.pieces(Span(left, gap.end_ms + _MARGIN * 2))
            if len(parts) != 1 or not parts[0][0].audio:
                continue
            track, _ = parts[0]
            checks += 1
            if _confirmed(sources[track.number - 1], track, left, gap):
                return gap
        except (OSError, ValueError, RuntimeError, SubprocessError):
            logging.getLogger(__name__).warning("Replay verification unavailable", exc_info=True)
            return None
        if checks >= _MAX_CHECKS:
            break
    return None
