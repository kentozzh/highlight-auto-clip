"""An exact adjacent quotation is evidence of a mismatch, not permission to recut."""
from dataclasses import replace

import pytest

from clipper.media import Span
from clipper.quoted_turns import omitted_quote
from clipper.selection import Evidence, Pick
from clipper.timeline import Timeline, Track


QUOTE = "Don't sign the second agreement again."


def example(head=False, *, spoken=QUOTE, quote=QUOTE):
    timeline = Timeline(ends=[20000, 40000], issues=[], subtitles=[], tracks=[
        Track(number=i+1, origin=0, start=i*20000, end=(i+1)*20000,
              audio=True, width=64, height=48) for i in range(2)])
    start, end = (20100, 37500) if head else (500, 19980)
    a, b = (15000, 19000) if head else (21500, 26000)
    scene = dict(event="Negotiations", evidence=f'The guest says “{quote}”',
                 span=dict(start_ms=start, end_ms=end))
    dialogue = [dict(speaker="A", text="Could you leave now?",
                     span=dict(start_ms=start+1600, end_ms=start+3200)),
                dict(speaker="B", text=spoken, span=dict(start_ms=a, end_ms=b))]
    records = [dict(offset_ms=0, scenes=[scene], dialogue=dialogue, shots=[])]
    evidence = Evidence(records, list(timeline.runs()))
    c = evidence.resolve(Pick(event_id="W0-S1", anchor_id="W0-D1", start_ms=start, end_ms=end))
    return c, evidence, timeline


@pytest.mark.parametrize("head", [False, True])
def test_verified_omission_does_not_change_edit_and_must_be_rechecked_after_alignment(head):
    c, ev, tl = example(head, spoken="Take care. " + QUOTE)
    original = replace(c)
    notice = omitted_quote(c, ev, tl)
    assert notice == dict(event_id="W0-S1", line_id="W0-D2", edge="head" if head else "tail",
                          quote=QUOTE, start_ms=15000 if head else 21500, end_ms=19000 if head else 26000,
                          gap_ms=1100 if head else 1520, cross_episode=True)
    assert c == original
    overlapping = Span(18000, 37500) if head else Span(500, 21600)
    assert omitted_quote(c, ev, tl, [overlapping]) is None
    assert omitted_quote(c, ev, tl, []) is None


def test_unicode_punctuation_and_chinese_quotes():
    text = "请你收回刚签好的这份合同"
    c, ev, tl = example(spoken=text+"。", quote=text)
    assert omitted_quote(c, ev, tl)["quote"] == text
    c = replace(c, evidence=f'Note: "{text}"')
    assert omitted_quote(c, ev, tl)["quote"] == text


@pytest.mark.parametrize("risk", [
    "multiple_events", "through", "visual", "paired", "required", "short", "changed", "middle",
    "duplicate", "same_time", "too_far", "too_long", "touching", "nonadjacent", "silent", "gap",
    "ambiguous_notes", "partial_turn", "same_episode", "not_quoted",
])
def test_no_weak_quote_or_unverified_cross_episode_diagnosis(risk):
    c, ev, tl = example()
    if risk == "multiple_events":
        c = replace(c, events=["W0-S1", "W0-S2"])
    if risk in ("through", "visual", "paired"):
        update = {"through": {"through_event_id": "W0-S2"}, "visual": {"anchor_id": "W0-S1"},
                  "paired": {"setup_id": "W0-D1", "response_id": "W0-D2"}}[risk]
        c = replace(c, pick=c.pick.model_copy(update=update))
    if risk == "required":
        c = replace(c, required=c.core)
    if risk == "short":
        c, ev, tl = example(spoken="Goodbye.", quote="Goodbye.")
    if risk == "changed":
        c, ev, tl = example(spoken=QUOTE.replace("second", "third"))
    if risk == "middle":
        c, ev, tl = example(spoken="John, " + QUOTE + " Goodbye.")
    if risk == "duplicate":
        ev.turns.append((Span(27000, 28000), "A", QUOTE))
    if risk == "same_time":
        ev.lines["W0-D3"] = ev.lines["W0-D2"]
    if risk in ("too_far", "too_long", "partial_turn", "same_episode"):
        span = {"too_far": Span(23500, 25500), "too_long": Span(21500, 31000),
                "partial_turn": Span(19950, 26000), "same_episode": Span(15000, 17000)}[risk]
        ev.turns[1] = span, "B", QUOTE
        ev.lines["W0-D2"] = span
    if risk == "touching":
        c = replace(c, span=Span(1000, 20001))
    if risk == "nonadjacent":
        tl.tracks[1].number = 3
    if risk == "silent":
        tl.tracks[1].audio = False
    if risk == "gap":
        c = replace(c, span=Span(500, 19200))
    if risk == "ambiguous_notes":
        c = replace(c, evidence=c.evidence+" "+c.evidence)
    if risk == "not_quoted":
        c = replace(c, evidence=QUOTE)
    assert omitted_quote(c, ev, tl) is None
