"""Repeated dialogue, an adjacent reply and a new independent event are distinct."""
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from clipper.conflicts import defer_conflicts, find_conflict
from clipper.media import Span
from clipper.selection import Pick, Ranking


OFFER = "I can transfer the library account in return for exclusive access to the central archive."
ANSWER = "You want exclusive access to the central archive in return for a library account?"
FINAL = "Please bring the signed transfer documents to the central archive before midnight."
ISSUE = "管理员询问能否用图书馆账户换取中央档案室的独家使用权"
REACTION = "管理员收起签完字的正式转让合同后把文件袋交给柜台外的来访者"


def line(start, text, duration=1500):
    return Span(start, start + duration), "speaker", text


def row(key, start, end, issue=ISSUE, ending=REACTION):
    return dict(event_ids=[key], spans=[asdict(Span(start, end))],
                review={"beats": {"conflict_evidence": issue, "ending_evidence": ending}})


def paired():
    evidence = SimpleNamespace(turns=[line(500, OFFER), line(4000, FINAL),
                                      line(15000, ANSWER), line(18000, "You cannot be serious.")])
    first = row("one", 0, 7000)
    second = row("two", 14000, 22000, "访客质疑中央档案室的独家使用权能否通过图书馆账户交换", "访客摇头拒绝")
    return evidence, first, second


def test_reiterating_the_same_offer_with_a_new_reaction_is_only_a_notice():
    evidence, a, b = paired()
    for first, second in [(a, b), (b, a)]:
        match = find_conflict(evidence, second, [first])
        assert match["action"] == "compare" and match["event_ids"] == second["event_ids"]
        assert match["duplicate_of"] == first["event_ids"]
        assert 0 < match["score"] <= 1


@pytest.mark.parametrize("missing", ["review", "beats", "conflict", "ending", "source", "quoted_turn",
                                     "multi_event", "other_event", "distant", "overlapping"])
def test_never_infer_a_duplicate_from_a_title_or_incomplete_evidence(missing):
    evidence, first, second = paired()
    first["title"] = second["title"] = "访客申请档案室使用权"
    if missing == "review":
        first.pop("review")
    if missing == "beats":
        second["review"]["beats"] = None
    if missing == "conflict":
        second["review"]["beats"]["conflict_evidence"] = ""
    if missing == "ending":
        first["review"]["beats"]["ending_evidence"] = ""
    if missing == "source":
        evidence.turns.clear()
    if missing == "quoted_turn":
        second["spans"] = [asdict(Span(14000, 14900)), asdict(Span(17000, 21000))]
    if missing == "multi_event":
        first["event_ids"].append("more")
    if missing == "other_event":
        second["review"]["beats"]["conflict_evidence"] = "同一位管理员指责对方打破了玻璃门"
    if missing == "distant":
        second["spans"] = [asdict(Span(22000, 31000))]
        evidence.turns.extend([line(23000, OFFER), line(26000, FINAL)])
    if missing == "overlapping":
        first["spans"] = [asdict(Span(0, 14100))]
    assert find_conflict(evidence, second, [first]) is None
    assert find_conflict(evidence, first, [second]) is None


def test_suppress_only_confirmed_replay_including_last_action_and_full_final_turn():
    evidence, a, _ = paired()
    b = row("reprise", 14000, 22000)
    evidence.turns[2:] = [line(15000, OFFER), line(18000, FINAL)]
    assert find_conflict(evidence, b, [a])["action"] == "skip"
    b["review"]["beats"]["ending_evidence"] = "来访者撕毁合同"
    assert find_conflict(evidence, b, [a])["action"] == "compare"
    b["review"]["beats"]["ending_evidence"] = REACTION
    evidence.turns.append(line(20000, "The contract just expired."))
    assert find_conflict(evidence, b, [a])["action"] == "compare"
    evidence.turns.pop()
    evidence.turns.insert(2, line(14000, "A different visitor reports the missing files and requests a formal investigation.", 800))
    assert find_conflict(evidence, b, [a])["action"] == "compare"


def ranking_and_evidence(gap):
    def pick(key, start, end):
        return Pick(event_id=key, anchor_id=key, start_ms=start, end_ms=end)
    picks = [pick("one", 0, 7000), pick("two", 7000+gap, 16000+gap), pick("three", 45000, 55000)]
    evidence = SimpleNamespace(resolve=lambda p: SimpleNamespace(
        events=[p.event_id], span=Span(p.start_ms, p.end_ms)), turns=[])
    return Ranking(highlights=picks), evidence


def test_prescreen_defers_echo_without_deleting_or_confusing_it_with_a_review():
    ranking, ev = ranking_and_evidence(7000)
    ev.turns = [line(500, OFFER), line(15000, "This is not a serious discussion."), line(23000, ANSWER)]
    first, second, third = ranking.highlights
    ordered, info = defer_conflicts(ranking, ev)
    assert info == {"deferred": ["two"]}
    assert ordered.highlights == [first, third, second]
    assert ranking.highlights == [first, second, third]
    # The projection used the possible alignment handle, but the actual edit
    # did not contain the reply.
    assert find_conflict(ev, row("two", 14000, 23000), [row("one", 0, 7000)]) is None


def test_adjacent_handles_cannot_count_one_source_utterance_twice():
    ranking, ev = ranking_and_evidence(1000)
    ev.turns = [line(2000, "An entirely different request."), line(8000, OFFER)]
    assert defer_conflicts(ranking, ev) == (ranking, None)
    ev.turns[0] = line(2000, ANSWER)
    assert defer_conflicts(ranking, ev)[1] == {"deferred": ["two"]}


def test_chinese_repeated_phrase_and_independent_dispute_remain_eligible():
    ranking, ev = ranking_and_evidence(3000)
    ev.turns = [line(1000, "我愿意拿全部藏书换取中央档案室的独家使用权。"),
                line(11000, "你想用藏书换取中央档案室的独家使用权吗？")]
    assert defer_conflicts(ranking, ev)[1] == {"deferred": ["two"]}
    ev.turns[-1] = line(11000, "档案室的藏书已经全部交还给中央图书馆。")
    assert defer_conflicts(ranking, ev) == (ranking, None)
