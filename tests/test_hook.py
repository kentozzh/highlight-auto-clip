"""Only an established approach can lose part of its continuous opening shot."""
from dataclasses import replace
import subprocess
from types import SimpleNamespace

import pytest

from clipper import hook
from clipper.edges import _Frame
from clipper.media import Span
from clipper.pacing import Edit, Removal
from clipper.timeline import Timeline, Track


@pytest.fixture
def row(monkeypatch):
    track = Track(number=2, start=20000, end=70000, origin=46, audio=True, width=64, height=128)
    timeline = Timeline(tracks=[track], ends=[20000, 70000], issues=[], subtitles=[])
    opening = Span(22610, 23700)
    reply = Span(24600, 28000)
    candidate = SimpleNamespace(events=["e"], pick=SimpleNamespace(anchor_id="d"),
                                evidence="Two women approach a stall. The visitors walk in together.",
                                core=reply)
    evidence = SimpleNamespace(events={"e": Span(19960, 38000)}, shots={19960, 22610, 24000},
                               turns=[(opening, "W0-A", "Here again?"), (reply, "W0-B", "We have a deal.")])
    data = SimpleNamespace(timeline=timeline, candidate=candidate, evidence=evidence,
                           edit=Edit((Span(20000, 41000),), attenuation_db=2, tail_hold_ms=80),
                           frames=[_Frame(i, bytes([80+i//80 if i < 2600 else 165])*1024)
                                   for i in range(0, 3300, 40)],
                           voices=[Span(2880, 3640)], shifted=[Span(2896, 3656)])

    def frames(source, origin, shot, **kw):
        assert (source, origin, shot) == ("second", 46, 2610)
        return data.frames

    monkeypatch.setattr(hook, "_frames", frames)
    monkeypatch.setattr(hook, "_voices", lambda src, tr, lo, hi: data.shifted if lo else data.voices)
    return data


def propose(row):
    return hook.tighten_approach(["first", "second"], row.timeline, row.edit, row.candidate, row.evidence)


def test_retain_approach_and_complete_exchange_on_episode_clock(row):
    edit = propose(row)
    assert edit.removals == (Removal(20000, 21720, "setup"),)
    assert edit.spans == (Span(21720, 41000),)
    assert edit.render_options() == row.edit.render_options()
    assert row.candidate.core.start_ms - edit.spans[0].start_ms == 2880
    assert edit.original_start().spans[0].start_ms == 21720
    assert row.edit.spans[0].start_ms == 20000
    row.edit = edit
    assert propose(row) is edit


def test_preserve_interior_and_shared_budget(row):
    row.edit = Edit((Span(20000, 30000), Span(33000, 41000)), (Removal(30000, 33000, "hold"),))
    edit = propose(row)
    assert edit.spans == (Span(21200, 30000), Span(33000, 41000))
    assert edit.removals[1:] == row.edit.removals
    row.edit = Edit((Span(20000, 30000), Span(33500, 41000)), (Removal(30000, 33500, "hold"),))
    assert propose(row) is row.edit


@pytest.mark.parametrize("text", [
    "The group approaches a doctor. He looks surprised.",
    "She reacts then approaches. Two visitors walk in together.",
    "He approaches the group. A man holding a knife walks in.",
    "They walk away. A group walks in together.",
    "The visitors walk in together.",
    "A caption appears. They walk in together.",
])
def test_insufficient_or_active_walk_evidence(row, text):
    row.candidate.evidence = text
    assert propose(row) is row.edit


@pytest.mark.parametrize("why", [
    "preexisting", "restored", "short", "anchor", "wrong_reply", "multiple", "late", "same_speaker",
    "other_window", "episode", "no_audio", "subtitle", "missing_line", "missing_shot", "prior_shot",
    "missing_cut", "local_action", "black", "gap", "early_voice", "other_alignment", "late_voice", "silent",
])
def test_ambiguous_or_protected_entrances_do_not_change(row, why):
    e = row.evidence
    if why == "preexisting":
        row.edit = replace(row.edit, removals=(Removal(19000, 20000, "lead"),))
    elif why == "restored":
        row.edit = replace(row.edit, restored_ms=600)
    elif why == "short":
        row.edit = Edit((Span(20000, 32000),))
    elif why == "anchor":
        row.candidate.pick.anchor_id = "e"
    elif why == "wrong_reply":
        row.candidate.core = Span(23500, 25000)
    elif why == "multiple":
        row.candidate.events.append("other")
    elif why == "late":
        e.events["e"] = Span(18000, 34000)
    elif why in ("same_speaker", "other_window"):
        e.turns[1] = (e.turns[1][0], "W0-A" if why == "same_speaker" else "W1-B", e.turns[1][2])
    elif why == "episode":
        row.timeline.tracks[0].end = 25000
        row.timeline.tracks.append(Track(number=3, start=25000, end=70000, origin=0,
                                        audio=True, width=64, height=128))
    elif why == "no_audio":
        row.timeline.tracks[0].audio = False
    elif why == "subtitle":
        row.timeline.subtitles.append(dict(start_ms=20200, end_ms=21500, text="Wait!"))
    elif why == "missing_line":
        e.turns.pop()
    elif why == "missing_shot":
        e.shots.clear()
    elif why == "prior_shot":
        e.shots.add(21800)
    elif why == "missing_cut":
        row.frames = row.frames[:65]
    elif why == "local_action":
        row.frames[24] = _Frame(960, bytes([210])*20 + bytes([92])*1004)
    elif why == "black":
        row.frames[12] = _Frame(480, bytes(1024))
    elif why == "gap":
        del row.frames[12:16]
    elif why == "early_voice":
        row.voices.insert(0, Span(600, 810))
    elif why == "other_alignment":
        row.shifted.insert(0, Span(1340, 1436))
    elif why == "late_voice":
        row.voices = [Span(3390, 3640)]
    elif why == "silent":
        row.voices.clear()
    assert propose(row) is row.edit


@pytest.mark.parametrize("probe", ["_frames", "_voices"])
def test_probe_failure_preserves_original(row, monkeypatch, probe):
    def fail(*args, **kwargs):
        raise subprocess.TimeoutExpired("ffmpeg", 1)
    monkeypatch.setattr(hook, probe, fail)
    assert propose(row) is row.edit
