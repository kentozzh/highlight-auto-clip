"""Keep genuine episode joins while rejecting silent coarse scene overruns."""
from array import array
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest

from clipper import edges
from clipper.media import Span
from clipper.selection import Candidate, Pick, align
from clipper.timeline import Timeline, Track


@pytest.fixture
def boundary(monkeypatch):
    tl = Timeline(ends=[8000, 16000], issues=[], subtitles=[], tracks=[
        Track(number=i+1, start=8000*i, end=8000*(i+1), origin=42,
              audio=True, width=64, height=48) for i in range(2)])
    src = [Path("first.mp4"), Path("second.mp4")]
    span = Span(1200, 8053)
    pick = Pick(event_id="first", anchor_id="first", start_ms=1200, end_ms=8053)
    candidate = Candidate(pick, ["first"], "visual event", span, span, Span(0, 16000))
    evidence = SimpleNamespace(events={"first": span, "next": Span(8053, 14700)}, lines={})
    monkeypatch.setattr(edges, "_read_timeline", lambda source: SimpleNamespace(
        frames=tuple(Fraction(n, 25) for n in range(200)), info=SimpleNamespace(duration_ms=8000)))
    def frames(source, origin, end):
        return ([edges._Frame(ms, bytes([80])*1024) for ms in (7880, 7920, 7960)] if source == src[0] else
                [edges._Frame(ms, bytes([180])*1024) for ms in (0, 40, 80, 120, 160)])
    monkeypatch.setattr(edges, "_frames", frames)
    monkeypatch.setattr(edges, "_audio", lambda source, start, length: bytes(length*64))
    monkeypatch.setattr(edges, "_detector", lambda: SimpleNamespace(reset=lambda: None,
                                                                  process=lambda data: .01))
    return src, tl, candidate, evidence


@pytest.mark.parametrize("ms", [1, 53, 120])
def test_visual_overrun_clamps_all_right_edges_including_repair(monkeypatch, boundary, ms):
    src, tl, c, ev = boundary
    span = Span(1200, 8000+ms)
    c = replace(c, core=span, span=span, pick=c.pick.model_copy(update={"end_ms": span.end_ms}))
    ev.events.update(first=span, next=Span(span.end_ms, 14700))
    out = edges.trim_visual_overrun(src, tl, c, ev)
    assert out.core == out.span == Span(1200, 8000)
    assert out.bounds == Span(0, 8000) and c.span == span
    assert out.pick == c.pick and out.events == c.events and ev.events["first"] == span
    assert edges.trim_visual_overrun(src, tl, out, ev) is out
    monkeypatch.setattr("clipper.selection.refine_edges", lambda src, part, bound: part)
    assert align(out, tl, src).end_ms == align(out, tl, src, repair=True).end_ms == 8000


@pytest.mark.parametrize("fault", [
    "dialogue_anchor", "through", "multi_event", "subtitle", "caption", "long", "another_scene",
    "four_frames", "ambiguous", "onset", "music", "truncated", "missing", "proposed_extension",
])
def test_uncertain_or_intentional_cross_episode_shot_is_preserved(boundary, monkeypatch, fault):
    src, tl, c, ev = boundary
    if fault == "dialogue_anchor":
        c = replace(c, pick=c.pick.model_copy(update={"anchor_id": "D"}))
    elif fault == "through":
        c = replace(c, pick=c.pick.model_copy(update={"through_event_id": "next"}))
    elif fault == "multi_event":
        c = replace(c, events=["first", "next"])
    elif fault == "subtitle":
        tl.subtitles.append(dict(start_ms=7900, end_ms=8100, text="a name"))
    elif fault == "caption":
        ev.lines["D1"] = Span(7200, 8000)
    elif fault == "long":
        span = Span(1200, 8121)
        c = replace(c, core=span, span=span, pick=c.pick.model_copy(update={"end_ms": span.end_ms}))
        ev.events.update(first=span, next=Span(8121, 14700))
    elif fault == "another_scene":
        ev.events.pop("next")
    elif fault == "four_frames":
        monkeypatch.setattr(edges, "_read_timeline", lambda source: SimpleNamespace(
            frames=tuple(Fraction(n, 60) for n in range(480)), info=SimpleNamespace(duration_ms=8000)))
    elif fault == "ambiguous":
        monkeypatch.setattr(edges, "_frames", lambda *a: [
            edges._Frame(t, bytes([80])*1024) for t in (0, 40, 80, 120, 160)])
    elif fault == "onset":
        monkeypatch.setattr(edges, "_detector", lambda: SimpleNamespace(reset=lambda: None, process=lambda data: .8))
    elif fault == "music":
        monkeypatch.setattr(edges, "_audio", lambda *a: (array("f", [.1]) * (a[2]*16)).tobytes())
    elif fault == "truncated":
        monkeypatch.setattr(edges, "_audio", lambda *a: b"")
    elif fault == "missing":
        def missing(*args):
            raise OSError("source disappeared")
        monkeypatch.setattr(edges, "_frames", missing)
    elif fault == "proposed_extension":
        c = replace(c, pick=c.pick.model_copy(update={"end_ms": 8560}))
    assert edges.trim_visual_overrun(src, tl, c, ev) is c
