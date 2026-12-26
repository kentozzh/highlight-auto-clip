"""Speaker, time and scene contracts between the window model and ranked edits."""
import json
from types import SimpleNamespace

import pytest

from clipper import narrative
from clipper.batch import Batch
from clipper.excerpts import bind_exchange, protects_turns
from clipper.media import Span
from clipper.selection import Evidence, Shortlist
from clipper.timeline import Timeline, Track


class Planner:
    def __init__(self, **changes):
        self.proposal = dict(event_id="W0-S1", anchor_id="W0-D3",
                             setup_id="W0-D2", response_id="W0-D4")
        self.proposal.update(changes)

    def ask(self, prompt, media, schema):
        assert schema is Shortlist and not media
        self.prompt = prompt
        self.catalog = json.loads(prompt.splitlines()[-1])
        return schema(highlights=[self.proposal])


def window(offset=0, name="the driver", last="B"):
    dialogue = [(0, 1500, "A", "Earlier."),
                (2400, 3900, "A", "You promised to pay me."),
                (4000, 7000, "B", "Where's the invoice?"),
                (8500, 11300, last, "Here's the receipt."),
                (15400, 17000, "A", "Let's go.")]
    return dict(offset_ms=offset, shots=[],
                characters=[dict(id="A", description=name), dict(id="B", description="buyer")],
                scenes=[dict(span=dict(start_ms=1000, end_ms=16000), event="A demands payment",
                             evidence="B asks for an invoice. A produces a receipt.")],
                dialogue=[dict(span=dict(start_ms=a,end_ms=b),speaker=s,text=t) for a,b,s,t in dialogue])


def timeline():
    return Timeline(ends=[20000,40000,60000], subtitles=[], issues=[],
                    tracks=[Track(number=i+1, start=20000*i, end=20000*(i+1), origin=0, audio=True,
                                  width=64, height=48) for i in range(3)])


def request(model, records=None, *, ends=None, new=True):
    e = Evidence(records or [window()], [Span(0,60000)])
    ranking = e.plan(1, ends or timeline().ends, model, standalone=True, beats=True, grounded=new)
    return e, ranking.highlights[0]


def test_window_speaker_scope_and_unclipped_relative_turns():
    p = Planner()
    e, pick = request(p, [window(), window(20000, "the judge")])
    first, second = p.catalog
    assert first["window_cast"]["A"] == "the driver"
    assert second["window_cast"]["A"] == "the judge"
    assert first["dialogue"][0] == ["W0-D1", "Earlier.", "A", -1000, 500]
    assert second["dialogue"][-1] == ["W20000-D5", "Let's go.", "A", 14400, 16000]
    assert "Speaker labels" in p.prompt
    assert pick.setup_id == "W0-D2" and pick.response_id == "W0-D4"
    assert (pick.start_ms,pick.end_ms) == (1000,16000)
    candidate = bind_exchange(e.resolve(pick), timeline(), e)
    assert candidate.required == Span(2400,11300)
    assert protects_turns(candidate, e, (Span(1200,15100),))
    assert not protects_turns(candidate, e, (Span(3400,15100),))
    assert not protects_turns(candidate, e, (Span(1200,7100),))
    assert not protects_turns(candidate, e, (Span(1200,3960),Span(7900,15900)))
    assert candidate.evidence.endswith("A produces a receipt.")


def test_independence_guidance_keeps_visual_and_context_dependent_reserves():
    records = [window(i * 20000, "an unconfirmed relative") for i in range(6)]
    records[0]["dialogue"] = []
    records[0]["scenes"][0].update(event="A rescue", evidence="A pulls a child from a burning car.")
    records[-1]["scenes"][0].update(event="A reunion", evidence="A calls a name. B looks up.")
    evidence = Evidence(records, [Span(0, 120000)])

    class Slate:
        calls = 0

        def ask(self, prompt, media, schema):
            self.calls += 1
            assert schema is Shortlist and not media
            assert "shortlist of 6 DISTINCT" in prompt
            assert "first 2 picks" in prompt
            assert "Hide other events, cast notes and the event summary" in prompt
            assert "visible evidence alone" in prompt
            assert "cannot establish a relationship" in prompt
            catalog = json.loads(prompt.splitlines()[-1])
            return schema(highlights=[{"event_id": row["event_id"]} for row in catalog])

    model = Slate()
    result = evidence.plan(2, range(20000, 120001, 20000), model, standalone=True, beats=True, grounded=True)
    assert model.calls == 1
    assert [pick.event_id for pick in result.highlights] == evidence.order
    assert result.highlights[0].anchor_id == "W0-S1"


