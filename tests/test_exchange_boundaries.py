from dataclasses import replace
from fractions import Fraction
from types import SimpleNamespace

import pytest

from clipper import edges
from clipper.excerpts import bind_exchange, excerpt_prompt, protects_turns
from clipper.media import Span
from clipper.selection import align
from clipper.timeline import Timeline, Track
from test_excerpts import Model, catalog


@pytest.mark.parametrize("boundary", [82159,82160,82161])
def test_rounding_of_non_integral_origin_uses_exact_frame_time(monkeypatch,boundary):
    frames = tuple(Fraction(i,1000) for i in (82040,82080,82120,82160,82200))
    monkeypatch.setattr(edges,"_read_timeline",lambda p: SimpleNamespace(frames=frames))
    assert edges._picture_hold(None, boundary, 82184) == 24
    assert edges._picture_hold(None, boundary, 82184, expected_frames=2) == 0


@pytest.mark.parametrize("boundary,end", [(82158,82184),(82162,82184),(82159,82160),
                                          (82040,82184),(82080,82220),(82200,82240)])
def test_never_treat_an_unaligned_or_long_tail_as_a_short_hold(monkeypatch,boundary,end):
    frames = tuple(Fraction(i,1000) for i in (82040,82080,82120,82160))
    monkeypatch.setattr(edges,"_read_timeline",lambda p: SimpleNamespace(frames=frames))
    assert not edges._picture_hold(None,boundary,end)


def pair():
    e = catalog()
    tracks = [Track(number=i,start=a,end=b,origin=0,audio=False,width=60,height=80)
              for i,(a,b) in enumerate([(0,17500),(17500,67600),(67600,96000)],1)]
    layout = Timeline(tracks=tracks,ends=[t.end for t in tracks],subtitles=[],issues=[])
    p, = e.plan(1,layout.ends,Model(),standalone=True,beats=True).highlights
    candidate = replace(e.resolve(p),span=Span(17300,67750))
    return e,layout,bind_exchange(candidate,layout,e)


def test_aligned_turns_and_their_retry_stay_in_one_episode():
    e,layout,c = pair()
    assert c.span == c.bounds == c.required == Span(17500,67600)
    assert c.core == e.lines[c.pick.anchor_id]
    for repair in [False,True]:
        assert align(c,layout,[],repair) == c.span


@pytest.mark.parametrize("spans,expected", [
    ([Span(17500,67600)],True),([Span(17600,67500)],True),([Span(17500,64000)],False),
    ([Span(19000,67600)],False),([Span(17500,44300),Span(46500,67600)],False),
    ([Span(17500,30200),Span(31200,67600)],True),
])
def test_pacing_cannot_omit_the_setup_anchor_or_reply(spans,expected):
    e,_,c = pair()
    assert protects_turns(c,e,spans) is expected


def test_full_scene_still_checks_the_actual_output_for_required_turns():
    e,_,c = pair()
    c.pick.start_ms,c.pick.end_ms = 0,96000
    prompt = excerpt_prompt(c,e,[Span(17000,60000)],"full scene")
    assert '"covered": false' in prompt and "Here is the bank transfer." in prompt


def test_single_annotation_cannot_claim_two_sources():
    from clipper.hook import _walk_in
    assert not _walk_in("Two people walk into a bank. They approach a teller.", "A customer screams.")
    assert _walk_in("Two people walk into a bank.", "They approach a teller.")
