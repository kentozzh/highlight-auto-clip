"""Prefer a witnessed exchange to a nearby continuation in the screening queue."""
from itertools import pairwise
import re

from .event_similarity import _compact, _units


# Scene descriptions are in English. Check quotations in the source language.
_ABSENT = re.compile(
    r"\b(?:off[- ]?screen|absent|unseen|out of earshot|no longer present|"
    r"(?:has|have|had) (?:already )?(?:left|departed)|earlier (?:deal|decision|promise|argument)|"
    r"previous (?:deal|promise|argument)|prior (?:deal|agreement))\b", re.I)
_CONFLICT = re.compile(
    r"\b(?:accus|confront|challeng|deni|deny|demand|refus|reject|dismiss|argu|"
    r"oppos|object|insist|threaten|protest|rebut|belittl|defend|mock|taunt|blam)\w*\b", re.I)
_REPLY = re.compile(r"^(?:after |in response to |still |continuing |following |having just )", re.I)


def _profile(candidate, evidence, timeline):
    span = candidate.span
    parts = [(tr.number, part) for tr, part in timeline.pieces(span) if part.end_ms-part.start_ms > 250]
    if not parts:
        return None
    episode = max(parts, key=lambda pair: pair[1].end_ms-pair[1].start_ms)[0]
    lines = [(s, actor, text) for s, actor, text in evidence.turns
             if span.start_ms <= s.start_ms < s.end_ms <= span.end_ms]
    actors = {actor for _, actor, _ in lines
              if not re.search(r"(?:^|-)(?:voice|narrator|unknown|offscreen)", actor, re.I)}
    scene = candidate.evidence.split(". ", 1)[0]
    reason = None
    direct = False
    if candidate.pick.anchor_id not in candidate.events and lines:
        if _ABSENT.search(scene):
            reason = "outside_context"
        elif len(actors) < 2 and _REPLY.match(scene):
            reason = "isolated_reply"
        elif (len(parts) == len(candidate.events) == 1 and 12000 <= span.end_ms-span.start_ms <= 50000
              and _CONFLICT.search(scene) and not _REPLY.match(scene)):
            notes = _compact(candidate.evidence)
            # Demand a complete anchor, an adjacent turn by a different
            # participant and a corroborated quote from this same pair.
            for (a, x, left), (b, y, right) in pairwise(lines):
                if (candidate.core not in (a, b) or x == y or not {x, y} <= actors
                        or x.partition("-")[0] != y.partition("-")[0]
                        or not 0 <= b.start_ms-a.end_ms <= 2500
                        or (candidate.core == b and right.rstrip().endswith(("?", "？")))):
                    continue
                if any(_units(q) >= 10 and q in notes for q in map(_compact, (left, right))):
                    direct = True
                    break
    return episode, span, actors, reason, direct


def prioritize_independent(ranking, evidence, timeline):
    """Promote only an evidenced alternative within three places of a risk.

    Leave all nominations available, including visual beats and multi-scene
    replies. Exact repetitions are handled separately by defer_conflicts.
    """
    picks = ranking.highlights
    if len(picks) < 6 or len(timeline.ends) < 3:
        return ranking, None
    rows = []
    risks = {}
    for i, pick in enumerate(picks):
        candidate = evidence.resolve(pick)
        profile = candidate and _profile(candidate, evidence, timeline)
        if not profile:
            return ranking, None
        episode, span, actors, reason, direct = profile
        if any(episode == ep and len(actors & other) >= 2
               and 0 <= max(span.start_ms, old.start_ms)-min(span.end_ms, old.end_ms) <= 2000
               for ep, old, other, _, _ in rows):
            reason = "adjacent_cast"
        if reason:
            risks[i] = reason
        rows.append(profile)
    if not risks or len({row[0] for row in rows}) < 3:
        return ranking, None
    order = list(range(len(picks)))
    promotions = []
    for i in risks:
        replacement = next((j for j in range(i+1, min(len(picks), i+4))
                            if j not in risks and rows[j][-1] and rows[j][0] != rows[i][0]
                            and order[j] == j), None)
        if replacement is None:
            continue
        # A swap never shuffles unrelated choices or creates a new nomination.
        order[i], order[replacement] = order[replacement], i
        promotions.append(dict(event_id=picks[replacement].event_id,
                               deferred=picks[i].event_id, reason=risks[i]))
    if not promotions:
        return ranking, None
    result = ranking.model_copy(update={"highlights": [picks[i] for i in order]})
    return result, dict(moved=2*len(promotions), promotions=promotions)
