"""Restore one missing question before an opening answer, on the original clock."""
from dataclasses import replace
from itertools import pairwise
import logging
import re
from subprocess import SubprocessError

from .edges import _frames
from .lead_in import _headroom
from .media import Span
from .pacing import Edit, LEAD_REASONS, _hard_cut, _text, _voices

_LOG = logging.getLogger(__name__)


def _question(start, subtitles, candidate, turns):
    pairs = []
    for (q, who, question), (a, other, reply) in pairwise(turns):
        if (not start-3800 <= q.start_ms <= start-500 or q.end_ms-q.start_ms < 600
                or not 0 <= a.start_ms-q.end_ms <= 450 or not start-1500 <= a.start_ms <= start+400
                or a.end_ms <= start or a.end_ms-a.start_ms < 350):
            continue
        # Compare speakers inside one analysis window only. If the window ends
        # mid-reply, the embedded caption must supply the missing end time.
        words = question.strip()
        if (who == other or who.partition("-")[0] != other.partition("-")[0]
                or not words.endswith(("?", "？")) or re.search(r"[.?!。！？…]", words[:-1])
                or len(_text(words)) < 6 or len(_text(reply)) < 3):
            continue
        cues = [c for c in subtitles if c["end_ms"] > q.start_ms-200
                and c["start_ms"] < min(a.end_ms, start+800)]
        end = a.end_ms
        if cues:
            if len(cues) != 2:
                continue
            first, second = cues
            if (_text(first["text"]) != _text(words) or _text(second["text"]) != _text(reply)
                    or abs(first["start_ms"]-q.start_ms) > 80 or abs(first["end_ms"]-q.end_ms) > 120
                    or abs(second["start_ms"]-a.start_ms) > 120 or first["end_ms"] > second["start_ms"]):
                continue
            end = second["end_ms"]
        else:
            # Without timed text require both quotes in the selected event.
            quoted = _text(candidate.evidence)
            if len(_text(reply)) < 6 or _text(words) not in quoted or _text(reply) not in quoted:
                continue
        if (end >= start+250 and end >= a.start_ms+350
                and not any(s != q and s != a and s.start_ms < start and s.end_ms > q.start_ms-200
                            for s, _, _ in turns)):
            pairs.append((q, Span(a.start_ms, end)))
    return pairs[0] if len(pairs) == 1 else None


def restore_context(sources, timeline, edit, candidate, evidence) -> Edit:
    """A short, reversible same-episode extension before the regular review."""
    first = edit.spans[0]
    start = first.start_ms
    if (edit.restored_ms or edit.duration < 15000 or len(candidate.events) != 1
            or candidate.pick.anchor_id in candidate.events
            or any(g.reason in LEAD_REASONS for g in edit.removals)
            or not any(s.start_ms <= candidate.core.start_ms and s.end_ms >= candidate.core.end_ms
                       for s in edit.spans)):
        return edit
    pair = _question(start, timeline.subtitles, candidate, evidence.turns)
    if not pair:
        return edit
    q, answer = pair
    track, local = timeline.pieces(first)[0]
    budget = min(3800, edit.duration//6)
    if (not track.audio or q.start_ms < max(track.start+600, candidate.bounds.start_ms, start-budget)
            or answer.end_ms > track.start+local.end_ms
            or not any(abs(t-q.start_ms) <= 300 for t in evidence.shots)):
        return edit
    try:
        source = sources[track.number-1]
        point = q.start_ms-track.start
        cut = _hard_cut(_frames(source, track.origin, point), point)
        if cut is None or not point-240 <= cut <= point:
            return edit
        target = track.start+cut
        if (target < max(candidate.bounds.start_ms, start-budget)
                or any(c["start_ms"] < q.start_ms-80 and c["end_ms"] > target for c in timeline.subtitles)
                or any(s.start_ms < q.start_ms and s.end_ms > target for s, _, _ in evidence.turns)):
            return edit
        runs = _voices(source, track, max(0, local.start_ms-6400), local.start_ms+2600)
        # A hard cut exactly at the caption gets at least three VAD frames
        # before the first word. Continuous speech across the Q/A is valid.
        voice = [v for v in runs if v.end_ms > cut-200]
        margin = 96 if cut == point else 160
        if (not voice or not margin <= voice[0].start_ms-cut <= 600
                or voice[0].start_ms+200 > q.end_ms-track.start
                or not any(v.start_ms < answer.end_ms-track.start-100
                           and v.end_ms >= local.start_ms+200 for v in voice)):
            return edit
        spans = (Span(target, first.end_ms), *edit.spans[1:])
        attenuation = max(edit.attenuation_db, _headroom(sources, timeline, spans))
    except (OSError, SubprocessError, RuntimeError, ValueError) as error:
        _LOG.warning("Keeping original opening at %s ms after context probe failed: %s", start, error)
        return edit
    return replace(edit, spans=spans, restored_ms=start-target,
                   restored_reason="question_answer", attenuation_db=attenuation)
