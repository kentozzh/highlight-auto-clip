"""Safety checks for shortening openings without moving an existing join."""
from types import SimpleNamespace

import pytest

from clipper import pacing
from clipper.edges import _Frame
from clipper.media import Span
from clipper.timeline import Timeline, Track
from scripts import compare_openings, replay_batch


def frame(ms, shade):
    return _Frame(ms, bytes([shade]) * 1024)


@pytest.fixture
def sample(monkeypatch):
    track = Track(number=1, start=30000, end=90000, audio=True, width=256, height=384, origin=500)
    timeline = Timeline(tracks=[track], ends=[90000], subtitles=[], issues=[])
    candidate = SimpleNamespace(events=["main"], pick=SimpleNamespace(anchor_id="line"),
                                core=Span(50000, 51000))
    events = [["intro", 32500, 37500, "aside", "Ella dice que no lo sabía."],
              ["main", 37500, 75000, "appeal", "Por favor vuelve conmigo."]]
    evidence = SimpleNamespace(events={"main": Span(37500, 75000)}, catalog=[{"events": events}],
                               shots=[37350], turns=[
                                   (Span(35300, 37380), "A", "Ella dice que no lo sabía"),
                                   (Span(38350, 40500), "B", "Por favor vuelve conmigo, te quiero."),
                                   (Span(41500, 45000), "C", "No"),
                                   (Span(46000, 49000), "B", "Por favor")])
    data = SimpleNamespace(
        frames=[frame(i, 85 if i < 7320 else 154) for i in range(6400, 7960, 40)],
        runs=[Span(5180, 6900), Span(8000, 9200)], clock=timeline,
        evidence=evidence, candidate=candidate, cut=Span(35000, 75000))
    monkeypatch.setattr(pacing, "_voices", lambda *a: data.runs)
    monkeypatch.setattr(pacing, "_frames", lambda *a, **kw: data.frames)
    return data


def preview(data, **opts):
    return pacing.tighten(["input"], data.clock, data.cut, data.candidate, data.evidence, **opts)


def test_adjacent_dialogue_requires_two_quotes_cut_and_voice_gap(sample):
    edit = preview(sample)
    assert edit.spans == (Span(37320, 75000),)
    assert edit.metadata()["omissions"] == [dict(start_ms=35000, end_ms=37320, reason="previous_scene")]
    assert "earlier scene" in edit.instruction()
    assert preview(sample, legacy=True).spans == (sample.cut,)


@pytest.mark.parametrize("risk", [
    "no_prior_quote", "no_next_quote", "shared_quote", "speaker_returns", "overlapping_line",
    "gap_between_events", "no_shot", "no_cut", "late_outgoing", "early_incoming", "no_voice",
    "no_incoming", "invalid_anchor", "visual", "two_events", "extra_prefix", "late_cut",
])
def test_incomplete_scene_evidence_cannot_authorize_a_trim(sample, risk):
    e = sample.evidence
    left, right = e.catalog[0]["events"]
    if risk == "no_prior_quote":
        left[4] = ""
    elif risk == "no_next_quote":
        right[4] = ""
    elif risk == "shared_quote":
        right[4] += left[4]
    elif risk == "speaker_returns":
        e.turns[-1] = (e.turns[-1][0], "A", "again")
    elif risk == "overlapping_line":
        e.turns[0] = (Span(35300, 37490), *e.turns[0][1:])
    elif risk == "gap_between_events":
        left[2] -= 20
    elif risk == "no_shot":
        e.shots = []
    elif risk == "no_cut":
        sample.frames = []
    elif risk == "late_outgoing":
        sample.runs[0] = Span(5180, 7100)
    elif risk == "early_incoming":
        sample.runs[1] = Span(7430, 8100)
    elif risk == "no_voice":
        sample.runs = []
    elif risk == "no_incoming":
        sample.runs.pop()
    elif risk == "invalid_anchor":
        sample.candidate.core = Span(35700, 36000)
    elif risk == "visual":
        sample.candidate.pick.anchor_id = "main"
    elif risk == "two_events":
        sample.candidate.events.append("another")
    elif risk == "extra_prefix":
        e.turns.insert(0, (Span(35000, 35200), "D", "unverified"))
    elif risk == "late_cut":
        e.turns[1] = (Span(37500, 40500), *e.turns[1][1:])
        sample.frames = [frame(i, 85 if i < 7600 else 154) for i in range(6400, 7960, 40)]
    assert preview(sample).spans == (sample.cut,)


