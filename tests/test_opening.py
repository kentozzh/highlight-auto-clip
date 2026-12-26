import json
from types import SimpleNamespace

import pytest

from clipper import opening
from clipper.media import Span
from conftest import ffmpeg


def record(shots=(), lines=()):
    return SimpleNamespace(shots=set(shots), turns=[(Span(a, b), "speaker", "text") for a, b in lines])


def test_map_first_three_seconds_to_edited_playback_and_skip_removed_dialogue():
    evidence = record([0, 4200, 5700], [(4200, 4550), (5800, 6000)])
    data = opening.assess_opening((Span(2000, 3300), Span(5600, 10000)), evidence)
    assert data["speech_wait_ms"] == 1500 and data["speech_source"] == "dialogue"
    assert data["first_shot_ms"] == 1300 and data["first_shot_source"] == "edit"
    assert data["black_head_ms"] is None and data["low_motion"] is None
    assert data["speech_ms"] is data["motion_ms"] is data["first_motion_ms"] is None
    assert not data["risks"]
    assert json.loads(json.dumps(data)) == data


@pytest.mark.parametrize("start,shot,line,wait", [
    # Actual third-round timings. Account for proxy drift at E33, dialogue
    # already in progress, and a visual hook before the first spoken line.
    (1130320, 1130333, (1131000, 1135000), 680),
    (1869352, 1869400, (1869000, 1872000), 0),
    (924833, 928000, (928000, 931000), None),
])
def test_round_three_first_shots_are_capped_and_visual_openings_are_safe(start, shot, line, wait):
    data = opening.assess_opening([Span(start, start + 15000)], record([shot], [line]))
    assert data["first_shot_ms"] == 3000
    assert data["speech_wait_ms"] == wait
    assert data["risks"] == []


def test_precomputed_observations_do_not_trigger_another_decode(monkeypatch):
    monkeypatch.setattr(opening, "_probe", lambda *a: pytest.fail("unnecessary probe"))
    data = opening.assess_opening([Span(3000, 4800)], record([3200], [(3000, 4500)]),
                                  preview="ready.mp4", voice_runs=[], black_head_ms=240)
    assert data["window_ms"] == 1800 and data["first_shot_ms"] == 200
    assert data["speech_wait_ms"] is None and data["speech_source"] == "vad"
    assert data["speech_ms"] == 0 and data["motion_ms"] is None
    assert data["black_source"] == "qa" and data["risks"] == ["开场有连续黑场"]


def test_unreadable_preview_falls_back_to_estimates(monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("missing file")

    monkeypatch.setattr(opening, "_probe", fail)
    data = opening.assess_opening([Span(0, 3400)], record(lines=[(2100, 3400)]), preview="missing")
    assert data["speech_wait_ms"] == 2100 and data["speech_source"] == "dialogue"
    assert data["first_shot_ms"] is None and data["black_source"] == "unavailable"
    assert not data["risks"]


@pytest.mark.parametrize("quiet,wait,warning", [
    (True, 2200, True), (True, None, True), (True, 320, False),
    (False, None, False), (False, 2300, False), (None, None, False),
])
def test_late_speech_is_only_a_risk_when_the_picture_is_quiet(monkeypatch, quiet, wait, warning):
    calls = []

    def fake_probe(path, window, sound, *, cues):
        calls.append((window, sound))
        return 0, quiet, bytes(64 * window)

    monkeypatch.setattr(opening, "_probe", fake_probe)
    monkeypatch.setattr(opening, "_detector", lambda: object())
    monkeypatch.setattr(opening, "_speech",
                        lambda *a: [Span(3050, 3200)] if wait is None else [Span(wait, 2900)])
    data = opening.assess_opening([Span(2000, 60000)], record([2000], [(2000, 6000)]), preview="clip")
    assert calls == [(3000, True)]
    assert data["speech_wait_ms"] == wait and data["speech_source"] == "vad"
    assert bool(data["risks"]) is warning


def test_preview_measures_black_head_on_silent_video(tmp_path):
    path = tmp_path / "black.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=black:s=64x48:r=25:d=0.4", "-f", "lavfi", "-i",
           "color=white:s=64x48:r=25:d=1.6", "-filter_complex", "[0][1]concat=n=2:v=1:a=0",
           "-an", "-c:v", "libx264", str(path))
    data = opening.assess_opening([Span(0, 2000)], record(), preview=path)
    assert data["speech_source"] == "no_audio"
    assert data["speech_ms"] == 0 and data["motion_ms"] == 0
    assert data["black_head_ms"] == 400 and data["black_source"] == "preview"
    assert data["risks"] == ["开场有连续黑场"]


def test_preview_decode_yields_synchronized_audio_and_picture_metadata(marked_episode):
    black, quiet, audio = opening._probe(marked_episode, 1600, True)
    assert black == 0 and quiet is False
    assert 1600 * 64 <= len(audio) < 2000 * 64


def test_opening_vad_coverage_excludes_context_and_counts_each_ms_once():
    runs = [Span(1800, 3400), Span(120, 560), Span(400, 600), Span(3200, 3600)]
    data = opening.assess_opening([Span(1200, 5400)], record(), voice_runs=runs)
    assert data["speech_wait_ms"] == 120 and data["speech_ms"] == 1680


@pytest.mark.parametrize("step", [20, 40])
def test_persistent_motion_and_short_opening_cut_are_separate_cues(step):
    times = list(range(0, 3240, step))
    changes = [35 if t == 80 else (step / 40 if 400 < t <= 2200 else .05) for t in times]
    cues = opening._movement(times, changes, 3000)
    assert cues["early_cut_ms"] == 80 and cues["first_motion_ms"] == 400
    assert cues["motion_ms"] == 1800 and not cues["still_lead"]
    assert not opening._movement([0, 1500, 2980], [0, 0, 0], 3000)


def test_a_brief_reaction_protects_an_otherwise_still_prefix():
    times = list(range(0, 3200, 40))
    changes = [.7 if 600 < t <= 800 else .01 for t in times]
    cues = opening._movement(times, changes, 3000)
    assert cues["motion_ms"] == 200 and not cues["still_lead"]


def test_still_lead_detected_even_when_action_starts_before_three_seconds(tmp_path):
    path = tmp_path / "hold.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=gray:s=128x96:r=25:d=2", "-f", "lavfi", "-i",
           "testsrc2=s=128x96:r=25:d=1.5", "-filter_complex", "[0][1]concat=n=2:v=1:a=0",
           "-an", "-c:v", "libx264", str(path))
    spans = [Span(0, 3500)]
    data = opening.assess_opening(spans, record([2000]), preview=path)
    assert data["low_motion"] is False and data["first_motion_ms"] >= 1960
    assert 0 < data["motion_ms"] <= 1040
    assert data["risks"] == ["前1.8秒画面近乎静止，未检测到人声"]
    voiced = opening.assess_opening(spans, record([2000]), preview=path, voice_runs=[Span(128, 2100)])
    assert voiced["speech_ms"] == 1972 and not voiced["risks"]


def test_silent_action_opening_does_not_require_a_line_or_a_catalog_cut(tmp_path):
    path = tmp_path / "action.mp4"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=128x96:r=25:d=3.5", "-an", "-c:v", "libx264", str(path))
    data = opening.assess_opening([Span(0, 3500)], record(), preview=path)
    assert data["first_motion_ms"] == 0 and data["motion_ms"] > 1800
    assert data["speech_ms"] == 0 and not data["risks"]
