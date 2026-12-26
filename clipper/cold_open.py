"""Shorten a verified walk-in before dialogue without dropping the first voice."""
from dataclasses import replace
import logging
import re
from subprocess import SubprocessError

from .edges import _distance, _frames
from .lead_in import _headroom
from .media import Span
from .pacing import Edit, LEAD_REASONS, Removal, _calm_prefix, _voices

_LOG = logging.getLogger(__name__)
# Scene records are in English. A later walk-away, chase, fall or reveal
# isn't permission to remove the first action.
_APPROACH = re.compile(
    r"\b(?:walks?|walking|strides?|strolls?)\b[^.;!?]{0,35}\b(?:towards?|into|down|through|along)\b"
    r"|(?:走向|走进|步入|沿着.{0,6}走)", re.I)
_ACTION = re.compile(
    r"\b(?:after|then|suddenly|chase\w*|run\w*|rush\w*|fall\w*|hit\w*|slap\w*|fight\w*|"
    r"reveal\w*|grab\w*|threat\w*|carry\w*|holding|shows?|hands?|flashback|weapon|knife|gun)\b"
    r"|突然|追赶|摔|打斗|闪回", re.I)


def _covered(pixels, reverse):
    """Width of the contiguous low-contrast vertical area on a 32x32 edge."""
    for i in range(32):
        column = pixels[(31-i if reverse else i)::32]
        if max(column) - min(column) > 32:
            return i
    return 32


def _reveal(frames, start, limit):
    """Require a foreground obstruction steadily uncovering a textured scene."""
    pictures = [f for f in frames if start <= f.ms <= limit]
    if (len(pictures) < 12 or pictures[0].ms-start > 80 or limit-pictures[-1].ms > 80
            or any(not f.visible for f in pictures)):
        return None
    first = pictures[0].pixels
    reverse = _covered(first, True) > _covered(first, False)
    covered = _covered(first, reverse)
    if not 22 <= covered <= 30:
        return None
    low = covered
    for a, b in zip(pictures, pictures[1:]):
        width = _covered(b.pixels, reverse)
        if (not 0 < b.ms-a.ms <= 80 or _distance(a, b) > 8
                or width > low+1 or low-width > 3):
            return None
        # A small action in the visible strip can disappear in the full
        # picture average. Ignore only the moving edge and its fringe.
        if sum(abs(x-y) > 32 for i, (x, y) in enumerate(zip(a.pixels, b.pixels))
               if (31-i%32 if reverse else i%32) > low) > 16:
            return None
        low = min(low, width)
        # Keep part of the reveal and the entire unobstructed approach.
        if 4 <= width <= 8:
            return b.ms
    if covered - low >= 8 and low <= 20:
        return pictures[-1].ms
    return None


def _point(source, track, local, until, first):
    start = local.start_ms
    # Probe from the exact proposed start as well as with preroll. A short
    # utterance can be visible to the detector on just one frame alignment.
    runs = _voices(source, track, start, first+1200)
    if not any(abs(v.start_ms-first) <= 800 for v in runs):
        return None
    if start:
        runs += _voices(source, track, max(0, start-800), first+1200)
    voice = min(v.start_ms for v in runs if v.end_ms > start-160)
    limit = min(until, voice-240, first-1500)
    if limit-start < 800:
        return None
    frames = _frames(source, track.origin, limit, lookbehind_ms=limit-start+120)
    first_frame = next((f for f in frames if f.ms >= start), None)
    if first_frame is None:
        return None
    if max(_covered(first_frame.pixels, side) for side in (True, False)) >= 22:
        return _reveal(frames, start, limit)
    # For an unobstructed walk require a calm, continuous setup, including
    # the first 600 ms after the proposed in point.
    if voice >= first-800 and _calm_prefix(frames, start, limit+600):
        return max(f.ms for f in frames if start <= f.ms <= limit)
    return None


def improve_opening(sources, timeline, edit: Edit, candidate, evidence) -> Edit:
    """Propose a bounded in-point change for normal trial rendering and screening."""
    if (edit.duration < 15000 or edit.restored_ms or len(candidate.events) != 1
            or candidate.pick.anchor_id in candidate.events
            or any(g.reason in LEAD_REASONS for g in edit.removals)):
        return edit
    description = candidate.evidence[:160]
    walk = _APPROACH.search(description)
    if (not walk or re.search(r"[.;!?。！？]", description[:walk.start()])
            or _ACTION.search(description[:walk.end()+24])):
        return edit
    head = edit.spans[0]
    start = head.start_ms
    # A long scene may have been clipped down to its second beat. Its
    # opening description is then no evidence about this particular frame.
    event = evidence.events.get(candidate.events[0])
    if not event or abs(event.start_ms-start) > 400:
        return edit
    lines = [s for s, _, _ in evidence.turns if s.end_ms > start and s.start_ms < head.end_ms]
    if len(lines) < 2:
        return edit
    first = min(s.start_ms for s in lines)
    if not 3200 <= first-start <= 8000:
        return edit
    track, local = timeline.pieces(head)[0]
    if not track.audio or first + 1200 > min(track.end, head.end_ms):
        return edit
    total = edit.spans[-1].end_ms - start
    spent = sum(g.end_ms - g.start_ms for g in edit.removals)
    budget = min(9000, total//5) - spent
    cut = min((s for s in evidence.shots if s > start+120), default=first)
    until = min(start+min(2800, budget), cut-1000, candidate.core.start_ms-400)
    if until-start < 800:
        return edit
    try:
        point = _point(sources[track.number-1], track, local, until-track.start, first-track.start)
        if point is None or not 800 <= track.start+point-start <= budget:
            return edit
        new_start = track.start+point
        spans = (Span(new_start, head.end_ms), *edit.spans[1:])
        level = max(edit.attenuation_db, _headroom(sources, timeline, spans))
    except (OSError, SubprocessError, ValueError, RuntimeError) as error:
        _LOG.warning("Skipping walk-in trim at %s ms: %s", start, error)
        return edit
    return replace(edit, spans=spans, removals=(Removal(start, new_start, "setup"), *edit.removals),
                   attenuation_db=level)