@pytest.fixture
def setup(sample):
    sample.evidence.turns = sample.evidence.turns[1:] + [(Span(50000, 51000), "C", "Stop.")]
    sample.evidence.shots = [35000, 43100]
    sample.evidence.events["main"] = sample.cut
    sample.frames = [frame(i, 85) for i in range(5000, 9040, 40)]
    sample.runs = [Span(8200, 9200)]
    return sample


def test_same_shot_leaves_establishing_picture_and_uses_frame_pts(setup):
    setup.runs = [Span(8215, 9300)]
    edit = preview(setup)
    assert edit.spans == (Span(37000, 75000),)
    assert edit.removals[0].reason == "setup" and "opening shot" in edit.instruction()
    assert preview(setup, legacy=True).spans == (setup.cut,)


@pytest.mark.parametrize("risk", ["action", "flash", "fade", "frame_gap", "early_voice",
                                  "late_voice", "silent", "shot", "visual", "short"])
def test_same_shot_protects_action_and_incomplete_probes(setup, risk):
    if risk == "action":
        setup.frames[8] = _Frame(5320, bytes([162])*51 + bytes([85])*973)
    elif risk == "flash":
        setup.frames[8] = frame(5320, 235)
    elif risk == "fade":
        setup.frames[0] = frame(5000, 15)
    elif risk == "frame_gap":
        setup.frames = setup.frames[:8] + setup.frames[10:]
    elif risk == "early_voice":
        setup.runs.insert(0, Span(5350, 5600))
    elif risk == "late_voice":
        setup.runs = [Span(9020, 9300)]
    elif risk == "silent":
        setup.runs = []
    elif risk == "shot":
        setup.evidence.shots.append(36400)
    elif risk == "visual":
        setup.candidate.pick.anchor_id = "main"
    elif risk == "short":
        setup.cut = Span(35000, 66000)
    assert preview(setup).spans == (setup.cut,)


@pytest.mark.parametrize("opts", [dict(round3=True), dict(round4=True), dict(pacing=False)])
def test_legacy_replay_cannot_mix_in_new_openings(opts):
    with pytest.raises(ValueError, match="Updated openings"):
        replay_batch.replay({}, [], None, None, new_openings=True, **opts)


def test_compare_uses_the_first_retained_utterance(monkeypatch):
    monkeypatch.setattr(compare_openings, "_audio", lambda *a: b"samples")
    monkeypatch.setattr(compare_openings, "_detector", lambda: None)
    monkeypatch.setattr(compare_openings, "_speech", lambda *a: [Span(100, 1500), Span(2800, 4000)])
    src = SimpleNamespace(name="preview.mp4")
    assert compare_openings._onset(src, 6000, 2000) == 2800
    assert compare_openings._onset(src, 6000, 4500) is None
    with pytest.raises(ValueError, match="inside detected speech"):
        compare_openings._onset(src, 6000, 1200)


def test_opening_comparison_refuses_an_interior_change():
    a = pacing.Edit((Span(0, 5000), Span(6000, 10000))).metadata()
    b = pacing.Edit((Span(1000, 5000), Span(6000, 10000))).metadata()
    assert compare_openings._offset(a, b) == 1000
    b["spans"][0]["end_ms"] -= 100
    b["spans"][1]["start_ms"] -= 100
    with pytest.raises(ValueError, match="identical retained intervals"):
        compare_openings._offset(a, b)
