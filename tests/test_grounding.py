"""The queue may change, never the nominations, edit ranges or their anchors."""
from types import SimpleNamespace

import pytest

from clipper.grounding import prioritize_grounded
from clipper.media import Span
from clipper.selection import Pick, Ranking
from clipper.timeline import Timeline, Track


@pytest.fixture
def slate():
    tracks = [Track(number=i+1, start=i*60000, end=(i+1)*60000, audio=True, origin=40, width=80, height=80)
              for i in range(3)]
    timeline = Timeline(tracks=tracks, ends=[t.end for t in tracks], issues=[], subtitles=[])
    picks, candidates, events = [], {}, {}
    for i in range(6):
        key = f"scene{i}"
        start = 30000*i
        span = Span(start, start+22000)
        pick = Pick(event_id=key, anchor_id=key, start_ms=start, end_ms=span.end_ms)
        picks.append(pick)
        events[key] = span
        candidates[key] = SimpleNamespace(pick=pick, events=[key], evidence="", span=span, core=span)
    turns = [
        (Span(32000, 36000), "W0-C1", "The buyer is waiting."),
        (Span(151000, 154000), "W1-C1", "El precio ha cambiado."),
        (Span(154500, 157000), "W1-C2", "¿Quién autorizó el cambio?"),
        (Span(157500, 162000), "W1-C1", "Lo autorizó el dueño del local."),
    ]
    risk, strong = candidates["scene1"], candidates["scene5"]
    risk.pick.anchor_id, risk.core = "line1", turns[0][0]
    risk.evidence = 'The buyer replies "The deal is cancelled."'
    strong.pick.anchor_id, strong.core = "line4", turns[3][0]
    strong.evidence = "A seller answers «Lo autorizó el dueño»."
    evidence = SimpleNamespace(resolve=lambda p: candidates.get(p.event_id), turns=turns, events=events)
    return Ranking(highlights=picks, shortage_reason="finite"), evidence, timeline


@pytest.mark.parametrize("cause", ["outside_quote", "unconfirmed_reply", "reported_anchor", "missing_anchor",
                                    "partial_exchange"])
def test_one_swap_preserves_model_output_and_all_picks(slate, cause):
    ranking, evidence, _ = slate
    risk = evidence.resolve(ranking.highlights[1])
    if cause == "outside_quote":
        evidence.events["scene1"] = Span(24000, 52000)
        evidence.turns.insert(0, (Span(25000, 28000), "W0-C2", "The deal is cancelled."))
    elif cause == "reported_anchor":
        evidence.turns[0] = risk.core, "W0-Voice4", "The buyer is waiting."
    elif cause == "missing_anchor":
        risk.core = Span(31000, 36000)
    elif cause == "partial_exchange":
        risk.evidence = "The buyer gives a warning."
        evidence.events["scene1"] = Span(18000, 56000)
    original = ranking.model_copy(deep=True)
    result, info = prioritize_grounded(*slate)
    assert info == dict(promoted="scene5", deferred="scene1", reason=cause, previous_rank=6, rank=2)
    assert ranking == original and result.shortage_reason == ranking.shortage_reason
    assert [id(p) for p in result.highlights] == [id(ranking.highlights[i]) for i in (0, 5, 2, 3, 4, 1)]


