import subprocess

import pytest

from clipper import edges, speech
from clipper.media import Span
from clipper.timeline import index_sources
from conftest import ffmpeg


@pytest.fixture(scope="module")
def scenes(tmp_path_factory):
    path = tmp_path_factory.mktemp("tail") / "scenes.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=c=gray:s=64x48:r=25:d=11",
           "-vf", "drawbox=c=white:t=fill:enable='between(n,125,224)',"
                  "drawbox=c=black:t=fill:enable='between(n,225,249)'",
           "-c:v", "libx264", "-g", "300", "-sc_threshold", "0", "-output_ts_offset", "2.5",
           str(path))
    return path, index_sources([path, path])


@pytest.mark.parametrize("overrun", [13, 73, 113])
def test_remove_short_new_shot_from_nonzero_pts_source(scenes, overrun):
    path, clock = scenes
    start = clock.ends[0]
    cut = Span(start + 100, start + 5000 + overrun)
    result = edges.refine_tail([path, path], clock, cut, Span(start + 2500, start + 4800))
    assert result == Span(cut.start_ms, start + 5000)


def test_long_black_hold_and_next_shot_require_visual_anchor(scenes):
    path, clock = scenes
    cut = Span(500, 10113)
    # The coarse scene ends after three pictures of the next scene. A spoken
    # line ending there, in contrast, must never be truncated.
    assert edges.refine_tail([path], clock, cut, cut, visual_anchor=True) == Span(500, 9000)
    assert edges.refine_tail([path], clock, cut, cut) == cut
    assert edges.refine_tail([path], clock, cut, Span(9100, 9900), visual_anchor=True) == cut


def test_protected_spoken_ending_can_hold_picture_but_never_shorten_audio(scenes, monkeypatch):
    path, clock = scenes
    clock = clock.model_copy(deep=True)
    clock.tracks[0].audio = True
    monkeypatch.setattr(edges, "speech_near_tail", lambda *args: True)
    hold = []
    cut = Span(50, 5120)
    assert edges.refine_tail([path], clock, cut, cut, guarded_hold=hold) == cut
    assert hold == [120]
    for visual, end in [(True, 5120), (False, 5121), (False, 10100)]:
        hold = []
        cut = Span(50, end)
        assert edges.refine_tail([path], clock, cut, cut, visual_anchor=visual, guarded_hold=hold) == cut
        assert not hold


@pytest.mark.parametrize("end", [5000, 5200, 9120, 10000])
def test_no_leak_or_natural_terminal_black_is_unchanged(scenes, end):
    path, clock = scenes
    cut = Span(0, end)
    assert edges.refine_tail([path], clock, cut, Span(1500, 1800)) == cut


@pytest.fixture(scope="module")
def fading_scene(tmp_path_factory):
    path = tmp_path_factory.mktemp("tail-fade") / "transition.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=c=white:s=64x48:r=25:d=6",
           "-vf", "fade=out:start_frame=88:nb_frames=12,"
                  "drawbox=c=gray:t=fill:enable='gte(n,115)'",
           "-c:v", "libx264", "-g", "180", "-sc_threshold", "0", "-output_ts_offset", "2.5",
           str(path))
    return path, index_sources([path, path])


def test_keep_every_fading_picture_but_omit_verified_black_hold(fading_scene):
    path, clock = fading_scene
    start = clock.ends[0]
    cut = Span(start, start + 4120)
    sources = [path, path]
    assert edges.refine_tail(sources, clock, cut, cut, visual_anchor=True) == Span(start, start + 4000)
    assert edges.refine_tail(sources, clock, cut, cut, visual_anchor=True, trim_black=False) == cut
    assert edges.refine_tail(sources, clock, cut, cut) == cut  # A spoken anchor is strict.


def test_black_hold_trim_respects_tail_speech(fading_scene, monkeypatch):
    path, clock = fading_scene
    clock = clock.model_copy(deep=True)
    clock.tracks[0].audio = True
    cut = Span(0, 4120)
    monkeypatch.setattr(edges, "speech_near_tail", lambda *args: True)
    assert edges.refine_tail([path], clock, cut, cut, visual_anchor=True) == cut


def test_leave_ambiguous_dark_endings_alone():
    def check(levels, end=4120):
        frames = [edges._Frame(3760 + i * 40, bytes([v]) * 1024) for i, v in enumerate(levels)]
        return edges._proposal(frames, end)

    fade = [80, 80, 70, 50, 35, 15]
    hold, next_shot = [0] * 15, [70] * 5
    assert check(fade + hold) is None  # Fade at the end of the episode.
    assert check(fade + [1] * 15 + next_shot) is None  # Near-black, still picture information.
    assert check(fade + [0] * 6 + next_shot) is None  # Brief dip to black.
    assert check(fade + hold + [70, 0, 0, 0]) is None  # No verified return after a flash.
    assert check(fade + hold + next_shot, end=4240) is None  # Intentional pause.
    assert check(fade + hold + next_shot) == (4000, 4600)


def test_vad_blocks_changes_during_tail_speech(scenes, monkeypatch):
    path, clock = scenes
    clock = clock.model_copy(deep=True)
    clock.tracks[0].audio = True
    cut = Span(0, 5050)
    monkeypatch.setattr(speech, "_audio", lambda _, origin, duration: bytes(64 * duration))
    monkeypatch.setattr(speech, "_speech", lambda *args: [Span(4300, 4900)])
    assert edges.refine_tail([path], clock, cut, Span(0, 4000)) == cut
    monkeypatch.setattr(speech, "_speech", lambda *args: [])
    assert edges.refine_tail([path], clock, cut, Span(0, 4000)) == Span(0, 5000)


def test_flash_and_unconfirmed_timestamps_are_ignored(scenes, monkeypatch):
    frames = [edges._Frame(i * 40, bytes([220 if i == 10 else 60]) * 1024) for i in range(15)]
    assert edges._proposal(frames, 440) is None
    assert edges._proposal([], 440) is None
    path, clock = scenes
    cut = Span(0, 5050)

    def timeout(*args):
        raise subprocess.TimeoutExpired("ffmpeg", 30)

    monkeypatch.setattr(edges, "_frames", timeout)
    with pytest.raises(subprocess.TimeoutExpired):
        edges.refine_tail([path], clock, cut, Span(0, 4000))
