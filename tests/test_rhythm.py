from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from clipper import pacing
from clipper.batch import Selected
from clipper.edges import _Frame
from clipper.media import Span
from clipper.selection import order_highlights
from clipper.timeline import Timeline, Track
from scripts.replay_batch import rerank


def frame(ms, level):
    return _Frame(ms, bytes([level])*1024)


def test_hold_requires_a_stable_shot_and_keeps_a_second_of_reaction():
    frames = [frame(t, 110) for t in range(0, 2600, 40)]
    assert pacing._hold_start(frames, 2600) == 1000
    assert pacing._hold_start(frames[:35], 1400) is None
    assert pacing._hold_start([], 1500) is None
    frames[-10] = frame(2200, 75)
    assert pacing._hold_start(frames, 2600) is None
    frames[-10] = _Frame(2200, bytes([154])*16 + bytes([110])*1008)
    assert pacing._hold_start(frames, 2600) is None


def test_hard_cut_rejects_a_transient_flash():
    assert pacing._hard_cut([frame(i*40, v) for i, v in enumerate([90, 92, 160, 93])], 80) is None
    assert pacing._hard_cut([frame(i*40, v) for i, v in enumerate([90, 92, 160, 162])], 90) == 80


def timeline():
    return Timeline(tracks=[Track(number=i+1, start=i*30000, end=(i+1)*30000, origin=0,
                                  audio=True, width=32, height=48) for i in range(2)],
                    ends=[30000, 60000], issues=[], subtitles=[])


def test_lead_needs_a_cut_and_confirmed_speech_after_the_cut(monkeypatch):
    clock = timeline()
    cut = Span(0, 55000)
    frames = [frame(i*40, 90 if i < 130 else 145) for i in range(175)]
    monkeypatch.setattr(pacing, "_frames", lambda *a, **kw: frames)
    monkeypatch.setattr(pacing, "_voices", lambda *a: [Span(5800, 6700)])
    assert pacing._lead(["a"], clock, cut, [0, 5130], []) == Span(0, 5200)
    monkeypatch.setattr(pacing, "_voices", lambda *a: [Span(900, 2400)])
    assert pacing._lead(["a"], clock, cut, [0, 5130], []) is None
    assert pacing._lead(["a"], clock, cut, [0, 7500], []) is None
    assert pacing._lead(["a"], clock, cut, [0, 2000, 5130], []) is None


def test_optional_spoken_start_requires_a_safe_cut_and_a_silent_lead(monkeypatch):
    clock = timeline()
    cut = Span(30000, 59000)
    frames = [frame(i*40, 90 if i < 95 else 145) for i in range(120)]
    candidate = SimpleNamespace(pick=SimpleNamespace(anchor_id="d"), events=["e"], core=Span(34000, 35800))
    evidence = SimpleNamespace(turns=[(candidate.core, "A", "first line")], shots=[30000, 30500, 33810])
    monkeypatch.setattr(pacing, "_frames", lambda *a, **kw: frames)
    monkeypatch.setattr(pacing, "_voices", lambda *a: [Span(3960, 5300)])
    args = ["a", "b"], clock, cut, candidate, evidence
    assert pacing.tighten(*args).spans == (cut,)
    assert pacing.tighten(*args, quick_start=True).spans == (Span(33800, 59000),)
    candidate.pick.anchor_id = "e"
    assert pacing.tighten(*args, quick_start=True).spans == (cut,)
    candidate.pick.anchor_id = "d"
    for runs in ([], [Span(3900, 5000)], [Span(0, 600), Span(4000, 5000)]):
        monkeypatch.setattr(pacing, "_voices", lambda *a: runs)
        assert pacing.tighten(*args, quick_start=True).spans == (cut,)


def test_vad_protects_a_missing_transcript_and_active_reaction(monkeypatch):
    clock = timeline()
    cut = Span(0, 53000)
    frames = [frame(i, 92) for i in range(27400, 30000, 40)]
    monkeypatch.setattr(pacing, "_frames", lambda *a, **kw: frames)
    monkeypatch.setattr(pacing, "_voices", lambda *a: [Span(29000, 29500)])
    assert not list(pacing._rests(["a", "b"], clock, cut, [], []))
    monkeypatch.setattr(pacing, "_voices", lambda *a: [])
    assert list(pacing._rests(["a", "b"], clock, cut, [], [])) == [Span(28400, 30000)]
    frames[-9] = frame(29640, 123)
    assert not list(pacing._rests(["a", "b"], clock, cut, [], []))


def test_edit_budget_and_anchor_protection():
    outer = Span(0, 30000)
    a, b, c, d = [Span(*pair) for pair in [(0, 5200), (11000, 12500), (16000, 18000), (23000, 26000)]]
    holds = [(x, "hold") for x in (b, c, d)]
    result = pacing._assemble(outer, [(a, "lead"), *holds], c, False, [])
    assert result.spans == (Span(5200, 30000),)
    result = pacing._assemble(outer, holds, c, False, [(b, "A", "must keep")])
    assert result.spans == (Span(0, 23000), Span(26000, 30000))
    assert result.duration == 27000
    assert "[23.0]" in result.instruction()
    assert pacing._assemble(outer, holds, b, True, []).removals[0].start_ms == c.start_ms
    assert len(pacing._assemble(outer, holds, outer, True, []).removals) == 2


@pytest.mark.parametrize("error", [OSError("read failed"), RuntimeError("VAD unavailable")])
def test_unavailable_optional_probe_keeps_the_input(monkeypatch, error):
    candidate = SimpleNamespace(pick=SimpleNamespace(anchor_id="d"), events=["e"], core=Span(300, 1000))
    evidence = SimpleNamespace(turns=[], shots=[])
    def missing(*args):
        raise error
    monkeypatch.setattr(pacing, "_lead", missing)
    outer = Span(0, 24000)
    assert pacing.tighten([], timeline(), outer, candidate, evidence) == pacing.Edit((outer,))


def test_score_uses_actual_playing_duration():
    clip = dict(start_ms=0, end_ms=50000, review=dict(opening=4, conflict=4, ending=4, requires_backstory=False))
    assert order_highlights([{**clip, "duration_ms": 45000}])[0]["quality_score"] == (
        order_highlights([clip])[0]["quality_score"] + 2)


def test_checkpoint_cannot_substitute_a_different_gap_of_the_same_length():
    review = dict(title="test", matches_event=True, missing_payoff=False, broken_speech=False,
                  misleading=False, missing_referent=False, abrupt_audio=False, requires_backstory=False,
                  opening=4, conflict=4, ending=5, comment="ok")
    edit = pacing.Edit((Span(0, 10000), Span(12000, 23000)), (pacing.Removal(10000, 12000, "hold"),))
    info = dict(title="test", event_ids=["e"], anchor_id="e", labels=[], review=review,
                first_episode=1, last_episode=2, **edit.metadata())
    assert Selected.model_validate(info).duration_ms == 21000
    info["spans"][0]["end_ms"] = 8000
    info["spans"][1]["start_ms"] = 10000
    with pytest.raises(ValidationError, match="removed intervals"):
        Selected.model_validate(info)


@pytest.mark.parametrize("pacing_enabled", [False, True])
def test_replay_never_reintroduces_omissions_from_an_already_edited_job(pacing_enabled):
    edited = pacing.Edit((Span(0, 9000), Span(11000, 17000)), (pacing.Removal(9000, 11000, "hold"),))
    report = {"stages": {"decision": {"data": {"highlights": [edited.metadata()]}}}}
    with pytest.raises(ValueError, match="continuous originals"):
        rerank(report, [], timeline(), pacing=pacing_enabled)
