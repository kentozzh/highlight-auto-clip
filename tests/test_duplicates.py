"""A repeated sentence must be the same sound AND pictures before it can be cut."""
import subprocess
from array import array

import pytest

from clipper import duplicates
from clipper.edges import _Frame
from clipper.media import Span, fast_probe
from clipper.timeline import Timeline, Track
from conftest import ffmpeg


_TEXT = "Please open the door right now!"
_LINES = [(Span(5000, 7600), "W0-C1", _TEXT),
          (Span(9000, 11600), "W0-C1", "Please open the door right now.")]
_CUT = Span(0, 15000)
_CORE = Span(1200, 2500)
_GAP = Span(8300, 12300)


def timeline(origin=0, audio=True):
    track = Track(number=1, start=0, end=16000, width=64, height=48, audio=audio, origin=origin)
    return Timeline(tracks=[track], ends=[16000], issues=[], subtitles=[])


@pytest.mark.parametrize("second,cut,core", [
    ((_LINES[1][0], "W10000-C1", _TEXT), _CUT, _CORE),
    ((_LINES[1][0], "W0-C1", "Please shut the door right now."), _CUT, _CORE),
    ((Span(7900, 10500), "W0-C1", _TEXT), _CUT, _CORE),
    ((Span(9000, 10500), "W0-C1", _TEXT), _CUT, _CORE),
    (_LINES[1], _CUT, Span(11400, 12600)),
    (_LINES[1], Span(0, 12300), _CORE),
    (_LINES[1], Span(5000, 15000), _CORE),
])
def test_text_timing_and_protected_ranges_gate_all_media_reads(monkeypatch, second, cut, core):
    monkeypatch.setattr(duplicates, "_audio", lambda *a: pytest.fail("Unexpected decode"))
    assert duplicates.duplicate_gap(["source"], timeline(), cut, core, [_LINES[0], second]) is None


def test_no_probe_for_emphasis_overlapping_dialogue_or_no_audio(monkeypatch):
    monkeypatch.setattr(duplicates, "_audio", lambda *a: pytest.fail("Unexpected decode"))
    short = [(span, speaker, "No! No!") for span, speaker, _ in _LINES]
    more = [*_LINES, (Span(12200, 12700), "C3", "I refuse.")]
    for lines in ([], short, more):
        assert duplicates.duplicate_gap(["source"], timeline(), _CUT, _CORE, lines) is None
    assert duplicates.duplicate_gap(["source"], timeline(audio=False), _CUT, _CORE, _LINES) is None


@pytest.mark.parametrize("change", ["none", "voice", "reaction", "talking_at_join", "music_only", "static"])
def test_both_signals_and_safe_pauses_are_required(monkeypatch, change):
    def audio(source, start, length):
        samples = array("f", [0.2, -0.2]) * (length * 8)
        if change == "voice":
            # Identical amplitude envelope, different audio waveform.
            for i in range(16 * 5000, 16 * 5400):
                samples[i] *= -1
        return samples.tobytes()

    def pictures(*args, **kwargs):
        result = []
        for i in range(200):
            level = 100 if change == "static" else 60 + i % 100
            if change == "reaction" and i == 155:
                level = 210
            result.append(_Frame(4300 + i * 40, bytes([level]) * 1024))
        return result

    runs = [] if change == "music_only" else [Span(5000, 7600), Span(9000, 11600)]
    if change == "talking_at_join":
        runs.append(Span(12200, 12500))
    monkeypatch.setattr(duplicates, "_audio", audio)
    monkeypatch.setattr(duplicates, "_speech", lambda *args: runs)
    monkeypatch.setattr(duplicates, "_frames", pictures)
    result = duplicates.duplicate_gap(["source"], timeline(), _CUT, _CORE, _LINES)
    assert result == (_GAP if change == "none" else None)


def test_real_replayed_speech_and_motion_with_nonzero_source_pts(tmp_path):
    if b" flite " not in subprocess.check_output(["ffmpeg", "-v", "error", "-filters"]):
        pytest.skip("FFmpeg lacks the optional flite speech fixture")
    source = tmp_path / "repeat.mp4"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=192x144:r=25:d=4,loop=loop=3:size=100",
           "-f", "lavfi", "-i", f"flite=text='{_TEXT}':voice=slt,aresample=16000,adelay=1000,"
           "apad,atrim=end_sample=64000,aloop=loop=3:size=64000",
           "-c:v", "libx264", "-crf", "0", "-c:a", "alac", "-output_ts_offset", "2.5", str(source))
    info = fast_probe(source)
    assert info.video_start_ms == 2500
    assert duplicates.duplicate_gap([source], timeline(info.video_start_ms), _CUT, _CORE, _LINES) == _GAP
