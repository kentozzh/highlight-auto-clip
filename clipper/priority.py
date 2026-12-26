"""Recover a first-pass ordering when the shortlist copies catalog order."""
from .event_similarity import _compact, _units


def prioritize(ranking, evidence, timeline):
    """Reorder only a long chronological prefix across multiple episodes.

    No verdicts are read here. Keep the original order within each group and
    never discard an event or spend an extra request on a replacement list.
    """
    picks = ranking.highlights
    prefix = []
    for pick in picks:
        if prefix and pick.start_ms <= prefix[-1].start_ms:
            break
        prefix.append(pick)
    if len(prefix) < 8 or len(prefix) * 3 < len(picks) * 2:
        return ranking, None
    starts = set()
    groups = [[], [], []]
    lines = {line[0]: _compact(line[-1]) for window in evidence.catalog for line in window["dialogue"]}
    for pick in prefix:
        c = evidence.resolve(pick)
        if c is None:
            return ranking, None
        parts = timeline.pieces(c.span)
        starts.add(parts[0][0].number)
        # Match the boundary tolerance used when snapping estimations to
        # episodes. A few frames of clock skew don't constitute a second scene.
        substantial = sum(z.end_ms-z.start_ms > 200 for _, z in parts)
        anchor = lines.get(pick.anchor_id, "")
        quoted = _units(anchor) >= 12 and anchor in _compact(c.evidence)
        long = c.span.end_ms-c.span.start_ms > 45_000
        if long or (substantial > 1 and not (quoted or pick.through_event_id)):
            group = 2
        elif substantial == 1 and (quoted or pick.anchor_id in c.events):
            group = 0
        else:
            group = 1
        groups[group].append(pick)
    if len(starts) < 3:
        return ranking, None
    reordered = [p for group in groups for p in group] + picks[len(prefix):]
    return ranking.model_copy(update={"highlights": reordered}), dict(
        chronological=len(prefix), corroborated=len(groups[0]), deferred=len(groups[2]),
        moved=sum(a != b for a, b in zip(picks, reordered, strict=True)))
