"""Favor a verified challenge and reply over a fragment or reported reaction."""
import re
from itertools import pairwise

from .event_similarity import _compact, _units

_QUOTE = re.compile(r'["“«「]([^"”»」\n]{3,400})["”»」]')
_REMOTE = re.compile(r"\b(?:off[- ]?screen|unseen|absent|narrator|voice[- ]?over|on the phone)\b", re.I)
_UNKNOWN = re.compile(r"(?:voice|narrator|offscreen|unknown|[nv]\d+)", re.I)


def _evidence(candidate, evidence, timeline):
    pick, span = candidate.pick, candidate.span
    if len(candidate.events) != 1 or pick.anchor_id in candidate.events:
        return None, False
    scene = evidence.events[pick.event_id]
    lines = [(s, k, t) for s, k, t in evidence.turns if span.start_ms <= s.start_ms < s.end_ms <= span.end_ms]
    anchor = next((i for i, (s, _, _) in enumerate(lines) if s == candidate.core), None)
    if anchor is None:
        return "missing_anchor", False
    speakers = {k for _, k, _ in lines if not _UNKNOWN.match(k.partition("-")[-1])}
    notes = candidate.evidence
    quotes = {_compact(q) for q in _QUOTE.findall(notes) if _units(_compact(q)) >= 10}
    heard = [_compact(t) for _, _, t in lines]
    supported = {i for i, text in enumerate(heard) if any(q in text for q in quotes)}
    # A quote outside the proposed excerpt is evidence of a lost beat only
    # when it actually occurs elsewhere in this scene.
    uncovered = {q for q in quotes if not any(q in text for text in heard)}
    if uncovered and any(scene.start_ms <= s.start_ms < s.end_ms <= scene.end_ms
                         and (s.end_ms <= span.start_ms or s.start_ms >= span.end_ms)
                         and any(q in _compact(t) for q in uncovered) for s, _, t in evidence.turns):
        return "outside_quote", False
    if (lines[anchor][1] not in speakers or (len(speakers) < 2 and _REMOTE.search(notes))):
        return "reported_anchor", False
    if len(speakers) < 2 and uncovered:
        return "unconfirmed_reply", False
    if min(scene.end_ms, span.end_ms)-max(scene.start_ms, span.start_ms) < .65*(scene.end_ms-scene.start_ms):
        return "partial_exchange", False

    # The anchor must be corroborated by source-language words and the
    # exchange must stay in one episode and one speaker namespace.
    if (anchor not in supported or len(speakers) != 2 or any(k not in speakers for _, k, _ in lines)
            or len({k.partition("-")[0] for k in speakers}) != 1
            or not 12000 <= span.end_ms-span.start_ms <= 60000
            or sum(part.end_ms-part.start_ms > 250 for _, part in timeline.pieces(span)) != 1
            or lines[-1][2].rstrip().endswith(("?", "？"))):
        return None, False
    # At least one prompt is answered promptly by a participant who spoke
    # before it. A question posed into a monologue is insufficient.
    for i, ((a, x, text), (b, y, reply)) in enumerate(pairwise(lines)):
        if (x != y and text.rstrip().endswith(("?", "？")) and not reply.rstrip().endswith(("?", "？"))
                and 0 <= b.start_ms-a.end_ms <= 2500 and _units(_compact(reply)) >= 6
                and any(k == y for _, k, _ in lines[:i])):
            return None, True
    return None, False


def _restores_question(short, full, evidence, timeline):
    """Prefer an existing two-scene cut anchored on the omitted question."""
    if (len(short.events) != 1 or full.events != [full.pick.event_id, short.pick.event_id]
            or full.pick.anchor_id in full.events or full.span.end_ms != short.span.end_ms
            or not full.span.start_ms <= full.core.start_ms < full.core.end_ms <= short.span.start_ms
            or full.span.end_ms - full.span.start_ms > 72_000
            or len(timeline.pieces(full.span)) != 1):
        return False
    for (question, x, text), (line, y, reply) in pairwise(evidence.turns):
        if question != full.core:
            continue
        return (text.rstrip().endswith(("?", "？")) and x != y
                and x.partition("-")[0] == y.partition("-")[0]
                and 0 <= line.start_ms-question.end_ms <= 3000
                and short.span.start_ms <= line.start_ms < line.end_ms <= short.span.end_ms
                and reply.strip().casefold().rstrip(".!。！") in
                {"yes", "no", "sí", "sim", "não", "是", "不是", "对", "不", "不对"})
    return False


def prioritize_grounded(ranking, evidence, timeline):
    """Make at most one swap, preserving all picks and the original model order elsewhere."""
    picks = ranking.highlights
    if len(picks) < 6 or len(timeline.ends) < 3:
        return ranking, None
    candidates = [evidence.resolve(pick) for pick in picks]
    if not all(candidates):
        return ranking, None

    def swap(index, i, why):
        reordered = list(picks)
        reordered[index], reordered[i] = reordered[i], reordered[index]
        return ranking.model_copy(update={"highlights": reordered}), dict(
            promoted=picks[i].event_id, deferred=picks[index].event_id, reason=why,
            previous_rank=i+1, rank=index+1)

    for i, candidate in enumerate(candidates):
        if candidate.pick.through_event_id:
            for j, short in enumerate(candidates[:i]):
                if _restores_question(short, candidate, evidence, timeline):
                    return swap(j, i, "reply_without_question")

    risk = None
    for i, candidate in enumerate(candidates):
        reason, complete = _evidence(candidate, evidence, timeline)
        if reason and risk is None:
            risk = i, reason
        if complete and risk is not None:
            index, why = risk
            return swap(index, i, why)
    return ranking, None
