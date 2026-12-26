"""Check conservative opening proposals on the real episode clock."""
from dataclasses import replace
import subprocess
from types import SimpleNamespace

import pytest

from clipper import cold_open
from clipper.edges import _Frame
from clipper.media import Span
from clipper.pacing import Edit, Removal
from clipper.timeline import Timeline, Track


def reveal(ms, width, *, right=False):
    """Foreground wall on one side, textured scene on the other."""
    row = bytes([68])*width
    pixels = []
    for i in range(32):
        scene = bytes([120 + (i % 2)*60])*(32-width)
        pixels.append(scene + row if right else row + scene)
    return _Frame(ms, b"".join(pixels))


@pytest.fixture
def sample(monkeypatch):
    track = Track(number=1, start=30000, end=90000, audio=True, width=256, height=384, origin=160)
    timeline = Timeline(tracks=[track], ends=[90000], subtitles=[], issues=[])
    candidate = SimpleNamespace(events=["event"], pick=SimpleNamespace(anchor_id="dialogue"),
                                core=Span(52000, 54000),
                                evidence="Two visitors walk toward the office until an employee intervenes.")
    evidence = SimpleNamespace(events={"event": Span(30027, 63000)}, shots=[30027, 34700], turns=[
        (Span(36360, 39000), "A", "Why did you come?"),
        (Span(39000, 43000), "B", "We need to talk.")])
    data = SimpleNamespace(
        timeline=timeline, candidate=candidate, evidence=evidence,
        edit=Edit((Span(30027, 63000),)),
        frames=[reveal(ms, max(0, 28-ms//140)) for ms in range(0, 4200, 40)],
        voices=[Span(1691, 1947), Span(6400, 7200)], preroll=[Span(6400, 7200)])
    monkeypatch.setattr(cold_open, "_frames", lambda *args, **kw: data.frames)
    monkeypatch.setattr(cold_open, "_voices",
                        lambda path, tr, start, end: list(data.voices if start else data.preroll))
    monkeypatch.setattr(cold_open, "_headroom", lambda *args: 1)
    return data


def propose(row):
    return cold_open.improve_opening(["source"], row.timeline, row.edit, row.candidate, row.evidence)


@pytest.mark.parametrize("right", [True, False])
def test_reveal_stops_on_first_track_before_even_a_short_voice(sample, right):
    sample.frames = [reveal(ms, max(0, 28-ms//140), right=right) for ms in range(0, 4200, 40)]
    proposal = propose(sample)
    assert proposal.spans == (Span(31440, 63000),)
    assert proposal.removals == (Removal(30027, 31440, "setup"),)
    assert proposal.attenuation_db == 1
    assert proposal.duration == sample.edit.duration-1413
    assert "opening shot" in proposal.instruction()
    assert sample.edit.spans == (Span(30027, 63000),)
    sample.edit = proposal
    assert propose(sample) is sample.edit


def test_preserve_internal_cuts_audio_margin_and_total_budget(sample):
    gap = Removal(41000, 46000, "hold")
    sample.edit = Edit((Span(30027, 41000), Span(46000, 63000)), (gap,), attenuation_db=3)
    changed = propose(sample)
    assert changed.removals == (Removal(30027, 31440, "setup"), gap)
    assert changed.spans == (Span(31440, 41000), Span(46000, 63000))
    assert changed.attenuation_db == 3
    sample.edit = Edit((Span(30027, 41000), Span(47000, 63000)), (Removal(41000, 47000, "hold"),))
    assert propose(sample) is sample.edit


def test_quiet_approach_retains_active_action_and_establishing_picture(sample):
    sample.frames = [reveal(ms, 0) for ms in range(0, 4200, 40)]
    sample.voices = sample.preroll
    assert propose(sample).spans == (Span(32800, 63000),)
    sample.frames[40] = _Frame(1600, bytes([205])*52 + bytes([96])*972)
    assert propose(sample) is sample.edit


def test_local_action_in_the_visible_strip_is_not_removed(sample):
    pixels = bytearray(sample.frames[20].pixels)
    for y in range(8, 13):
        pixels[y*32+27:y*32+32] = bytes([40])*5
    sample.frames[20] = _Frame(800, bytes(pixels))
    assert propose(sample) is sample.edit


@pytest.mark.parametrize("case", [
    "restored", "short", "lead", "core", "visual", "events", "scene_offset", "prior_turn",
    "abrupt", "flash", "gap", "opening_black", "no_frames", "no_voice", "earlier_preroll",
    "missing_audio", "crosses_episode", "speech_mismatch", "early_shot", "missing_first_line",
    "action", "walk_away", "activity_before_walk", "non_walk", "inconsistent_edge",
])
def test_ambiguous_early_action_or_weak_evidence_keeps_original(sample, case):
    c, e = sample.candidate, sample.evidence
    if case == "restored":
        sample.edit = replace(sample.edit, restored_ms=400)
    elif case == "short":
        sample.edit = Edit((Span(30027, 42000),))
    elif case == "lead":
        sample.edit = replace(sample.edit, removals=(Removal(29500, 30027, "lead"),))
    elif case == "core":
        c.core = Span(31000, 36000)
    elif case == "visual":
        c.pick.anchor_id = "event"
    elif case == "events":
        c.events.append("second")
    elif case == "scene_offset":
        e.events["event"] = Span(26000, 63000)
    elif case == "prior_turn":
        e.turns.insert(0, (Span(29000, 30500), "C", "Wait!"))
    elif case == "abrupt":
        sample.frames[13] = reveal(520, 14)
    elif case == "flash":
        sample.frames[16] = _Frame(640, bytes([220])*1024)
    elif case == "gap":
        del sample.frames[11:14]
    elif case == "opening_black":
        sample.frames[1] = _Frame(40, bytes(1024))
    elif case == "no_frames":
        sample.frames = []
    elif case == "no_voice":
        sample.voices.clear()
    elif case == "earlier_preroll":
        sample.preroll.insert(0, Span(0, 64))
    elif case == "missing_audio":
        sample.timeline.tracks[0].audio = False
    elif case == "crosses_episode":
        sample.timeline.tracks[0].end = 35000
        sample.timeline.tracks.append(Track(number=2, start=35000, end=90000, audio=True,
                                              width=256, height=384, origin=0))
        sample.timeline.ends = [35000, 90000]
    elif case == "speech_mismatch":
        sample.voices = [Span(5100, 5900)]
    elif case == "early_shot":
        e.shots.append(31600)
    elif case == "missing_first_line":
        e.turns.pop(0)
    elif case == "action":
        c.evidence = "The man walks toward a gun and picks it up."
    elif case == "walk_away":
        c.evidence = "She walks away after the dispute."
    elif case == "activity_before_walk":
        c.evidence = "C1 grabs the keys. She walks down the stairs."
    elif case == "non_walk":
        c.evidence = "A car stops at a red light."
    elif case == "inconsistent_edge":
        sample.frames[25] = reveal(1000, 27)
    assert propose(sample) is sample.edit


@pytest.mark.parametrize("probe", ["_voices", "_frames", "_headroom"])
def test_media_probe_failure_keeps_existing_edit(sample, monkeypatch, probe):
    def fail(*args, **kwargs):
        raise subprocess.TimeoutExpired("ffmpeg", 10)
    monkeypatch.setattr(cold_open, probe, fail)
    assert propose(sample) is sample.edit
