"""Timing and prompt contracts for single-scene dialogue exchanges."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from clipper.batch import Batch
from clipper.excerpts import exchange_span, excerpt_prompt
from clipper.media import Span
from clipper.selection import Evidence, Pick, Ranking, Shortlist
from clipper.timeline import Timeline, Track


def catalog(end=96000):
    lines = [
        (3000, 5700, "First topic, not an accusation."),
        (17500, 20700, "I paid you the entire sum!"),
        (43900, 47500, "Where is your receipt?"),
        (63600, 67600, "Here is the bank transfer."),
        (81200, 83500, "Let's go home."),
    ]
    rows = [dict(speaker=str(i%2), text=t, span=dict(start_ms=a,end_ms=b))
            for i,(a,b,t) in enumerate(lines) if b <= end]
    records = [dict(offset_ms=0, scenes=[
        dict(event="one dispute", evidence="the receipt is in the folder",
             span=dict(start_ms=0, end_ms=end))], dialogue=rows, shots=[])]
    return Evidence(records, [Span(0, end)])


class Model:
    def __init__(self, **kwargs):
        self.pick = dict(event_id="W0-S1", anchor_id="W0-D3", setup_id="W0-D2", response_id="W0-D4")
        self.pick.update(kwargs)

    def ask(self, text, media, schema):
        self.text = text
        assert schema is Shortlist and not media
        return schema(highlights=[self.pick])


def test_long_exchange_uses_a_pair_of_real_turns_and_keeps_the_source_claim():
    e = catalog()
    model = Model(start_ms=3, end_ms=12)
    rank = e.plan(1, [14000, 80000, 96000], model, standalone=True, beats=True)
    pick, = Ranking.model_validate_json(rank.model_dump_json()).highlights
    assert (pick.start_ms, pick.end_ms) == (16700,69000)
    assert "setup_id" in model.text and "response_id" in model.text
    item, = json.loads(model.text.splitlines()[-1])
    assert item["seconds"] == 96 and item["episode_join"]
    candidate = e.resolve(pick)
    assert candidate.core == e.lines["W0-D3"]
    assert candidate.span == Span(16700,69000)
    prompt = excerpt_prompt(candidate, e, [candidate.span], "")
    evidence = json.loads(prompt.splitlines()[-1])
    assert "the receipt is in the folder" in evidence["source"]
    assert [v["covered"] for v in evidence["required_exchange"]] == [True,True,True]
    assert evidence["required_exchange"][0]["line"] == "I paid you the entire sum!"
    assert evidence["required_exchange"][-1]["line"] == "Here is the bank transfer."


def test_excerpt_prompt_preserves_original_and_flags_incomplete_cuts():
    e = catalog()
    p, = e.plan(1,[96000],Model(),standalone=True,beats=True).highlights
    candidate = e.resolve(p)
    prompt = excerpt_prompt(candidate, e, [Span(17501,47500),Span(64000,69000)], "caption matched")
    data = json.loads(prompt.splitlines()[-1])
    assert data["source"] == "caption matched"
    assert [v["covered"] for v in data["required_exchange"]] == [False,True,False]


@pytest.mark.parametrize("kwargs", [
    dict(setup_id=""),dict(response_id=""),dict(setup_id="W0-S1"),dict(setup_id="W0-D55"),
    dict(setup_id="W1-D2"),dict(response_id="W0-D1"),dict(setup_id="W0-D4"),
    dict(setup_id="W0-D1", response_id="W0-D5"),
])
def test_unverified_pairs_do_not_change_cuts_or_prompt(kwargs):
    e = catalog()
    p, = e.plan(1,[96000],Model(**kwargs),standalone=True,beats=True).highlights
    assert (p.start_ms,p.end_ms) == (21900,65500)
    assert not p.setup_id and not p.response_id
    assert excerpt_prompt(e.resolve(p),e,[Span(21900,65500)],"old") == "old"


def test_keep_short_scene_and_legacy_behavior():
    e = catalog(63000)
    model = Model(setup_id="",response_id="")
    new, = e.plan(1,[63000],model,standalone=True,beats=True).highlights
    old, = e.plan(1,[63000],model,standalone=True).highlights
    assert new.start_ms == 0 and new.end_ms == 63000
    assert old.start_ms == 21900 and old.end_ms == 63000
    assert not new.setup_id
    old_format = dict(event_id="W0-S1",anchor_id="W0-D3",start_ms=21900,end_ms=63000)
    assert Pick(**old_format) == old


@pytest.mark.parametrize("ends, result", [
    ([17500,67600,96000],Span(17500,67600)),
    ([17501,96000],None),([22500,96000],None),([67599,96000],None),
    ([400,96000],Span(16700,69000)),
])
def test_exchange_cannot_leak_into_an_adjacent_episode(ends, result):
    e = catalog()
    assert exchange_span(e.events["W0-S1"],e.lines["W0-D3"],e.lines["W0-D2"],
                         e.lines["W0-D4"],ends) == result


def test_multi_event_nomination_never_replaces_cited_visual_endpoint():
    e = catalog()
    e.events["W0-S1"] = Span(0,70000)
    e.events["W0-S2"] = Span(70000,96000)
    e.order.append("W0-S2")
    pick, = e.plan(1,[96000],Model(through_event_id="W0-S2"),standalone=True,beats=True).highlights
    assert (pick.start_ms,pick.end_ms) == (0,96000)
    assert not pick.setup_id


def test_episode_joins_on_local_clock_and_revisions(tmp_path,monkeypatch):
    sources = [tmp_path / f"{n}.mp4" for n in range(3)]
    for s in sources:
        s.touch()
    tracks = [Track(number=i+1,start=i*20000,end=(i+1)*20000,origin=0,audio=True,
                    width=60,height=80) for i in range(3)]
    job = SimpleNamespace(sources=sources,workdir=tmp_path)
    for enabled in (True,False):
        monkeypatch.setenv("CLIPPER_EVENT_BEATS", "1" if enabled else "0")
        worker = Batch(job,None,Model())
        worker.timeline = Timeline(tracks=tracks,ends=[20000,40000,60000],subtitles=[],issues=[])
        monkeypatch.setattr("clipper.batch.render",lambda *a,**kw: Path("unused"))
        monkeypatch.setattr("clipper.batch.analyze",lambda *a,**kw: kw)
        kw = worker.read_window(Span(10000,40000))
        assert kw.get("episode_joins") == ([10000] if enabled else None)
        assert bool(kw.get("grounded")) == enabled
        assert worker.stage_context("decision")["preview_revision"] == (12 if enabled else 4)
        assert worker.stage_context("candidates")["shortlist_revision"] == (4 if enabled else 1)
        assert "preview_revision" not in worker.stage_context("export/1/highlight")
