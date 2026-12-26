from dataclasses import replace
from types import SimpleNamespace

import pytest

from clipper import context_lead as context
from clipper.edges import _Frame
from clipper.media import Span
from clipper.pacing import Edit, Removal
from clipper.timeline import Timeline, Track


@pytest.fixture
def scene(monkeypatch):
    track = Track(number=2, start=5000, end=60000, origin=160, audio=True, width=64, height=48)
    question, reply = "¿Quién vendió la casa?", "La vendió María."
    cues = [dict(start_ms=12500, end_ms=14100, text=question),
            dict(start_ms=14100, end_ms=15800, text=reply.rstrip("."))]
    timeline = Timeline(tracks=[track], ends=[5000, 60000], subtitles=cues, issues=[])
    turns = [(Span(12500, 14100), "W0-A", question),
             (Span(14100, 15020), "W0-B", reply),
             (Span(15020, 15800), "W15020-X", "vendió María")]
    evidence = SimpleNamespace(turns=turns, shots={12520})
    candidate = SimpleNamespace(events=["event"], pick=SimpleNamespace(anchor_id="line"),
                                evidence="The buyer walks away.", core=Span(24000, 25000),
                                bounds=Span(track.start, track.end))
    edit = Edit((Span(15000, 26000), Span(27000, 40000)), (Removal(26000, 27000, "hold"),))

    def frames(source, origin, point):
        assert (source, origin, point) == ("second", 160, 7500)
        return [_Frame(t, bytes([80 if t < point else 155])*1024) for t in range(7100, 7900, 40)]

    monkeypatch.setattr(context, "_frames", frames)
    monkeypatch.setattr(context, "_voices", lambda *a: [Span(5600, 6900), Span(7600, 10800)])
    monkeypatch.setattr(context, "_headroom", lambda *a: 2)
    return ["first", "second"], timeline, edit, candidate, evidence


def test_recover_question_and_split_reply_from_hard_cut(scene):
    edit = context.restore_context(*scene)
    assert edit.spans == (Span(12500, 26000), Span(27000, 40000))
    assert edit.restored_reason == "question_answer" and edit.restored_ms == 2500
    assert edit.render_options() == {"attenuation_db": 2}
    assert edit.original_start() == scene[2]


def test_no_captions_require_both_complete_quotes(scene):
    _, tl, original, candidate, evidence = scene
    tl.subtitles.clear()
    evidence.turns.pop()
    evidence.turns[-1] = (Span(14100, 15800), *evidence.turns[-1][1:])
    candidate.evidence = evidence.turns[0][2]
    assert context.restore_context(*scene) is original
    candidate.evidence += " " + evidence.turns[1][2]
    assert context.restore_context(*scene).restored_ms == 2500


@pytest.mark.parametrize("change", [
    lambda t, c, e: t.subtitles[1].update(text="No tengo idea."),
    lambda t, c, e: t.subtitles[0].update(start_ms=12100),
    lambda t, c, e: t.subtitles[1].update(end_ms=15020),
    lambda t, c, e: t.subtitles.insert(0, dict(start_ms=12000, end_ms=12600, text="Overlap")),
    lambda t, c, e: e.turns.insert(0, (Span(11200, 12520), "W0-X", "Overlap")),
    lambda t, c, e: e.turns.__setitem__(1, (e.turns[1][0], "W0-A", e.turns[1][2])),
    lambda t, c, e: e.turns.__setitem__(1, (e.turns[1][0], "W1-B", e.turns[1][2])),
    lambda t, c, e: e.shots.clear(),
    lambda t, c, e: setattr(t.tracks[0], "audio", False),
    lambda t, c, e: setattr(t.tracks[0], "start", 12600),
    lambda t, c, e: setattr(c, "bounds", Span(13000, 40000)),
    lambda t, c, e: setattr(c, "core", Span(26000, 26500)),
    lambda t, c, e: setattr(c.pick, "anchor_id", "event"),
    lambda t, c, e: c.events.append("later"),
])
def test_insufficient_or_conflicting_evidence_skips_probes(scene, change, monkeypatch):
    _, timeline, original, candidate, evidence = scene
    change(timeline, candidate, evidence)
    monkeypatch.setattr(context, "_frames", lambda *a: pytest.fail("Unexpected media probe"))
    assert context.restore_context(*scene) is original


@pytest.mark.parametrize("kwargs", [
    dict(restored_ms=900), dict(removals=(Removal(12000, 15000, "setup"),)),
    dict(spans=(Span(15000, 29000),)),
])
def test_no_second_extension_undoing_a_cut_or_excessive_background(scene, kwargs):
    sources, tl, edit, candidate, evidence = scene
    original = replace(edit, **kwargs)
    assert context.restore_context(sources, tl, original, candidate, evidence) is original


@pytest.mark.parametrize("runs", [
    [], [Span(7460, 10800)], [Span(7590, 10800)], [Span(7600, 9100)], [Span(9900, 10800)],
])
def test_require_safe_voice_onset_and_audible_reply(scene, monkeypatch, runs):
    monkeypatch.setattr(context, "_voices", lambda *a: runs)
    assert context.restore_context(*scene) is scene[2]


@pytest.mark.parametrize("probe", ["_frames", "_voices", "_headroom"])
def test_probe_failures_are_reversible(scene, monkeypatch, probe):
    def fail(*args):
        raise ValueError("Unknown probe result")
    monkeypatch.setattr(context, probe, fail)
    assert context.restore_context(*scene) is scene[2]


def test_keep_old_cut_without_real_shot_change(scene, monkeypatch):
    monkeypatch.setattr(context, "_frames", lambda *a: [])
    assert context.restore_context(*scene) is scene[2]
