"""Recover a short missing premise when the first line starts with a response."""
import logging
import math
import re
import subprocess
from subprocess import SubprocessError

from .edges import _distance, _frames
from .media import Span, media_timeout
from .pacing import Edit, LEAD_REASONS, _hard_cut, _text, _voices

_LOG = logging.getLogger(__name__)
_SECOND = re.compile(r"[.?!。！？]\s*(?:(?:he|she|they|él|ella|ellos|ellas)\b|[他她])", re.I)
_REQUEST = re.compile(r"\b(?:quiero que|exijo|ordeno|i want|i demand|i insist)\b|我要|我要求|我命令", re.I)


def _names(text):
    """Only use capitalized words inside a sentence, never its first word."""
    return {s for s in re.findall(r"[^\W\d_]+", text)[1:]
            if len(s) >= 4 and s.istitle() and s not in {"Señor", "Señora", "Ahora", "Please"}}


def _premise(start, candidate, evidence):
    key, = candidate.events
    event = evidence.events[key]
    # A single compound turn can be timed from partway through its first
    # clause. The next clause needs the name in that first clause.
    lines = [(s, text) for s, _, text in evidence.turns
             if s.end_ms >= start-250 and s.start_ms <= start+1500]
    if not lines:
        return
    first, words = lines[0]
    split = _SECOND.search(words)
    if (split and 0 < start-first.start_ms <= 950 and first.end_ms >= start+1200
            and start < event.start_ms <= first.end_ms):
        prior = next((e for w in evidence.catalog for e in w["events"] if e[2] == event.start_ms), None)
        if prior and _names(words[:split.start()]).intersection(_names(prior[3] + " " + prior[4])):
            return "same_turn", first
    # A new analysis window can split a demand from the reply. Link them
    # through a shared name in both scene descriptions, never speaker IDs.
    if (event.start_ms != start or len(lines) != 2 or not _REQUEST.search(words)
            or not 1200 <= start-first.start_ms <= 3600 or abs(first.end_ms-start) > 250):
        return
    reply, question = lines[1]
    if (reply.start_ms < start or not question.rstrip().endswith(("?", "？"))
            or len(_text(question)) < 6 or _text(question) not in _text(candidate.evidence)):
        return
    if not any(w["offset_ms"] == start for w in evidence.catalog):
        return
    previous = next((e for w in evidence.catalog for e in w["events"]
                     if e[2] == start and e[1] <= first.start_ms), None)
    if previous and _names(words) & _names(previous[3]) & _names(candidate.evidence):
        return "previous_request", first


def _onset(source, track, start, line, reason, evidence):
    point = start-track.start
    runs = _voices(source, track, point-5000, point+2600)
    before = [v for v in runs if v.start_ms < point and v.end_ms > line.start_ms-track.start-250]
    if not before or before[-1].end_ms > point-100:
        return
    if not any(point+100 <= v.start_ms <= point+1500 for v in runs):
        return
    onset = before[0].start_ms
    if reason == "same_turn":
        if len(before) != 1 or not 350 <= point-onset <= 1750:
            return
        frames = _frames(source, track.origin, point, lookbehind_ms=2200)
        # Stay on the same shot and avoid abrupt camera changes.
        pictures = [p for p in frames if onset-450 <= p.ms <= point]
        if (len(pictures) < 6 or pictures[0].ms > onset-260 or pictures[-1].ms < point-100
                or any(b.ms-a.ms > 100 or _distance(a, b) >= 15 or a.dark or b.dark
                       for a, b in zip(pictures, pictures[1:]))):
            return
        target = max(p.ms for p in pictures if p.ms <= onset-180)
    else:
        target = min((s-track.start for s in evidence.shots if abs(s-line.start_ms) <= 320),
                     key=lambda t: abs(t+track.start-line.start_ms), default=None)
        if target is None:
            return
        frames = _frames(source, track.origin, target)
        target = _hard_cut(frames, target)
        if target is None or not 180 <= onset-target <= 900:
            return
    if any(v.start_ms < target+160 and v.end_ms > target-200 for v in runs):
        return
    return track.start+target


def _peak_headroom(source, origin, part):
    start = (origin + part.start_ms) / 1000
    end = (origin + part.end_ms) / 1000
    graph = (f"atrim=start={start:.3f}:end={end:.3f},aresample=48000,"
             "ebur128=peak=true:framelog=verbose")
    probe = subprocess.run([
        "ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-v", "info", "-xerror", "-copyts",
        "-ss", f"{max(0, part.start_ms/1000-1):.3f}", "-t", f"{end-start+2:.3f}",
        "-i", str(source), "-map", "0:a:0", "-af", graph, "-f", "null", "-",
    ], capture_output=True, check=True, timeout=min(media_timeout(), 30))
    value = re.search(rb"Peak:\s+([-+\d.]+|-inf) dBFS", probe.stderr)
    if not value:
        raise ValueError("Missing audio peak measurement")
    peak = float(value[1])
    return min(6, math.ceil(peak + 1)) if peak > -1 else 0


def _headroom(sources, timeline, spans):
    """A new start shifts AAC block boundaries even far beyond the opening."""
    return max((_peak_headroom(sources[track.number-1], track.origin, part)
                for span in spans for track, part in timeline.pieces(span) if track.audio), default=0)


def restore_lead(sources, timeline, edit, candidate, evidence):
    """Propose one bounded same-episode extension for subsequent screening."""
    first = edit.spans[0]
    start = first.start_ms
    if (edit.restored_ms or edit.duration < 15000 or len(candidate.events) != 1
            or candidate.pick.anchor_id in candidate.events
            or any(g.reason in LEAD_REASONS for g in edit.removals)):
        return edit
    info = _premise(start, candidate, evidence)
    if not info:
        return edit
    reason, line = info
    track, local = timeline.pieces(first)[0]
    if not track.audio or local.start_ms < 5000 or local.end_ms-local.start_ms < 2600:
        return edit
    try:
        target = _onset(sources[track.number-1], track, start, line, reason, evidence)
    except (OSError, SubprocessError, RuntimeError, ValueError) as error:
        _LOG.warning("Opening dialogue probe unavailable at %s ms: %s", start, error)
        return edit
    if (target is None or target < candidate.bounds.start_ms
            or not 400 <= start-target <= min(3800, edit.duration//6)
            or any(s != line and s.start_ms < start and s.end_ms > target for s, _, _ in evidence.turns)):
        return edit
    spans = (Span(target, first.end_ms), *edit.spans[1:])
    try:
        attenuation = _headroom(sources, timeline, spans)
    except (OSError, SubprocessError, ValueError) as error:
        _LOG.warning("Keeping previous opening after failed peak check: %s", error)
        return edit
    return Edit(spans, edit.removals, start-target, reason, attenuation)
