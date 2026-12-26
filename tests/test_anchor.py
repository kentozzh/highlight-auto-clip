"""Bound review evidence and reaction adjustments to the retained dialogue."""
from dataclasses import replace
import json
import subprocess
from types import SimpleNamespace

import pytest

from clipper import anchor
from clipper.edges import _Frame
from clipper.media import Span
from clipper.selection import Candidate, Pick
from clipper.timeline import Timeline, Track


def cue(a, b, text):
    return dict(start_ms=a, end_ms=b, text=text)


def shots(first=4800, second=5800):
    return [_Frame(t, bytes([65 if t < first else 155 if t < second else 100])*1024)
            for t in range(4100, 6800, 50)]


@pytest.fixture
def case(monkeypatch):
    tracks = [Track(number=n, start=a, end=b, audio=True, width=64, height=64, origin=n*80)
              for n, a, b in [(1, 0, 10000), (2, 10000, 70000)]]
    timeline = Timeline(tracks=tracks, ends=[10000, 70000], issues=[], subtitles=[
        cue(6500, 7300, "Unrelated setup"),
        cue(13140, 14000, "La licencia"), cue(14000, 14990, "ya venció")])
    core = Span(13000, 15000)
    pick = Pick(event_id="S1", anchor_id="D1", start_ms=9000, end_ms=15000)
    candidate = Candidate(pick, ["S1"], "A longer meeting with a later vote.", core,
                          Span(9000, 15000), Span(0, 70000))
    line = ["D1", 13000, 15000, "La licencia ya venció."]
    evidence = SimpleNamespace(events={"S1": Span(1000, 65000)}, lines={"D1": core},
                               catalog=[{"dialogue": [line]}])
    data = SimpleNamespace(clock=timeline, c=candidate, e=evidence, frames=shots(), voices=False)
    monkeypatch.setattr(anchor, "_frames", lambda *args, **kwargs: data.frames)
    monkeypatch.setattr(anchor, "speech_near_tail", lambda *args: data.voices)
    return data


def review(data, spans=None):
    return anchor.review_evidence(data.clock, data.c, data.e, spans or [data.c.span])


def extend(data):
    return anchor.complete_reaction(["first", "second"], data.clock, data.c, data.e)


def test_verified_caption_sequence_distinguishes_excerpt_from_full_scene(case):
    message = review(case, [Span(9000, 11000), Span(12800, 15000)])
    assert "selected exchange" in message and "missing decisive action" in message
    data = json.loads(message.splitlines()[-1])
    assert data["anchor"] == "La licencia ya venció."
    assert data["scene_notes"] == case.c.evidence
    case.e.events["S1"] = case.c.span
    assert "selected exchange" not in review(case)
    assert "La licencia ya venció." in review(case)


@pytest.mark.parametrize("risk", ["absent", "text", "early", "late", "partial_core", "cut_in_cue",
                                   "short", "long", "visual", "multiple", "missing_line"])
def test_untrusted_or_discontinuous_anchor_cannot_authorize_review_hint(case, risk):
    cues = case.clock.subtitles
    spans = [case.c.span]
    if risk == "absent":
        cues.clear()
    elif risk == "text":
        cues[2]["text"] = "no venció"
    elif risk == "early":
        cues[1]["start_ms"] = 12249
    elif risk == "late":
        cues[2]["end_ms"] = 15751
        spans = [Span(9000, 16000)]
    elif risk == "partial_core":
        spans = [Span(9000, 13750), Span(13800, 15000)]
    elif risk == "cut_in_cue":
        cues[1]["start_ms"] = 12850
        spans = [Span(13000, 15000)]
    elif risk in ("short", "long"):
        value = "Sí" if risk == "short" else "a"*401
        case.e.catalog[0]["dialogue"][0][-1] = value
        cues[:] = [cue(13000, 15000, value)]
    elif risk == "visual":
        case.c.pick.anchor_id = "S1"
    elif risk == "multiple":
        case.c.events.append("S2")
    elif risk == "missing_line":
        case.e.catalog.clear()
    assert review(case, spans) == ""


def test_cross_episode_clip_extends_last_track_only_and_keeps_anchor(case, monkeypatch):
    probes = []
    monkeypatch.setattr(anchor, "speech_near_tail", lambda *args: probes.append(args) or False)
    result = extend(case)
    assert result == replace(case.c, span=Span(9000, 15800))
    assert case.c.span.end_ms == 15000 and result.core == Span(13000, 15000)
    assert probes == [("second", 160, 5000, 5960)]


@pytest.mark.parametrize("risk", [
    "speech", "subtitle", "following_line", "episode", "bound", "silent_track", "missing_cue",
    "late_cut", "subtitle_ended", "flash", "short", "long", "gap", "dark", "no_return", "empty",
])
def test_reaction_never_steals_the_next_line_or_crosses_an_episode(case, risk):
    if risk == "speech":
        case.voices = True
    elif risk == "subtitle":
        case.clock.subtitles.append(cue(15959, 17000, "Next turn"))
    elif risk == "following_line":
        case.e.lines["D2"] = Span(15959, 17000)
    elif risk == "episode":
        case.clock.tracks[1].end = case.clock.ends[1] = 15700
    elif risk == "bound":
        case.c.bounds = Span(0, 15799)
    elif risk == "silent_track":
        case.clock.tracks[1].audio = False
    elif risk == "missing_cue":
        case.clock.subtitles.pop()
    elif risk == "late_cut":
        case.c.span = Span(9000, 15161)
    elif risk == "subtitle_ended":
        case.clock.subtitles[-1]["end_ms"] = 14839
    elif risk == "flash":
        case.frames = shots(first=4700)
    elif risk == "short":
        case.frames = shots(second=5350)
    elif risk == "long":
        case.frames = shots(second=6550)
    elif risk == "gap":
        case.frames = [f for f in case.frames if not 5150 <= f.ms <= 5350]
    elif risk == "dark":
        case.frames[23] = _Frame(5250, bytes(1024))
    elif risk == "no_return":
        case.frames = shots(second=8000)
    elif risk == "empty":
        case.frames = []
    assert extend(case) is case.c


def test_only_exact_later_captions_resolve_an_early_estimated_turn(case):
    case.e.lines["D2"] = Span(15200, 17700)
    case.e.catalog[0]["dialogue"].append(["D2", 15200, 17700, "¿Quién comprobó la licencia?"])
    case.clock.subtitles.extend([cue(16500, 17300, "¿Quién comprobó"),
                                 cue(17300, 18100, "la licencia?")])
    assert extend(case).span.end_ms == 15800
    case.voices = True
    assert extend(case) is case.c
    case.voices = False
    case.clock.subtitles[-1]["text"] = "el documento?"
    assert extend(case) is case.c


@pytest.mark.parametrize("probe", ["_frames", "speech_near_tail"])
def test_failed_probe_retains_original(case, monkeypatch, probe):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("ffmpeg", 1)
    monkeypatch.setattr(anchor, probe, timeout)
    assert extend(case) is case.c
