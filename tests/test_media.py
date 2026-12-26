import json
import subprocess
from array import array
from dataclasses import replace
from pathlib import Path

import pytest

from clipper import media
from clipper.media import Span, export, fast_probe, probe
from conftest import HEIGHT, LEVELS, RATE, WIDTH, ffmpeg


def inspect(path: Path, *args: str) -> dict:
    return json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", *args, "-of", "json", str(path)]
    ))


def decoded_ids(path: Path) -> list[int]:
    pixels = ffmpeg(
        "-i", str(path), "-map", "0:v:0", "-pix_fmt", "rgb24",
        "-fps_mode", "passthrough", "-f", "rawvideo", "-",
    )
    return [
        min(range(len(LEVELS)), key=lambda frame: abs(LEVELS[frame] - level))
        for level in pixels[:: WIDTH * HEIGHT * 3]
    ]


def frame_times(path: Path) -> list[float]:
    frames = inspect(path, "-select_streams", "v:0", "-show_frames")["frames"]
    return [float(frame["best_effort_timestamp_time"]) * 1000 for frame in frames]


def expected_ids(path: Path, spans: list[Span]) -> list[int]:
    times = frame_times(path)
    return [
        frame for frame, time in zip(decoded_ids(path), times)
        if any(span.start_ms <= time - times[0] < span.end_ms for span in spans)
    ]


