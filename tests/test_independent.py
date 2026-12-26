"""Read-only shortlist ordering using the same source clock as selection."""
from types import SimpleNamespace

import pytest

from clipper.independent import prioritize_independent
from clipper.media import Span
from clipper.selection import Pick, Ranking
from clipper.timeline import Timeline, Track


def slate():
    tracks = [Track(number=i+1, start=i*90000, end=(i+1)*90000, audio=True, origin=0, width=64, height=64)
              for i in range(3)]
    timeline = Timeline(tracks=tracks, ends=[t.end for t in tracks], issues=[], subtitles=[])
    starts = [0, 30000, 90000, 120000, 180000, 210000]
    picks, candidates, turns = [], {}, []
    for i, start in enumerate(starts):
        key = f"S{i}"
        p = Pick(event_id=key, anchor_id=f"D{i}", start_ms=start, end_ms=start+18000)
        picks.append(p)
        first, reply = Span(start+500, start+4800), Span(start+5200, start+9300)
        turns.extend([(first, "W0-A", "Dame el contrato firmado."), (reply, "W0-B", "No voy a vender.")])
        note = "The two visitors discuss the schedule."
        if i == 1:
            note = "The visitors argue over a prior agreement."
        if i == 3:
            note = 'A buyer demands the contract. She says “Dame el contrato firmado.” and the owner refuses.'
        candidates[key] = SimpleNamespace(pick=p, events=[key], span=Span(start, start+18000),
                                          core=reply, evidence=note)
    ranking = Ranking(highlights=picks, shortage_reason="no other scenes")
    evidence = SimpleNamespace(resolve=lambda p: candidates.get(p.event_id), turns=turns)
    return ranking, evidence, timeline


def test_only_swap_confident_alternative_and_preserve_every_nomination():
    base, evidence, timeline = slate()
    copy = base.model_copy(deep=True)
    result, info = prioritize_independent(base, evidence, timeline)
    assert base == copy and result.shortage_reason == base.shortage_reason
    assert sorted(map(id, result.highlights)) == sorted(map(id, base.highlights))
    assert [p.event_id for p in result.highlights] == ["S0", "S3", "S2", "S1", "S4", "S5"]
    assert info == {"moved": 2, "promotions": [
        {"event_id": "S3", "deferred": "S1", "reason": "outside_context"}]}


def test_isolated_response_needs_context_but_silent_visual_beats_are_not_penalized():
    rank, evidence, timeline = slate()
    candidate = evidence.resolve(rank.highlights[1])
    candidate.evidence = "After the interruption, the buyer resumes her explanation."
    evidence.turns.pop(2)
    _, info = prioritize_independent(rank, evidence, timeline)
    assert info["promotions"][0]["reason"] == "isolated_reply"
    candidate.pick.anchor_id = "S1"
    assert prioritize_independent(rank, evidence, timeline) == (rank, None)


def test_adjacent_same_cast_and_window_defers_only_the_later_nomination():
    rank, evidence, timeline = slate()
    candidate = evidence.resolve(rank.highlights[1])
    candidate.evidence = "The conversation continues."
    candidate.span = Span(19500, 48000)
    _, info = prioritize_independent(rank, evidence, timeline)
    assert info["promotions"] == [{"event_id": "S3", "deferred": "S1", "reason": "adjacent_cast"}]
    turn, _, text = evidence.turns[3]
    evidence.turns[3] = (turn, "W1-B", text)
    assert prioritize_independent(rank, evidence, timeline) == (rank, None)


@pytest.mark.parametrize("reason", [
    "no_risk", "missing_candidate", "small_slate", "few_episodes", "far", "interrupted",
    "visual", "no_conflict", "no_quote", "weak_quote", "description_only", "no_anchor",
    "narration", "same_speaker", "cross_window", "question", "partial_line", "long_pause",
])
def test_preserve_original_if_evidence_is_weak_or_reordering_is_too_broad(reason):
    rank, evidence, timeline = slate()
    picks = rank.highlights
    candidate = evidence.resolve(picks[3])
    turn, actor, text = evidence.turns[7]
    if reason == "no_risk":
        evidence.resolve(picks[1]).evidence = "Two visitors discuss a contract."
    elif reason == "missing_candidate":
        picks[4].event_id = "missing"
    elif reason == "small_slate":
        picks.pop()
    elif reason == "few_episodes":
        timeline.ends.pop()
    elif reason == "far":
        picks[3], picks[5] = picks[5], picks[3]
    elif reason == "interrupted":
        candidate.events.append("next")
    elif reason == "visual":
        candidate.pick.anchor_id = candidate.events[0]
    elif reason == "no_conflict":
        candidate.evidence = "The owner speaks. Dame el contrato firmado."
    elif reason == "no_quote":
        candidate.evidence = "The owner rejects a proposal."
    elif reason == "weak_quote":
        candidate.evidence = "The owner refuses. No."
        evidence.turns[7] = turn, actor, "No."
    elif reason == "description_only":
        candidate.evidence = 'After an argument the seller refuses. "Dame el contrato firmado."'
    elif reason == "no_anchor":
        candidate.core = Span(132000, 136000)
    elif reason in {"narration", "same_speaker", "cross_window"}:
        actor = {"narration": "W0-Narrator", "same_speaker": "W0-A", "cross_window": "W1-B"}[reason]
        evidence.turns[7] = turn, actor, text
    elif reason == "question":
        evidence.turns[7] = turn, actor, "¿Y luego?"
    elif reason == "partial_line":
        candidate.span = Span(121000, 138000)
    elif reason == "long_pause":
        candidate.core = Span(129000, 134000)
        evidence.turns[7] = candidate.core, actor, text
    result, info = prioritize_independent(rank, evidence, timeline)
    assert result is rank and info is None
