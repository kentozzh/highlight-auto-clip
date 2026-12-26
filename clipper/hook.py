"""Shorten a continuous group walk-in that delays an immediate exchange."""
from dataclasses import replace
from itertools import pairwise
import logging
import re
from subprocess import SubprocessError

from .edges import _frames
from .media import Span
from .pacing import Edit, LEAD_REASONS, Removal, _calm_prefix, _hard_cut, _voices

_LOG = logging.getLogger(__name__)
_APPROACH = re.compile(r"\b(?:approach(?:es|ing)?|walk(?:s|ing)? (?:towards?|up to|in(?:to)?))\b", re.I)
_ACTION = re.compile(
    r"\b(?:after|then|suddenly|away|chase\w*|run\w*|rush\w*|fall\w*|hit\w*|slap\w*|fight\w*|"
    r"reveal\w*|grab\w*|threat\w*|carry\w*|hold\w*|show\w*|hands?|flashback|weapon|knife|gun|"
    r"shock\w*|cry\w*|gasp\w*|smil\w*|point\w*|react\w*|subtitle\w*|caption\w*|text)\b", re.I)


def _walk_in(description, detail=None):
    # Both the event summary and the following visual evidence must describe
    # an approach. A later walk or a reaction in either account is insufficient.
    sentences = (re.split(r"(?<=[.!?])\s+", description, maxsplit=2) if detail is None
                 else [re.split(r"(?<=[.!?])\s+", text, maxsplit=1)[0] for text in (description, detail)])
    if len(sentences) < 2:
        return False
    for sentence in sentences[:2]:
        walk = _APPROACH.search(sentence[:150])
        if not walk or _ACTION.search(sentence[:walk.end()+20]):
            return False
    return True


def _in_point(source, track, start, shot, first, budget):
    # Validate the complete original shot, including the retained establishing
    # portion. Overlapping windows allow slow cumulative displacement.
    frames = _frames(source, track.origin, shot, lookbehind_ms=shot-start+160)
    end = _hard_cut(frames, shot)
    if end is None or abs(end-first) > 250:
        return None
    pictures = [f for f in frames if start <= f.ms < end]
    if not pictures or end-pictures[-1].ms > 80:
        return None
    last = pictures[-1].ms
    for a in range(start, last-400, 400):
        if not _calm_prefix(pictures, min(a, last-800), min(a+800, last)):
            return None
    if any(sum(abs(x-y) > 25 for x, y in zip(a.pixels, b.pixels)) > 16 for a, b in pairwise(pictures)):
        return None
    point = max((f.ms for f in pictures if f.ms <= min(end-850, start+budget)), default=start)
    if point-start < 900:
        return None
    # Probe two alignments, including at episode zero. Retain the whole
    # reaction shot and require the first real voice to agree with its clock.
    for begin in (start, start-800 if start >= 800 else start+16):
        runs = _voices(source, track, begin, first+1500)
        voice = next((v for v in runs if v.end_ms > start-160), None)
        if not voice or not end-120 <= voice.start_ms <= end+550:
            return None
    return point


def tighten_approach(sources, timeline, edit: Edit, candidate, evidence) -> Edit:
    """Propose one bounded setup trim before normal peak checks and screening."""
    head = edit.spans[0]
    start = head.start_ms
    if (edit.duration < 15000 or edit.restored_ms or len(candidate.events) != 1
            or candidate.pick.anchor_id in candidate.events
            or any(g.reason in LEAD_REASONS for g in edit.removals)):
        return edit
    descriptions = next(((event, detail) for window in getattr(evidence, "catalog", ())
                         for key, _, _, event, detail in window["events"] if key == candidate.events[0]),
                        (candidate.evidence, None))
    if not _walk_in(*descriptions):
        return edit
    event = evidence.events.get(candidate.events[0])
    lines = [(s, k) for s, k, _ in evidence.turns if s.end_ms > start and s.start_ms < head.end_ms]
    if not event or abs(event.start_ms-start) > 250 or len(lines) < 2:
        return edit
    (opening, speaker), (reply, other) = lines[:2]
    first = opening.start_ms
    shot = min((s for s in evidence.shots if s > start+120), default=None)
    if (shot is None or abs(shot-first) > 300 or not 2200 <= first-start <= 3800
            or speaker == other or speaker.partition("-")[0] != other.partition("-")[0]
            or not 0 <= reply.start_ms-opening.end_ms <= 1300 or reply != candidate.core
            or reply.end_ms > head.end_ms or any(c["start_ms"] < first-300 and c["end_ms"] > start
                                                 for c in timeline.subtitles)):
        return edit
    track, local = timeline.pieces(head)[0]
    spent = sum(g.end_ms-g.start_ms for g in edit.removals)
    budget = min(2200, min(9000, (edit.spans[-1].end_ms-start)//5)-spent)
    if not track.audio or reply.end_ms > track.end or budget < 900:
        return edit
    try:
        point = _in_point(sources[track.number-1], track, local.start_ms,
                          shot-track.start, first-track.start, budget)
    except (OSError, SubprocessError, ValueError, RuntimeError) as error:
        _LOG.warning("Keeping original group entrance at %s ms: %s", start, error)
        return edit
    if point is None:
        return edit
    target = track.start+point
    return replace(edit, spans=(Span(target, head.end_ms), *edit.spans[1:]),
                   removals=(Removal(start, target, "setup"), *edit.removals))
