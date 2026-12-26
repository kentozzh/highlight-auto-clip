"""HEVC metadata must never authorize frame-ordinal cuts or seeking on its own."""
from fractions import Fraction
from types import SimpleNamespace
import subprocess

import pytest

from clipper import media


@pytest.mark.parametrize("case", [
    "hvc1", "hev1", "unrecognised", "not_mp4", "nonzero_drift", "bad_rate", "negative",
    "pts_gap", "variable", "truncated", "no_duration", "discard", "corrupt", "no_key", "unavailable",
])
def test_hevc_requires_a_verified_constant_clock(tmp_path, monkeypatch, case):
    source = tmp_path / "test.mp4"
    source.touch()
    fmt = {"format_name": "mov,mp4,m4a,3gp,3g2,mj2"}
    video = dict(codec_name="hevc", codec_tag_string="hvc1", width=720, height=1280, index=0,
                 time_base="1/15000", duration_ts=1500, start_pts=2100, nb_frames="3",
                 avg_frame_rate="30/1", r_frame_rate="30/1")
    # Packet order is decode order. Presentation order is 2100, 2600, 3100.
    packets = [dict(pts=t, duration=500, flags="K_" if t == 2100 else "__") for t in [2100, 3100, 2600]]
    if case == "hev1":
        video["codec_tag_string"] = "hev1"
    elif case == "unrecognised":
        video["codec_tag_string"] = "misc"
    elif case == "not_mp4":
        fmt["format_name"] = "matroska"
    elif case == "nonzero_drift":
        video["duration_ts"] += 1
    elif case == "bad_rate":
        video["avg_frame_rate"] = "30000/1001"
    elif case == "negative":
        video["start_pts"] = -1
    elif case == "pts_gap":
        packets[1]["pts"] += 1
    elif case == "variable":
        packets[0]["duration"] += 1
        packets[2]["pts"] += 1
        packets[2]["duration"] -= 1
    elif case == "truncated":
        packets.pop()
    elif case == "no_duration":
        del packets[1]["duration"]
    elif case in {"discard", "corrupt"}:
        packets[1]["flags"] = "D_" if case == "discard" else "C_"
    elif case == "no_key":
        packets[0]["flags"] = "__"

    def probe(path, *args):
        assert "-show_packets" in args
        if case == "unavailable":
            raise ValueError("packet table unavailable")
        return {"packets": packets}

    monkeypatch.setattr(media, "_probe", probe)
    monkeypatch.setattr(media, "_streams", lambda _: (video, None, fmt))
    sentinel = object()
    monkeypatch.setattr(media, "_timeline", lambda _: SimpleNamespace(info=sentinel))
    info = media.fast_probe(source)
    if case in {"hvc1", "hev1"}:
        assert (info.duration_ms, info.video_start_ms, info.frame_pts_ms) == (100, 140, ())
    else:
        assert info is sentinel
    assert media._packet_index(source, video, None, fmt) is None


@pytest.mark.parametrize("tag", ["hvc1", "hev1"])
def test_hevc_metadata_matches_decoded_b_frames_without_enabling_seek(tmp_path, tag, monkeypatch):
    source = tmp_path / "bframes.mp4"
    # Tiny generated fixture, limited to one encoder worker.
    encoders = subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"])
    if b"libx265" not in encoders:
        pytest.skip("HEVC encoder unavailable")
    media._run("ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
               "testsrc2=size=96x96:rate=30:duration=1", "-vf", "setpts=PTS+5",
               "-c:v", "libx265", "-x265-params", "pools=none:frame-threads=1:bframes=4",
               "-tag:v", tag, "-video_track_timescale", "15000", str(source))
    called = []
    original = media._probe

    def observe(path, *args):
        called.append(args)
        return original(path, *args)

    monkeypatch.setattr(media, "_probe", observe)
    info = media.fast_probe(source)
    assert not info.frame_pts_ms
    assert any("-show_packets" in args for args in called)
    assert not any("-show_frames" in args for args in called)
    clock = media._read_timeline(source)
    assert any("-show_frames" in args for args in called)
    assert not clock.seekable
    assert clock.frames == tuple(Fraction(i, 30) for i in range(30))
    assert info.video_start_ms == clock.info.video_start_ms > 0
    assert info.duration_ms == clock.info.duration_ms == 1000
