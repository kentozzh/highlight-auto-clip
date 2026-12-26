"""An omitted-turn repair must stay with the same event and never skip review."""
from dataclasses import replace

import pytest

from clipper.exchange import recover_exchange
from clipper.media import Span
from clipper.pacing import Edit
from clipper.selection import Evidence, Pick, Screening
from clipper.timeline import Timeline, Track


def example():
    timeline = Timeline(ends=[10000, 125000], subtitles=[], issues=[], tracks=[
        Track(number=n, start=a, end=b, width=64, height=48, audio=True, origin=0)
        for n, (a, b) in enumerate([(0, 10000), (10000, 125000)], 1)])
    lines = [(12000, 15000), (16000, 19000), (52000, 57000)]
    records = [dict(offset_ms=0, shots=[dict(start_ms=9997)],
                    scenes=[dict(event="argument", evidence="a demand and response",
                                 span=dict(start_ms=7000, end_ms=76000))],
                    dialogue=[dict(speaker="A", text=f"An exchange {a}", span=dict(start_ms=a, end_ms=b))
                              for a, b in lines])]
    ev = Evidence(records, list(timeline.runs()))
    c = ev.resolve(Pick(event_id="W0-S1", anchor_id="W0-D3", start_ms=30000, end_ms=75000))
    v = Screening(title="回答", matches_event=False, missing_payoff=False, missing_referent=True,
                  misleading=False, broken_speech=False, abrupt_audio=False, requires_backstory=True,
                  opening=3, conflict=4, ending=4, comment="The demand has been cut.")
    return c, v, Edit((c.span,)), ev, timeline


def test_restore_original_turns_within_main_episode():
    c, v, edit, ev, timeline = example()
    result = recover_exchange(c, v, edit, ev, timeline)
    assert result.span == Span(10000, 76000)
    assert result.core == c.core and result.events == c.events
    assert result.pick.anchor_id == c.pick.anchor_id
    assert c.span == Span(30000, 75000)
    assert result.bounds.start_ms == 10000


@pytest.mark.parametrize("risk", ["not_cropped", "one_line", "missing_beat", "other", "audio",
                                  "speech", "restored", "crossing", "too_long", "multiple"])
def test_do_not_purchase_speculative_expansions(risk):
    c, v, edit, ev, tl = example()
    if risk == "not_cropped":
        c = replace(c, pick=c.pick.model_copy(update={"start_ms": 25000}))
    if risk == "one_line":
        ev.turns = ev.turns[1:]
    if risk == "missing_beat":
        v.matches_event = True
    if risk == "other":
        v.missing_referent = False
    if risk == "audio":
        v.abrupt_audio = True
    if risk == "speech":
        v.broken_speech = True
    if risk == "restored":
        edit = replace(edit, restored_ms=300)
    if risk == "crossing":
        ev.lines["W0-D4"] = Span(9999, 10800)
    if risk == "too_long":
        ev.events[c.pick.event_id] = Span(7000, 112000)
    if risk == "multiple":
        c.events.append("W0-S2")
    assert recover_exchange(c, v, edit, ev, tl) is None