@pytest.mark.parametrize("variant", ["highlight", "prefixed"])
def test_export_exact_frames_and_audio(marked_episode, tmp_path, variant):
    keep = [Span(400, 800), Span(1200, 1600)]
    out = export(marked_episode, keep, variant, tmp_path / "out.mp4")
    expected = expected_ids(marked_episode, keep)
    if variant == "prefixed":
        expected += decoded_ids(marked_episode)
    assert decoded_ids(out) == expected

    audio = array("h")
    audio.frombytes(ffmpeg("-i", str(out), "-map", "0:a:0", "-f", "s16le", "-"))
    for index, (frame, timestamp) in enumerate(zip(expected, frame_times(out), strict=True)):
        assert abs(timestamp - index * 100) <= 100
        center = round((timestamp + 50) * RATE / 1000)
        window = audio[center - RATE // 50:center + RATE // 50]
        crossings = sum(a <= 0 < b for a, b in zip(window, window[1:]))
        assert abs(crossings * 25 - (200 + frame * 50)) <= 25
    streams = inspect(out, "-show_streams")["streams"]
    assert [stream["codec_name"] for stream in streams] == ["h264", "aac"]
    assert abs(float(streams[0]["duration"]) - float(streams[1]["duration"])) <= 0.1


def test_probe_and_export_rotated_offset_variable_rate_without_audio(rotated_vfr, tmp_path):
    info = probe(rotated_vfr)
    assert info.video_start_ms == 2500
    assert info.rotation == 90
    assert not info.has_audio
    assert tuple(info.frame_pts_ms[:4]) == (0, 200, 300, 500)
    keep = [Span(150, 350), Span(480, 750)]
    out = export(rotated_vfr, keep, "prefixed", tmp_path / "silent.mp4")
    assert decoded_ids(out) == expected_ids(rotated_vfr, keep) + decoded_ids(rotated_vfr)
    assert frame_times(out)[:5] == [0, 150, 200, 320, 470]
    streams = inspect(out, "-show_streams")["streams"]
    assert [stream["codec_type"] for stream in streams] == ["video"]
    assert (streams[0]["width"], streams[0]["height"]) == (HEIGHT, WIDTH)
    assert streams[0]["sample_aspect_ratio"] == "1:2"


@pytest.mark.parametrize("spans", [
    [], [Span(-1, 100)], [Span(100, 100)], [Span(200, 100)],
    [Span(0, 300), Span(200, 400)], [Span(400, 500), Span(0, 100)],
    [Span(0, 9999)], [Span(1, 2)],
])
def test_invalid_spans_leave_no_output(marked_episode, tmp_path, spans):
    output = tmp_path / "out.mp4"
    with pytest.raises(ValueError):
        export(marked_episode, spans, "highlight", output)
    assert not output.exists()



def test_partial_frame_end_sets_precise_video_duration(marked_episode, tmp_path):
    out = export(marked_episode, [Span(400, 725)], "highlight", tmp_path / "out.mp4")
    streams = inspect(out, "-show_streams")["streams"]
    assert float(streams[0]["duration"]) == pytest.approx(0.325, abs=0.001)


def test_delayed_audio_stays_aligned_to_the_first_video_frame(marked_episode, tmp_path):
    delayed = tmp_path / "offset.mp4"
    ffmpeg(
        "-i", str(marked_episode), "-itsoffset", "0.2", "-i", str(marked_episode),
        "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
        "-output_ts_offset", "2.5", str(delayed),
    )
    out = export(delayed, [Span(0, 400)], "highlight", tmp_path / "out.mp4")
    audio = array("h")
    audio.frombytes(ffmpeg("-i", str(out), "-map", "0:a:0", "-f", "s16le", "-"))
    assert max(abs(value) for value in audio[:RATE // 10]) < 100
    window = audio[11 * RATE // 50:14 * RATE // 50]
    crossings = sum(a <= 0 < b for a, b in zip(window, window[1:]))
    assert crossings == pytest.approx(12, abs=1)


def test_export_retries_without_nvenc(marked_episode, tmp_path, monkeypatch):
    attempted = []
    run = media._run

    def without_nvenc(program, *args):
        if "-c:v" in args:
            codec = args[args.index("-c:v") + 1]
            attempted.append(codec)
            if codec == "h264_nvenc":
                raise ValueError("ffmpeg: Unknown encoder 'h264_nvenc'")
        return run(program, *args)

    monkeypatch.setattr(media, "_run", without_nvenc)
    out = export(marked_episode, [Span(400, 800)], "highlight", tmp_path / "fallback.mp4")
    assert attempted == ["h264_nvenc", "libx264"]
    assert decoded_ids(out) == [4, 5, 6, 7]


def test_fast_probe_and_packet_cache_invalidate_on_replacement(marked_episode, tmp_path, monkeypatch):
    source = tmp_path / "source.mp4"
    source.write_bytes(marked_episode.read_bytes())
    calls = []
    run = media._run

    def record(program, *args):
        calls.append(args)
        return run(program, *args)

    monkeypatch.setattr(media, "_run", record)
    summary = fast_probe(source)
    assert (summary.duration_ms, summary.width, summary.height) == (2100, WIDTH, HEIGHT)
    assert summary.has_audio and not summary.frame_pts_ms
    assert len(calls) == 1
    assert probe(source).frame_pts_ms == tuple(range(0, 2100, 100))
    assert probe(source).frame_pts_ms == tuple(range(0, 2100, 100))
    assert sum("-show_packets" in args for args in calls) == 1
    assert all("-show_frames" not in args for args in calls)
    replacement = tmp_path / "replaced.mp4"
    ffmpeg("-i", str(marked_episode), "-t", "1", "-an", "-c:v", "libx264", str(replacement))
    replacement.replace(source)
    assert not fast_probe(source).has_audio
    assert probe(source).frame_pts_ms == tuple(range(0, 1000, 100))


def test_bounded_seeks_match_full_decode_with_leading_audio(marked_episode, tmp_path, monkeypatch):
    source = tmp_path / "early-audio.mp4"
    ffmpeg("-stream_loop", "3", "-i", str(marked_episode), "-vf", "fps=25,setpts=PTS+4",
           "-fps_mode", "passthrough", "-c:v", "libx264", "-bf", "3", "-g", "25",
           "-c:a", "aac", str(source))
    timeline = media._read_timeline(source)
    assert timeline.info.video_start_ms == 160
    assert timeline.info.audio_start_ms == 0
    assert timeline.seekable
    calls = []
    run = media._run

    def capture(program, *args):
        if "-filter_complex" in args:
            calls.append(args)
        return run(program, *args)

    monkeypatch.setattr(media, "_run", capture)
    keep, tail = [Span(6225, 6983)], Span(2640, 3457)
    result = export(source, keep, "prefixed", tmp_path / "fast.mp4", tail=tail, prefer_nvenc=False)
    assert calls[0].count("-ss") == calls[0].count("-t") == 2
    assert float(calls[0][calls[0].index("-t") + 1]) < 3
    monkeypatch.setattr(media, "_read_timeline", lambda _: replace(timeline, seekable=False))
    reference = export(source, keep, "prefixed", tmp_path / "ref.mp4", tail=tail, prefer_nvenc=False)
    assert decoded_ids(result) == decoded_ids(reference)
    assert frame_times(result) == frame_times(reference)

    def audio(path):
        return array("h", ffmpeg("-i", str(path), "-map", "0:a", "-f", "s16le", "-"))

    actual, expected = audio(result), audio(reference)
    assert len(actual) == len(expected)
    # AAC can round differently, but each tone must remain at the same time.
    assert sum(abs(a - b) for a, b in zip(actual, expected)) / len(actual) < 200


def test_failed_verification_preserves_previous_output(marked_episode, tmp_path, monkeypatch):
    output = tmp_path / "published.mp4"
    output.write_bytes(b"previous")
    read = media._probe

    def truncated(path, *args):
        result = read(path, *args)
        if path.name.startswith(".export-"):
            result["streams"][0]["nb_frames"] = "1"
        return result

    monkeypatch.setattr(media, "_probe", truncated)
    with pytest.raises(ValueError, match="frame count"):
        export(marked_episode, [Span(100, 600)], "highlight", output, prefer_nvenc=False)
    assert output.read_bytes() == b"previous"
    assert not list(tmp_path.glob(".export-*"))


def test_subprocess_timeout_is_configurable(monkeypatch):
    monkeypatch.setenv("CLIPPER_MEDIA_TIMEOUT_SECONDS", "0.5")

    def timeout(command, *, capture_output, timeout):
        assert timeout == 0.5 and capture_output
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(media.subprocess, "run", timeout)
    with pytest.raises(subprocess.TimeoutExpired):
        media._run("ffprobe", "-show_streams", "input.mp4")
