import json
import subprocess
from array import array
from fractions import Fraction

import pytest

from clipper import timeline
from clipper.media import Span, export, probe
from conftest import HEIGHT, LEVELS, RATE, WIDTH, ffmpeg


def streams(path):
    return json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path),
    ]))["streams"]


def audio(path):
    return array("h", ffmpeg("-i", str(path), "-map", "0:a", "-ac", "1", "-ar", str(RATE),
                            "-f", "s16le", "-"))


@pytest.mark.parametrize("spans", [[Span(200, 1200)], [Span(300, 1200), Span(2200, 3000)]])
def test_optional_peak_reserve_keeps_video_timing_and_reduces_audio(marked_episode, tmp_path, spans):
    sources = [marked_episode, marked_episode]
    clock = timeline.index_sources(sources)
    a = timeline.render_edit(sources, clock, spans, tmp_path / "original.mp4")
    b = timeline.render_edit(sources, clock, spans, tmp_path / "quieter.mp4", attenuation_db=2)
    assert probe(a).frame_pts_ms == probe(b).frame_pts_ms
    before, after = audio(a), audio(b)
    assert len(before) == len(after)
    assert (sum(v*v for v in after)/sum(v*v for v in before))**.5 == pytest.approx(10**(-2/20), abs=.03)


