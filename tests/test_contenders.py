import hashlib
from types import SimpleNamespace

import pytest

from clipper import contenders
from clipper.media import Span
from clipper.pacing import Edit
from clipper.selection import order_highlights
from scripts.replay_contenders import _Offline, _remaining


@pytest.mark.parametrize(("setting", "budget"), [("-1", 0), ("0", 0), ("bad", 0), ("1", 1), ("99", 3)])
def test_budget_is_bounded(monkeypatch, setting, budget):
    monkeypatch.setenv("CLIPPER_EXTRA_REVIEWS", setting)
    assert contenders.extra_reviews() == budget


def candidate(key, a=10000):
    return SimpleNamespace(events=[key], span=Span(a, a+10000), pick=SimpleNamespace(anchor_id=key))


def row(key, **changes):
    beats = dict(conflict="escalation", conflict_evidence="争执升级", ending="payoff", ending_evidence="交出文件")
    review = dict(title=key, opening=4, conflict=4, ending=4, requires_backstory=False, beats=beats)
    review.update(changes)
    return dict(event_ids=[key], title=key, start_ms=0, end_ms=10000, spans=[dict(start_ms=0, end_ms=10000)],
                labels=[], review=review, anchor_id=key)


def test_priority_uses_returning_speakers_and_preserves_ties():
    a, b, c = candidate("a"), candidate("b", 20000), candidate("c", 30000)
    options = [candidate("overlap", 9000), a, b, c, candidate("old", 40000)]
    picks = [c.pick for c in options]
    turns = [(Span(x+i*2000, x+i*2000+1800), speaker, "line" + ("?" if x > 10000 else ""))
             for x in (10000, 20000, 30000, 40000) for i, speaker in enumerate("ABA")]
    evidence = SimpleNamespace(resolve=lambda p: options[picks.index(p)], turns=turns)
    clock = SimpleNamespace(pieces=lambda span: [span])
    assert contenders.shortlist(evidence, clock, picks, [row("old")]) == [b, c, a]
    assert _remaining(evidence, picks, [row("a"), row("overlap")]) == picks[2:]
    with pytest.raises(ValueError):
        _remaining(evidence, picks, [row("missing")])


@pytest.mark.parametrize("enabled,expected", [(True, "same"), (False, "joined")])
def test_only_optional_replacements_skip_meaningful_episode_joins(monkeypatch, enabled, expected):
    winners = order_highlights([row("weak", opening=2, conflict=2)])
    joined, same = candidate("joined"), candidate("same", 20000)
    monkeypatch.setattr(contenders, "shortlist", lambda *a: [joined, same])

    def pieces(span):
        first = 1000 if span == joined.span else 100
        return [(None, Span(0, first)), (None, Span(0, 10000-first))]

    seen = []
    log = contenders.improve(None, SimpleNamespace(pieces=pieces), [1], winners, 1,
                             lambda c, _: seen.append(c.events), same_episode_only=enabled)
    assert seen == [[expected]] and log["attempts"] == 1
    assert log.get("skipped_joins", []) == ([["joined"]] if enabled else [])
    assert winners[0]["title"] == "weak"


@pytest.mark.parametrize(("changes", "fields", "outcome"), [
    (dict(beats=None), {}, "missing_evidence"),
    (dict(requires_backstory=True), {}, "quality_risk"),
    (dict(ending=3), {}, "quality_risk"),
    ({}, dict(title_check=dict(needs_review=True)), "quality_risk"),
    ({}, dict(opening_check=dict(risks=["黑场"])), "quality_risk"),
    ({}, dict(overlap_notice=dict(reason="shared")), "quality_risk"),
    (dict(opening=3), {}, "insufficient_gain"),
    ({}, {}, "selected"),
])
def test_optional_quality_gate_and_gain(monkeypatch, changes, fields, outcome):
    # 4*8 + 3*6 + 4*5 = 70. The 2.5 s overtime penalty yields 69.
    weak = row("weak", conflict=3)
    weak.update(duration_ms=47500)
    winners = order_highlights([weak], initial_bonus=False)
    assert winners[0]["quality_score"] == 69
    incoming = dict(row("new", **changes), **fields)
    monkeypatch.setattr(contenders, "shortlist", lambda *args: [candidate("new")])
    if outcome == "selected":
        incoming["review"]["ending"] = 5
    log = contenders.improve(None, None, [1], winners, 1, lambda *_: incoming)
    assert log["outcomes"][0]["result"] == outcome
    assert winners[0]["title"] == ("new" if outcome == "selected" else "weak")


def test_small_improvement_and_stale_reference(monkeypatch):
    weak = row("weak", conflict=3)
    weak.update(duration_ms=47500)
    keep = row("keep", opening=5)
    keep.update(overlap_notice=dict(duplicate_of=["weak"]), labels=["部分对白重复，建议对照", "保留"])
    winners = order_highlights([keep, weak])
    monkeypatch.setattr(contenders, "shortlist", lambda *a: [candidate("near"), candidate("great")])
    monkeypatch.setattr(contenders, "overlap_notice", lambda *a: None)
    results = iter([row("near"), row("great", opening=5)])
    log = contenders.improve(None, None, [1], winners, 2, lambda *_: next(results))
    assert [a["result"] for a in log["outcomes"]] == ["insufficient_gain", "selected"]
    assert winners[0]["title"] == "keep" and winners[0]["labels"] == ["保留"]
    assert "overlap_notice" not in winners[0]
    assert winners[1]["quality_score"] == 84


def test_pressure_during_one_optional_trial_skips_the_following_trial(monkeypatch):
    winners = order_highlights([row("weak", opening=2, conflict=2)])
    assert winners[0]["quality_score"] < 70
    monkeypatch.setattr(contenders, "shortlist", lambda *a: [candidate("first"), candidate("next")])
    calls = []

    def check(item, _winners):
        calls.append(item.events[0])
        raise TimeoutError()

    log = contenders.improve(None, None, [1], winners, 2, check,
                             stop_reason=lambda: "timeout" if calls else None)
    assert calls == ["first"] and log["attempts"] == 1 and log["stop_reason"] == "timeout"
    assert log["warnings"] == ["TimeoutError"] and winners[0]["title"] == "weak"


@pytest.mark.parametrize("bad_id", [True, False])
def test_offline_extra_review_must_match_both_event_and_bytes(tmp_path, monkeypatch, bad_id):
    note = dict(event_ids=["wrong" if bad_id else "new"],
                sha256=hashlib.sha256(b"data" if bad_id else b"wrong").hexdigest())
    replay = _Offline([], None, {"new": note})
    monkeypatch.setattr(replay, "render_spans", lambda spans, p: p.write_bytes(b"data"))
    with pytest.raises(ValueError, match="Preview differs"):
        replay.inspect(candidate("new"), Edit((Span(0, 3000),)), tmp_path, None)
