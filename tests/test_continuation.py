from types import SimpleNamespace

import pytest

from clipper.conflicts import find_conflict
from clipper.media import Span


def clip(key, start, end, conflict):
    return dict(event_ids=[key],start_ms=start,end_ms=end,
                review={"beats":{"conflict_evidence":conflict,"ending_evidence":"有明确回应"}})


@pytest.mark.parametrize("reverse", [False,True])
@pytest.mark.parametrize("mode", ["continuation","other_window","other_actor","absent_phrase","later","new_scene"])
def test_adjacent_but_distinct_actions_are_at_most_a_notice(mode,reverse):
    a = clip("W0-S1",0,20000,"茶商在店里揭开箱子")
    b = clip("W0-S2" if mode!="other_window" else "W20000-S2",20000 if mode!="later" else 22000,
             39000,"顾客问他是否愿意道歉")
    event = "In the same room, C1 talks about the previous offer." if mode!="new_scene" else "C1 leaves."
    ev = SimpleNamespace(catalog=[dict(events=[(b["event_ids"][0],0,0,event)])],
        turns=[(Span(2500,4000),"W0-C1","What is in this box?"),
               (Span(15000,17500),"W0-C3","The silver pendant is for sale."),
               (Span(23000,25000),"W0-C1" if mode!="other_actor" else "W0-C2",
                "Who owns the silver pendant?" if mode!="absent_phrase" else "What happened?")])
    result = find_conflict(ev,a,[b]) if reverse else find_conflict(ev,b,[a])
    if mode == "continuation":
        assert result and result["action"] == "compare"
    else:
        assert result is None