@pytest.mark.parametrize("variant", ["highlight", "prefixed"])
def test_cross_episode_non_frame_aligned_cut_and_delayed_audio(marked_episode, tmp_path, variant):
    delayed = tmp_path / "offset.mp4"
    ffmpeg("-i", str(marked_episode), "-itsoffset", "0.2", "-i", str(marked_episode),
           "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-output_ts_offset", "2.5", str(delayed))
    sources = [marked_episode, delayed]
    clock = timeline.index_sources(sources)
    assert clock.tracks[1].origin == 2500
    path = timeline.render(sources, clock, Span(1435, 2825), tmp_path / "out.mp4", variant=variant)
    expected = [0, 165, 265, 365, 465, 565] + list(range(665, 1366, 100))
    if variant == "prefixed":
        expected.extend(range(1390, 3490, 100))
    assert probe(path).frame_pts_ms == tuple(expected)
    length = 3.49 if variant == "prefixed" else 1.39
    video, sound = streams(path)
    assert float(video["duration"]) == pytest.approx(length, abs=0.001)
    assert float(sound["duration"]) == pytest.approx(length, abs=0.001)
    samples = audio(path)
    join = 665 * RATE // 1000
    assert max(abs(v) for v in samples[join + 480:join + 4800]) < 100
    # The delayed second episode starts with a 200 Hz tone, after silence.
    window = samples[join + 11 * RATE // 50:join + 14 * RATE // 50]
    assert sum(a <= 0 < b for a, b in zip(window, window[1:])) == pytest.approx(12, abs=1)


def test_rotated_vfr_and_silent_episode_preserve_join(rotated_vfr, marked_episode, tmp_path):
    sources = [rotated_vfr, marked_episode]
    clock = timeline.index_sources(sources)
    first = probe(rotated_vfr)
    join = first.duration_ms - 480
    path = timeline.render(sources, clock, Span(480, first.duration_ms + 485), tmp_path / "out.mp4")
    info = probe(path)
    assert (info.width, info.height) == (HEIGHT, WIDTH)
    assert info.frame_pts_ms[:3] == (0, 120, 320)
    assert info.frame_pts_ms[-5:] == tuple(join + 100 * i for i in range(5))
    assert info.duration_ms == join + 485
    samples = audio(path)
    assert max(abs(value) for value in samples[:(join - 10) * 48]) < 100
    assert max(abs(value) for value in samples[(join + 50) * 48:]) > 1000


@pytest.mark.parametrize("tail_ms", [160, 60])
def test_long_gop_preserves_silent_picture_tail_before_join(marked_episode, tmp_path, tail_ms):
    # The preceding keyframe can be much further back than the input preroll.
    # A limit measured from that keyframe used to drop the first episode's tail.
    source = tmp_path / "single-gop.mp4"
    ffmpeg("-stream_loop", "3", "-i", str(marked_episode), "-vf", "fps=25,setpts=PTS+4",
           "-fps_mode", "passthrough", "-c:v", "libx264", "-g", "500", "-sc_threshold", "0",
           "-af", "atrim=end=8", "-c:a", "aac", str(source))
    sources = [source, source]
    clock = timeline.index_sources(sources)
    join = clock.ends[0]
    path = timeline.render(sources, clock, Span(join - tail_ms, join + 840), tmp_path / "joined.mp4")
    # The last 60 ms of a 25 fps track contain one picture, held exactly
    # until the splice. The source soundtrack has already ended at that point.
    prefix = (0,) if tail_ms == 60 else (0, 40, 80, 120)
    assert probe(path).frame_pts_ms == prefix + tuple(range(tail_ms, tail_ms + 840, 40))
    length = (tail_ms + 840) / 1000
    assert [float(s["duration"]) for s in streams(path)] == pytest.approx([length, length], abs=0.001)
    samples = audio(path)
    assert max(abs(v) for v in samples[:(tail_ms - 10) * 48]) < 100
    assert max(abs(v) for v in samples[(tail_ms + 10) * 48:(tail_ms + 110) * 48]) > 1000


def test_local_seek_with_nonzero_pts_and_compact_proxy(marked_episode, tmp_path, monkeypatch):
    long_source = tmp_path / "long.mp4"
    ffmpeg("-stream_loop", "5", "-i", str(marked_episode), "-vf", "fps=25,setpts=PTS+4",
           "-fps_mode", "passthrough", "-c:v", "libx264", "-bf", "3", "-g", "500", "-sc_threshold", "0",
           "-c:a", "aac", "-output_ts_offset", "2.5", str(long_source))
    sources = [long_source, marked_episode]
    clock = timeline.index_sources(sources)
    assert clock.tracks[0].origin == 2660
    calls = []
    run = timeline._run

    def capture(program, *args):
        if "-filter_complex" in args:
            calls.append(args)
        return run(program, *args)

    monkeypatch.setattr(timeline, "_run", capture)
    boundary = clock.ends[0]
    path = timeline.render(sources, clock, Span(boundary - 1067, boundary + 321), tmp_path / "out.mp4")
    info = probe(path)
    assert info.duration_ms == 1388
    assert info.frame_pts_ms[-4:] == (1067, 1167, 1267, 1367)
    assert float(calls[0][calls[0].index("-ss") + 1]) > 10
    assert float(calls[0][calls[0].index("-t") + 1]) < 3.1
    assert calls[0].index("-ss") < calls[0].index("-i")
    reference = export(long_source, [Span(boundary - 1067, boundary)], "highlight",
                       tmp_path / "reference.mp4", prefer_nvenc=False)
    actual, expected = audio(path), audio(reference)
    for start in range(50, 850, 80):
        def tone(samples):
            region = samples[start * 48:(start + 50) * 48]
            return sum(a <= 0 < b for a, b in zip(region, region[1:]))

        assert tone(actual) == pytest.approx(tone(expected), abs=2)

    region = Span(3100, boundary + 1200)
    proxy = timeline.render(sources, clock, region, tmp_path / "proxy.mp4", proxy=True)
    video, sound = streams(proxy)
    assert float(Fraction(video["avg_frame_rate"])) == pytest.approx(6, abs=0.001)
    assert int(sound["channels"]) == 1
    assert abs(float(video["duration"]) * 1000 - (region.end_ms - region.start_ms)) <= 167
    assert abs(float(sound["duration"]) * 1000 - (region.end_ms - region.start_ms)) <= 25


def test_failed_cross_episode_check_does_not_publish(marked_episode, tmp_path, monkeypatch):
    sources = [marked_episode, marked_episode]
    clock = timeline.index_sources(sources)
    dest = tmp_path / "existing.mp4"
    dest.write_bytes(b"previous")

    def reject(*args, **kwargs):
        raise ValueError("Invalid frame count")

    monkeypatch.setattr(timeline, "_verify_export", reject)
    with pytest.raises(ValueError, match="frame count"):
        timeline.render(sources, clock, Span(1600, 2550), dest)
    assert dest.read_bytes() == b"previous"


def test_unreadable_episode_splits_windows_and_blocks_crossing(marked_episode, tmp_path):
    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"invalid")
    clock = timeline.index_sources([marked_episode, broken, marked_episode])
    assert len(clock.issues) == 1
    assert clock.ends == [2100, 2100, 4200]
    assert list(clock.windows(5000)) == [Span(0, 2100), Span(2100, 4200)]
    with pytest.raises(ValueError, match="缺失"):
        clock.pieces(Span(2000, 2300))
    with pytest.raises(ValueError, match="缺失"):
        timeline.render_edit([marked_episode, broken, marked_episode], clock,
                             [Span(200, 400), Span(2300, 2500)], tmp_path / "bad.mp4")


