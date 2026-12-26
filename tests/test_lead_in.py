from types import SimpleNamespace

import pytest

from clipper import lead_in
from clipper.edges import _Frame
from clipper.media import Span
from clipper.pacing import Edit, Removal
from clipper.timeline import Timeline, Track


def scene(kind="same_turn"):
    track = Track(number=1, start=0, end=60000, audio=True, width=64, height=48, origin=160)
    timeline = Timeline(tracks=[track], ends=[track.end], issues=[], subtitles=[])
    candidate = SimpleNamespace(events=["event"], pick=SimpleNamespace(anchor_id="line"),
                                bounds=Span(0, track.end), evidence="She asks about Lina: What did you say?")
    boundary = 12000 if kind == "same_turn" else 10000
    calls = [(Span(9600, 13000), "p1", "Call Lina. She will explain.")]
    if kind != "same_turn":
        calls = [(Span(7000, 10000), "p1", "I demand that Lina leave."),
                 (Span(11000, 12000), "p2", "What did you say?")]
    prior = ["prior", 3000, boundary, "They want Lina to leave", "Shouting"]
    evidence = SimpleNamespace(events={"event": Span(boundary, 32500)}, turns=calls,
                               catalog=[dict(events=[prior], offset_ms=0), dict(events=[], offset_ms=10000)],
                               shots={6800, 10000})
    edit = Edit((Span(10000, 21000), Span(22000, 32000)), (Removal(21000, 22000, "hold"),))
    return (["source"], timeline, edit, candidate, evidence)


def probes(monkeypatch, kind="same_turn", *, voice=True, hard=True):
    start = 9000 if kind == "same_turn" else 7200
    runs = [Span(start, 9750), Span(10600, 12300)]
    if not voice:
        runs = [Span(start-800, 12400)]
    frames = [_Frame(ms, bytes([80 if hard and ms < 6800 else 150])*1024) for ms in range(6200, 10200, 40)]
    monkeypatch.setattr(lead_in, "_voices", lambda *a: runs)
    monkeypatch.setattr(lead_in, "_headroom", lambda *a: 2)
    monkeypatch.setattr(lead_in, "_frames", lambda *a, **kw: frames)


@pytest.mark.parametrize("kind,delta", [("same_turn", 1200), ("previous_request", 3200)])
def test_restore_only_the_lead_and_keep_interior_and_tail(monkeypatch, kind, delta):
    args = scene(kind)
    probes(monkeypatch, kind)
    edit = lead_in.restore_lead(*args)
    assert edit.restored_reason == kind and edit.restored_ms == delta
    assert edit.duration == args[2].duration + delta and edit.original_start() == args[2]
    assert edit.spans[0] == Span(10000-delta, 21000)
    assert edit.metadata()["restored_ms"] == delta
    assert edit.metadata()["attenuation_db"] == 2 and edit.original_start().attenuation_db == 0
    assert str((11000+delta)/1000) in edit.instruction()


@pytest.mark.parametrize("reason", ["no_name", "no_cut", "missing_speech_gap", "crosses_request",
                                     "not_window", "not_question", "no_audio", "probe_error", "outside"])
def test_uncertain_prior_question_does_not_extend(monkeypatch, reason):
    args = scene("previous_request")
    _, tl, original, candidate, evidence = args
    probes(monkeypatch, "previous_request", voice=reason != "missing_speech_gap", hard=reason != "no_cut")
    if reason == "no_name":
        candidate.evidence = "She asks about Alice: What did you say?"
    if reason == "not_window":
        evidence.catalog.pop()
    if reason == "crosses_request":
        evidence.turns.insert(0, (Span(6100, 6900), "p3", "A different line."))
    if reason == "not_question":
        evidence.turns[-1] = (Span(11000, 12000), "p2", "Okay.")
    if reason == "no_audio":
        tl.tracks[0].audio = False
    if reason == "outside":
        candidate.bounds = Span(7600, 36000)
    if reason == "probe_error":
        def fail(*args):
            raise OSError("unreadable")
        monkeypatch.setattr(lead_in, "_voices", fail)
    assert lead_in.restore_lead(*args) is original


def test_same_turn_rejects_a_scene_change(monkeypatch):
    args = scene()
    probes(monkeypatch)
    frames = [_Frame(t, bytes([80 if t < 9100 else 180])*1024) for t in range(8300, 10100, 40)]
    monkeypatch.setattr(lead_in, "_frames", lambda *a, **kw: frames)
    assert lead_in.restore_lead(*args) is args[2]


def test_never_undo_a_removed_previous_scene():
    sources, tl, _, c, e = scene()
    edit = Edit((Span(10000, 32000),), (Removal(7000, 10000, "previous_scene"),))
    assert lead_in.restore_lead(sources, tl, edit, c, e) is edit


@pytest.mark.parametrize("peaks,expected", [
    (("-7.6", "-1.0"), 0), (("-0.3", "0.6"), 2), (("-inf", "-inf"), 0)
])
def test_headroom_checks_each_kept_segment(monkeypatch, peaks, expected):
    src, tl, edit, _, _ = scene()
    readings = iter(peaks)

    def probe(cmd, **kwargs):
        assert "-copyts" in cmd and "ebur128" in cmd[cmd.index("-af")+1]
        return SimpleNamespace(stderr=f"Peak: {next(readings)} dBFS".encode())

    monkeypatch.setattr(lead_in.subprocess, "run", probe)
    assert lead_in._headroom(src, tl, edit.spans) == expected
    assert not list(readings)


def test_unknown_peak_preserves_original_start(monkeypatch):
    args = scene()
    probes(monkeypatch)
    def fail(*args):
        raise ValueError("no measurement")
    monkeypatch.setattr(lead_in, "_headroom", fail)
    assert lead_in.restore_lead(*args) is args[2]
