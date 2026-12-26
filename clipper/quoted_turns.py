"""Diagnose a quoted line that falls wholly beyond an episode boundary."""
import re

from .event_similarity import _compact, _units


_QUOTES = re.compile(r'"([^"\n]{6,180})"|“([^”\n]{6,180})”|「([^」\n]{6,180})」')


def omitted_quote(candidate, evidence, timeline, spans=None):
    """Return one independently timed omission, never extend or reject the edit.

    With no spans this describes the nomination. Pass the actual edit's spans
    to verify the omission again after alignment and pacing.
    """
    pick = candidate.pick
    if (candidate.events != [pick.event_id] or pick.anchor_id not in evidence.lines
            or pick.through_event_id or pick.setup_id or pick.response_id or candidate.required):
        return None
    cuts = (candidate.span,) if spans is None else spans
    if not cuts:
        return None
    first, last = cuts[0].start_ms, cuts[-1].end_ms
    track = next((t for t in timeline.tracks if t.start <= first < last <= t.end), None)
    if not track or not track.audio:
        return None
    neighbours = []
    for other in timeline.tracks:
        if not other.audio:
            continue
        if (other.number + 1 == track.number and other.end == track.start
                and first - track.start <= 500):
            neighbours.append(("head", other))
        if (other.number == track.number + 1 and other.start == track.end
                and track.end - last <= 500):
            neighbours.append(("tail", other))
    if not neighbours:
        return None
    # Check the complete dialogue, including repeated lines outside this
    # analysis window. Catalog descriptions alone cannot locate a quotation.
    lines = [(s, _compact(text)) for s, _, text in evidence.turns]
    hits = []
    for match in _QUOTES.finditer(candidate.evidence):
        quote = match.group(match.lastindex).strip()
        key = _compact(quote)
        if _units(key) < 16 or len(set(key)) < 6 or not any(c.isalpha() for c in key):
            continue
        found = [(s, text) for s, text in lines if key in text]
        if len(found) != 1 or found[0][1].count(key) != 1:
            continue
        line, text = found[0]
        # Reject weak fragments embedded in a much longer transcription.
        if len(key) * 2 < len(text) or not (text.startswith(key) or text.endswith(key)):
            continue
        ids = [k for k, span in evidence.lines.items() if span == line]
        if len(ids) != 1:
            continue
        for edge, other in neighbours:
            if not other.start <= line.start_ms < line.end_ms <= other.end:
                continue
            gap = first - line.end_ms if edge == "head" else line.start_ms - last
            if 0 <= gap <= 2500 and line.end_ms - line.start_ms + gap <= 8000:
                hits.append(dict(event_id=pick.event_id, line_id=ids[0], edge=edge, quote=quote,
                                 start_ms=line.start_ms, end_ms=line.end_ms,
                                 gap_ms=gap, cross_episode=True))
    return hits[0] if len(hits) == 1 else None