@pytest.mark.parametrize("variant", ["highlight", "prefixed"])
def test_same_episode_jump_cut_preserves_frames_and_fades_only_the_join(marked_episode, tmp_path, variant):
    sources = [marked_episode]
    clock = timeline.index_sources(sources)
    spans = [Span(135, 575), Span(1235, 1765)]
    path = timeline.render_edit(sources, clock, spans, tmp_path / "edited.mp4", variant=variant)
    expected_times = [0, 165, 265, 365, 440, 605, 705, 805, 905]
    ids = [2, 3, 4, 5, 13, 14, 15, 16, 17]
    if variant == "prefixed":
        expected_times.extend(range(970, 3070, 100))
        ids.extend(range(len(LEVELS)))
    assert probe(path).frame_pts_ms == tuple(expected_times)
    raw = ffmpeg("-i", str(path), "-map", "0:v:0", "-pix_fmt", "rgb24",
                 "-fps_mode", "passthrough", "-f", "rawvideo", "-")
    assert [min(range(len(LEVELS)), key=lambda n: abs(LEVELS[n] - value))
            for value in raw[::WIDTH * HEIGHT * 3]] == ids
    duration = 3.07 if variant == "prefixed" else 0.97
    assert [float(s["duration"]) for s in streams(path)] == pytest.approx([duration] * 2, abs=0.001)
    samples = audio(path)

    def peak(a, b):
        return max(abs(v) for v in samples[a * 48:b * 48])

    assert peak(439, 441) < 0.4 * min(peak(415, 425), peak(455, 465))
    assert peak(0, 2) > 5000 and peak(968, 970) > 5000


@pytest.mark.parametrize("variant", ["highlight", "prefixed"])
def test_multicut_uses_first_selected_episode_and_mixed_audio(marked_episode, tmp_path, variant):
    long = tmp_path / "offset.mp4"
    ffmpeg("-stream_loop", "3", "-i", str(marked_episode), "-vf", "fps=25,setpts=PTS+4",
           "-fps_mode", "passthrough", "-c:v", "libx264", "-g", "500", "-sc_threshold", "0",
           "-c:a", "aac", "-output_ts_offset", "2.5", str(long))
    silent = tmp_path / "silent.mp4"
    ffmpeg("-i", str(marked_episode), "-an", "-c:v", "copy", str(silent))
    sources = [marked_episode, long, silent, marked_episode]
    clock = timeline.index_sources(sources)
    start, join, fourth = clock.ends[:3]
    assert clock.tracks[1].origin == 2660
    spans = [Span(start + 4333, start + 4600), Span(join - 160, join + 500),
             Span(fourth + 145, fourth + 545)]
    path = timeline.render_edit(sources, clock, spans, tmp_path / "mixed.mp4", variant=variant)
    expected = [0, 67, 107, 147, 187, 227, 267, 307, 347, 387, 427, 527, 627, 727, 827,
                927, 1082, 1182, 1282]
    duration = 1327
    if variant == "prefixed":
        expected.extend(duration + v for v in probe(long).frame_pts_ms)
        duration += join - start
    assert probe(path).frame_pts_ms == tuple(expected)
    assert [float(s["duration"]) for s in streams(path)] == pytest.approx([duration / 1000] * 2, abs=0.001)
    samples = audio(path)
    assert max(abs(v) for v in samples[460 * 48:890 * 48]) < 100
    assert max(abs(v) for v in samples[950 * 48:1150 * 48]) > 1000


def test_silent_vfr_edit_preserves_missing_audio(rotated_vfr, tmp_path):
    sources = [rotated_vfr]
    clock = timeline.index_sources(sources)
    path = timeline.render_edit(sources, clock, [Span(150, 350), Span(480, 750)], tmp_path / "out.mp4")
    info = probe(path)
    assert not info.has_audio and info.duration_ms == 470
    assert info.frame_pts_ms == (0, 150, 200, 320)


def test_edit_requires_monotonic_intervals_and_an_unbroken_clock(marked_episode, tmp_path):
    sources = [marked_episode, marked_episode]
    clock = timeline.index_sources(sources)
    dest = tmp_path / "out.mp4"
    for invalid in ([], [Span(300, 300)], [Span(200, 400), Span(100, 250)],
                    [Span(0, 500), Span(490, 600)], [Span(0, 500), Span(3500, 4500)]):
        with pytest.raises(ValueError):
            timeline.render_edit(sources, clock, invalid, dest)
    clock.tracks[1].start += 25
    with pytest.raises(ValueError, match="缺失"):
        timeline.render_edit(sources, clock, [Span(500, 900), Span(2200, 2300)], dest)
    assert not dest.exists()