@pytest.mark.parametrize("changes", [
    {"setup_id":"W0-D1"}, {"setup_id":"W0-D4"}, {"response_id":"W0-D5"},
    {"setup_id":"W20000-D2"}, {"setup_id":"W0-D100"}, {"response_id":""},
    {"through_event_id":"W0-S1"}, {"anchor_id":"W0-S1"},
])
def test_unverifiable_pairs_keep_full_nomination(changes):
    _, pick = request(Planner(**changes))
    assert not pick.setup_id and not pick.response_id
    assert (pick.start_ms,pick.end_ms) == (1000,16000)


def test_two_voices_and_one_episode_are_required():
    one_voice = window(last="A")
    one_voice["dialogue"][2]["speaker"] = "A"
    _, single = request(Planner(), [one_voice])
    assert not single.setup_id
    _, joined = request(Planner(), [window(last="B")], ends=[5000,20000])
    assert not joined.setup_id
    _, legacy = request(Planner(), [window(last="B")], new=False)
    assert not legacy.setup_id


def test_brief_answer_in_a_three_turn_exchange_survives_alignment_and_tail_refinement(tmp_path):
    record = window(last="A")
    record["dialogue"][3]["span"] = dict(start_ms=8500, end_ms=8700)
    record["dialogue"][1]["span"] = dict(start_ms=3800, end_ms=3990)
    record["scenes"][0]["span"] = dict(start_ms=3000, end_ms=19500)
    evidence, pick = request(Planner(), [record])
    assert (pick.start_ms,pick.end_ms) == (3000,19500)
    c = bind_exchange(evidence.resolve(pick), timeline(), evidence)
    assert c.required == Span(3800,8700)
    worker = Batch(SimpleNamespace(sources=[tmp_path/"unused"]),None,None)
    worker._align = lambda *_: Span(4010,8450)
    worker._refine = lambda *_: (Span(3000,8540), 80)
    aligned, cut, hold = worker._aligned_cut(c, False, evidence)
    assert cut == aligned == c.span and not hold
    assert protects_turns(c, evidence, (cut,))


def test_switch_changes_decision_key_without_invalidating_verified_media(tmp_path, monkeypatch):
    worker = Batch(SimpleNamespace(sources=[tmp_path/str(i) for i in range(3)]),None,None)
    worker.grounded = True
    keys = ("candidates","decision","review/clip","export/1/highlight","narrative/0")
    new = [worker.stage_context(k) for k in keys]
    monkeypatch.setenv("CLIPPER_GROUNDED_EVENTS","0")
    saved = Batch(worker.job,None,None)
    old = [saved.stage_context(k) for k in keys]
    assert [a!=b for a,b in zip(new,old)] == [True,True,False,False,False]
    p = Planner()
    request(p,new=False)
    assert "window_cast" not in p.catalog[0]
    assert p.catalog[0]["dialogue"][0] == ["W0-D1","Earlier."]


def test_analysis_keeps_language_and_omissions_explicit(monkeypatch,tmp_path):
    monkeypatch.setattr(narrative,"fast_probe",lambda _: SimpleNamespace(duration_ms=20000,has_audio=False))
    monkeypatch.setattr(narrative,"_scan",lambda *args: "")
    class Model:
        def ask(self,prompt,media,schema):
            assert "spoken language" in prompt and "unconfirmed identity" in prompt
            assert "response is absent" in prompt and "start_ms < end_ms" in prompt
            return schema(characters=[],dialogue=[],scenes=[])
    assert not narrative.analyze(tmp_path/"episode.mp4",Model(),subtitles=[],grounded=True,
                                 episode_joins=[],allow_empty=True).scenes
