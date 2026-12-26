from copy import deepcopy

import pytest

from clipper.selection import order_highlights


def clip(title, *, opening=5, conflict=5, ending=5, duration=30000, backstory=False):
    return {
        "title": title, "start_ms": 10000, "end_ms": 10000 + duration,
        "review": dict(opening=opening, conflict=conflict, ending=ending,
                       requires_backstory=backstory),
        "event_ids": ["W0-S2"], "anchor_id": "W0-D1", "labels": [],
    }


def test_empty_and_single_highlight_keep_all_evidence():
    assert order_highlights([]) == []
    item = clip("质问")
    assert order_highlights([item]) == [{**item, "quality_score": 100}]


@pytest.mark.parametrize(("changes", "score"), [
    ({"opening": 4}, 92),
    ({"conflict": 4}, 94),
    ({"ending": 4}, 95),
    ({"backstory": True}, 90),
    ({"duration": 45000}, 100),
    ({"duration": 50000}, 98),
    ({"duration": 150000}, 85),
    ({"duration": 150000, "opening": 0, "conflict": 0, "ending": 0, "backstory": True}, 0),
])
def test_review_weights_and_bounded_pacing_penalty(changes, score):
    result, = order_highlights([clip("质问", **changes)])
    assert result["quality_score"] == score
    assert type(result["quality_score"]) is int


def test_opening_and_independent_context_can_outweigh_first_nomination():
    items = [clip("进门铺垫", opening=3), clip("身份揭晓", backstory=True),
             clip("当场质问"), clip("完整对峙", duration=65000)]
    original = deepcopy(items)
    ranked = order_highlights(items)
    assert items == original
    assert [row["title"] for row in ranked] == ["当场质问", "身份揭晓", "完整对峙", "进门铺垫"]
    for row in ranked:
        untouched = next(i for i in original if i["title"] == row["title"])
        assert {k: v for k, v in row.items() if k != "quality_score"} == untouched


def test_first_nomination_breaks_review_ties_and_equal_scores_are_stable():
    same_review = order_highlights([clip("甲"), clip("乙")])
    assert [h["quality_score"] for h in same_review] == [100, 95]
    tied = order_highlights([clip("乙", ending=4), clip("甲")])
    assert [(h["quality_score"], h["title"]) for h in tied] == [(95, "乙"), (95, "甲")]
