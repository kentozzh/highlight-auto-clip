import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from clipper.selection import Beats, Screening, order_highlights
from scripts import replay_batch


def graded(**changes):
    raw = dict(title="登记", matches_event=True, missing_payoff=False, broken_speech=False,
               misleading=False, missing_referent=False, abrupt_audio=False, requires_backstory=False,
               opening=4, conflict=5, ending=3, comment="ok")
    raw.update(changes)
    return Screening(**raw)


def beat(**changes):
    record = dict(conflict="escalation", conflict_evidence="女子亮出邀请函，仍被拦下。",
                  ending="cliffhanger", ending_evidence="她叫住刚才获准入场的男子。",
                  open_question="为什么他能进场？")
    record.update(changes)
    return Beats(**record)


def rank(review, **extra):
    return order_highlights([dict(review=review.model_dump(), start_ms=0, end_ms=12000, **extra)])[0]


@pytest.mark.parametrize(("changes", "expected"), [
    ({}, (5, 4)), ({"open_question": ""}, (5, 3)), ({"ending": "reversal"}, (5, 4)),
    ({"ending": "payoff"}, (5, 3)), ({"conflict": "announcement"}, (3, 3)),
    ({"conflict": "opposition"}, (4, 4)), ({"conflict_evidence": "  "}, (5, 3)),
])
def test_only_completed_conflict_and_grounded_ending_affect_scores(changes, expected):
    item = rank(graded(beats=beat(**changes)))
    assert (item["ranking_detail"]["conflict"], item["ranking_detail"]["ending"]) == expected
    assert item["review"]["ending"] == 3


@pytest.mark.parametrize("reason", ["broken_speech", "misleading", "missing_referent",
                                    "missing_payoff", "abrupt_audio", "matches_event"])
def test_cliffhanger_cannot_rescue_a_failed_review(reason):
    review = graded(beats=beat(), **{reason: reason != "matches_event"})
    assert not review.accepted and rank(review)["ranking_detail"]["ending"] == 3


def test_historical_grades_require_separate_observations():
    raw = graded(ending=5)
    plain = rank(raw)
    assert "ranking_detail" not in plain
    observed = rank(raw, observations=beat(conflict="announcement", ending="reaction").model_dump())
    assert observed["ranking_detail"] == dict(conflict=3, ending=4, source="observations")
    assert observed["quality_score"] == plain["quality_score"] - 17
    assert observed["review"] == plain["review"]
    assert rank(graded(ending=5, beats=beat(ending="flat")))["ranking_detail"]["ending"] == 3
    assert rank(graded(ending=5, beats=beat(open_question=" ")))["ranking_detail"]["ending"] == 3


def test_offline_observations_are_bound_to_rendered_bytes(tmp_path, monkeypatch):
    row = dict(original_rank=1, spans=[dict(start_ms=0, end_ms=5000)], tail_trim_ms=0, pacing_removed_ms=0)
    monkeypatch.setattr(replay_batch, "_plan", lambda *a, **kw: ([row], None, [], []))
    monkeypatch.setattr(replay_batch, "render_edit", lambda a, b, c, p, **kw: p.write_bytes(b"actual"))
    monkeypatch.setattr(replay_batch, "assess_opening", lambda *args, **kw: {})
    report = dict(batch="sample", names=["demo"], count=1, sha256=["source"])
    args = (report, [Path("source")], SimpleNamespace(model_dump=lambda: {}), tmp_path)
    notes = {"1": {"sha256": hashlib.sha256(b"different clip").hexdigest()}}
    with pytest.raises(ValueError, match="differs"):
        replay_batch.replay(*args, observations=notes)
    with pytest.raises(ValueError, match="baseline"):
        replay_batch.replay(*args, round4=True, observations=notes)
    notes["1"]["sha256"] = hashlib.sha256(b"actual").hexdigest()
    assert replay_batch.replay(*args, observations=notes)["local_observations"]
