"""Bound the extra work needed to replace weak, already deliverable highlights."""
import os

from .event_similarity import overlap_notice
from .media import Span
from .selection import order_highlights, overlaps


def extra_reviews():
    try:
        return max(0, min(3, int(os.getenv("CLIPPER_EXTRA_REVIEWS", "2"))))
    except ValueError:
        return 0


def _weak(row):
    review = row["review"]
    grades = row.get("ranking_detail") or review
    return row["quality_score"] < 70 and (
        grades["conflict"] <= 3 or grades["ending"] <= 3 or review["opening"] <= 2)


def _priority(evidence, timeline, candidate):
    # Cheap signals only decide which previews to inspect. They never count as
    # proof of a conflict, or add points to the eventual screening verdict.
    span = candidate.span
    lines = [(speaker, text) for line, speaker, text in evidence.turns
             if span.start_ms <= line.start_ms < line.end_ms <= span.end_ms and text.strip()]
    switches = sum(a[0] != b[0] for a, b in zip(lines, lines[1:]))
    if switches < 2:
        return None
    questions = sum(any(mark in text for mark in "?？¿") for _, text in lines)
    return (min(4, switches), min(3, questions), len(timeline.pieces(span)) == 1,
            span.end_ms - span.start_ms <= 45_000)


def shortlist(evidence, timeline, pending, winners):
    used = {event for h in winners for event in h["event_ids"]}
    cuts = [Span(h["start_ms"], h["end_ms"]) for h in winners]
    eligible = []
    for pick in pending:
        c = evidence.resolve(pick)
        if not c or used.intersection(c.events) or any(overlaps(c.span, cut) for cut in cuts):
            continue
        priority = _priority(evidence, timeline, c)
        if priority:
            eligible.append((priority, c))
    return [c for _, c in sorted(eligible, key=lambda pair: pair[0], reverse=True)]


def _reason(row, weakest):
    review = row["review"]
    beats = review.get("beats") or {}
    if not all(str(beats.get(k) or "").strip() for k in ("conflict_evidence", "ending_evidence")):
        return "missing_evidence"
    grades = row["ranking_detail"]
    if (review["requires_backstory"] or review["opening"] < 3 or grades["conflict"] < 4
            or grades["ending"] < 4 or row.get("overlap_notice")
            or (row.get("title_check") or {}).get("needs_review")
            or (row.get("opening_check") or {}).get("risks")):
        return "quality_risk"
    if row["quality_score"] < max(72, weakest["quality_score"] + 8):
        return "insufficient_gain"
    return None


def _refresh_notices(evidence, winners):
    # A retained clip may refer to a removed title. Keep only real matches.
    kept = {tuple(h["event_ids"]) for h in winners}
    for row in winners:
        previous = row.get("overlap_notice")
        if not previous or tuple(previous["duplicate_of"]) in kept:
            continue
        spans = [Span(**s) for s in row["spans"]]
        other = [h for h in winners if h is not row]
        match = overlap_notice(evidence, row["event_ids"], spans, other)
        if match:
            row["overlap_notice"] = match
        else:
            row.pop("overlap_notice")
            row["labels"] = [x for x in row["labels"] if x != "部分对白重复，建议对照"]


def improve(evidence, timeline, pending, winners, budget, inspect_one, *, stop_reason=None,
            same_episode_only=False):
    """Update a full ranked list in place. Never discard a winner before approval."""
    log = dict(budget=budget, attempts=0, replacements=[], warnings=[], outcomes=[])
    if not budget or not pending or not any(map(_weak, winners)):
        return log
    try:
        candidates = shortlist(evidence, timeline, pending, winners)
    except Exception as exc:
        log["warnings"].append(type(exc).__name__)
        return log
    tried = set()
    for c in candidates:
        weakest = next((h for h in reversed(winners) if _weak(h)), None)
        if not weakest or log["attempts"] >= budget:
            break
        if tried.intersection(c.events):
            continue
        # Only discretionary upgrades are constrained. The primary queue
        # and shortage recovery can still select a cross-episode exchange.
        if same_episode_only and sum(part.end_ms - part.start_ms > 250
                                     for _, part in timeline.pieces(c.span)) > 1:
            log.setdefault("skipped_joins", []).append(c.events)
            continue
        if stop_reason and (reason := stop_reason()):
            log["stop_reason"] = reason
            break
        tried.update(c.events)
        log["attempts"] += 1
        entry = dict(event_ids=c.events)
        log["outcomes"].append(entry)
        try:
            item = inspect_one(c, winners)
            if not item:
                entry["result"] = "not_accepted"
                continue
            # Preserve each original bonus, never rescale the shortlist on a swap.
            row, = order_highlights([item], initial_bonus=False)
            reason = _reason(row, weakest)
            entry.update(result=reason or "selected", score=row["quality_score"])
            if reason:
                continue
            # Reconcile notices on copies so failure cannot discard the approved list.
            updated = [dict(h) for h in winners if h is not weakest] + [row]
            updated.sort(key=lambda h: h["quality_score"], reverse=True)
            _refresh_notices(evidence, updated)
            log["replacements"].append(dict(
                removed_title=weakest["title"], removed_event_ids=weakest["event_ids"],
                title=row["title"], previous_score=weakest["quality_score"],
                score=row["quality_score"], event_ids=row["event_ids"]))
            winners[:] = updated
        except Exception as exc:
            entry["result"] = "unavailable"
            log["warnings"].append(type(exc).__name__)
    return log
