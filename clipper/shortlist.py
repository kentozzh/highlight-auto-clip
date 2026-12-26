"""Prioritize coherent, verifiable excerpts before spending screening requests."""


def _risk(candidate, evidence, timeline, quotes):
    span = candidate.span
    reasons = []
    duration = span.end_ms - span.start_ms
    significant = [part for _, part in timeline.pieces(span) if part.end_ms - part.start_ms > 250]
    # Never discard: a real two-part confrontation can beat a single shot.
    if len(significant) > 1:
        reasons.append("episode_join")
    if duration > 55_000 or duration < 10_000:
        reasons.append("length")
    if len(candidate.events) == 1:
        scene = evidence.events[candidate.events[0]]
        if duration * 4 < 3 * (scene.end_ms - scene.start_ms):
            reasons.append("partial_scene")
    # Single-syllable rounding and small edge corrections are normal.
    if any(s.start_ms + 450 < p < s.end_ms - 450
           for s in evidence.lines.values() for p in (span.start_ms, span.end_ms)):
        reasons.append("split_turn")
    anchor = quotes.get(candidate.pick.anchor_id, "")
    # A question without a reply is a weak first bet. Silence following an
    # action may itself be the payoff, so this is deliberately a soft signal.
    if (anchor.rstrip().endswith(("?", "？"))
            and span.end_ms - candidate.core.end_ms < 800):
        reasons.append("unanswered")
    return reasons


def rank_for_screening(ranking, evidence, timeline):
    """Stable risk bands for substantial multi-episode shortlists only."""
    picks = ranking.highlights
    if len(picks) < 6 or len(timeline.ends) < 3:
        return ranking, None
    quotes = {d[0]: d[-1] for w in evidence.catalog for d in w["dialogue"]}
    rows, starts = [], set()
    for p in picks:
        c = evidence.resolve(p)
        if not c:
            return ranking, None
        starts.add(timeline.pieces(c.span)[0][0].number)
        risks = _risk(c, evidence, timeline, quotes)
        rows.append((min(len(risks), 2), p, risks))
    if len(starts) < 3:
        return ranking, None
    # Preserve the editor's first two choices, including strong multi-shot
    # exchanges. Only screen cheaper, coherent alternatives ahead of risky ones.
    rows[2:] = sorted(rows[2:], key=lambda row: row[0])
    reordered = [p for _, p, _ in rows]
    return ranking.model_copy(update={"highlights": reordered}), dict(
        moved=sum(x != y for x, y in zip(picks, reordered, strict=True)),
        order=[dict(event_id=p.event_id, anchor_id=p.anchor_id, risks=risks) for _, p, risks in rows])
