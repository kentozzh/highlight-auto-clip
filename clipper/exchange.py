"""Bound a single missing-context recut to actions in the cited scene."""

from dataclasses import replace

from .media import Span
from .selection import overlaps


def recover_exchange(candidate, verdict, edit, evidence, timeline):
    """Offer a complete exchange only when a cropped nomination lost real turns."""
    pick = candidate.pick
    if (len(candidate.events) != 1 or pick.anchor_id in candidate.events
            or verdict.matches_event or not (verdict.missing_referent or verdict.misleading or verdict.missing_payoff)
            or verdict.abrupt_audio or verdict.broken_speech or edit.removals or edit.restored_ms):
        return None
    scene = evidence.events[candidate.events[0]]
    core = candidate.core
    # Only undo the long-scene cap in Evidence.plan. Never expand a deliberately
    # bounded or already complete event, or repair a missing visual anchor.
    if (scene.end_ms - scene.start_ms <= 55_000
            or pick.start_ms != max(scene.start_ms, core.start_ms - 22_000)
            or pick.end_ms != min(scene.end_ms, core.end_ms + 18_000)):
        return None
    truncated = edit.spans[0]
    pieces = timeline.pieces(scene)
    a, b = scene.start_ms, scene.end_ms
    if len(pieces) > 1:
        # A short lead-in from the preceding episode may contain a recap.
        # Never grow across that seam or drop anything already screened.
        if len(pieces) != 2 or pieces[0][0].end - a > 10_000:
            return None
        a = pieces[-1][0].start
    if a > truncated.start_ms + 300 or b < truncated.end_ms - 1500:
        return None
    if not a <= core.start_ms < core.end_ms <= b:
        return None
    omitted = [s for s, _, text in evidence.turns
               if a <= s.start_ms < s.end_ms <= b and not overlaps(s, truncated)
               and s.end_ms - s.start_ms >= 700 and len(text.strip()) >= 6]
    if len(omitted) < 2 or sum(s.end_ms - s.start_ms for s in omitted) < 4000:
        return None
    # Use the original evidence resolver so cut and anchor rules still apply.
    extended = evidence.resolve(pick.model_copy(update=dict(start_ms=a, end_ms=b)))
    if not extended or extended.core != core or extended.events != candidate.events:
        return None
    cut = extended.span
    # Shot timestamps are estimates. Resolve rounding just before a known
    # episode start without reintroducing frames from the preceding episode.
    if len(pieces) == 2 and 0 < a - cut.start_ms <= 200:
        if any(s.start_ms < a < s.end_ms for s in evidence.lines.values()):
            return None
        cut = Span(a, cut.end_ms)
        extended = replace(extended, span=cut, bounds=Span(a, extended.bounds.end_ms))
    if (cut.end_ms - cut.start_ms > 90_000 or len(timeline.pieces(cut)) != 1
            or any(s.start_ms < cut.start_ms or s.end_ms > cut.end_ms for s in omitted)):
        return None
    return extended