@pytest.mark.parametrize("why", [
    "shortlist", "few_tracks", "invalid", "visual", "no_risk", "other_scene", "unrelated",
    "offscreen", "extra_party", "same_speaker", "window", "statement", "question", "late",
    "partial_reply", "episode_join", "multi_event", "unsupported_anchor",
])
def test_no_swap_on_insufficient_or_ambiguous_evidence(slate, why):
    ranking, evidence, timeline = slate
    picks = ranking.highlights
    risk, strong = evidence.resolve(picks[1]), evidence.resolve(picks[-1])
    first, question, reply = evidence.turns[1:]
    if why == "shortlist":
        picks.pop(3)
    elif why == "few_tracks":
        timeline.ends.pop()
    elif why == "invalid":
        picks[2].event_id = "missing"
    elif why == "visual":
        risk.pick.anchor_id = risk.events[0]
    elif why == "no_risk":
        risk.evidence = "A buyer waits."
    elif why == "other_scene":
        evidence.turns.insert(0, (Span(25000, 28000), "W0-C2", "The deal is cancelled."))
        evidence.turns.insert(2, (Span(38000, 41000), "W0-C2", "A different answer."))
    elif why == "unrelated":
        strong.evidence = 'She says "A wholly different quotation."'
    elif why in {"offscreen", "extra_party", "same_speaker", "window"}:
        actor = {"offscreen": "W1-Narrator", "extra_party": "W1-C3",
                 "same_speaker": "W1-C1", "window": "W2-C2"}[why]
        evidence.turns[2] = (question[0], actor, question[2])
        if why == "extra_party":
            evidence.turns.insert(1, (Span(150100, 150800), "W1-C2", "Hold on."))
    elif why == "statement":
        evidence.turns[2] = (question[0], question[1], "No lo creo.")
    elif why == "question":
        evidence.turns[3] = (reply[0], reply[1], reply[2] + "?")
    elif why == "late":
        strong.core = Span(161000, 166000)
        evidence.turns[3] = (strong.core, reply[1], reply[2])
    elif why == "partial_reply":
        strong.span = Span(150000, 160000)
    elif why == "episode_join":
        timeline.tracks[2].end = 160000
        timeline.tracks.append(Track(number=4, start=160000, end=180000, origin=0,
                                     audio=True, width=80, height=80))
    elif why == "multi_event":
        strong.events.append("next")
    elif why == "unsupported_anchor":
        strong.core = first[0]
    result, info = prioritize_grounded(*slate)
    assert result is ranking and info is None


@pytest.mark.parametrize("case", [
    "complete", "portuguese", "statement", "same_speaker", "different_window", "other_line",
    "late", "substantive", "not_anchor", "already_included", "different_payoff", "cross_episode",
])
def test_question_anchor_precedes_a_bare_reply_only_for_the_same_payoff(slate, case):
    ranking, evidence, timeline = slate
    reply, full = (evidence.resolve(ranking.highlights[i]) for i in (1, 5))
    full.events = [full.pick.event_id, reply.pick.event_id]
    full.pick.through_event_id = reply.pick.event_id
    full.span = Span(5000, 52000)
    full.core = Span(24000, 29000)
    evidence.turns = [
        (full.core, "W0-V1", "Are you ending the contract?"),
        (Span(31500, 31700), "W0-C2", "Yes."),
        (Span(32000, 36000), "W0-C2", "We have already done it."),
    ]
    if case == "portuguese":
        evidence.turns[1] = (evidence.turns[1][0], "W0-C2", "Não!")
    elif case == "statement":
        evidence.turns[0] = full.core, "W0-V1", "That is the contract."
    elif case in ("same_speaker", "different_window"):
        actor = "W0-C2" if case == "same_speaker" else "W1-C1"
        evidence.turns[0] = full.core, actor, "Did you sign?"
    elif case == "other_line":
        evidence.turns.insert(1, (Span(29200, 29800), "W0-C3", "What?"))
    elif case == "late":
        full.core = Span(22000, 27000)
        evidence.turns[0] = full.core, "W0-V1", "Did you sign?"
    elif case == "substantive":
        evidence.turns[1] = (evidence.turns[1][0], "W0-C2", "Yes, I signed it.")
    elif case == "not_anchor":
        full.core = Span(6000, 8000)
    elif case == "already_included":
        reply.span = Span(23500, 52000)
    elif case == "different_payoff":
        full.span = Span(5000, 50000)
    elif case == "cross_episode":
        timeline.tracks[0].end = timeline.tracks[1].start = 30000
        timeline.ends[0] = 30000
    result, info = prioritize_grounded(*slate)
    if case in ("complete", "portuguese"):
        assert info["reason"] == "reply_without_question"
        assert result.highlights[1] is full.pick
        assert result.highlights[5] is reply.pick
    else:
        assert result is ranking and info is None
