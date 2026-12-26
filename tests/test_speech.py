from array import array
from concurrent.futures import ThreadPoolExecutor
from threading import local
from types import SimpleNamespace

import pytest

from clipper import speech
from clipper.media import Span
from conftest import ffmpeg


def test_reuse_detector_only_within_worker_and_clear_audio_state(monkeypatch):
    class Detector:
        def __init__(self, rate):
            assert rate == 16000
            self.resets = 0

        def reset(self):
            self.resets += 1

    monkeypatch.setattr(speech, "_worker", local())
    monkeypatch.setattr(speech, "SileroVAD", Detector)
    detector = speech._detector()
    for offset in (0, 5000):
        assert speech._detector() is detector
        assert speech._speech(detector, b"", offset) == []
    assert detector.resets == 2
    with ThreadPoolExecutor(max_workers=1) as pool:
        other = pool.submit(speech._detector).result()
        assert other is not detector
        assert pool.submit(speech._detector).result() is other


def test_detect_bridges_consonants_but_ignores_isolated_noise():
    class Detector:
        def reset(self):
            self.scores = iter([0.1, 0.9, 0.1, 0.1, 0.95, 0.8, *([0.1] * 8), 0.92])

        def process(self, samples):
            assert len(samples) == 2048
            return next(self.scores)

    # Include a final partial frame and ensure a new, independent stream.
    audio = bytes(15 * 2048 - 1)
    detector = Detector()
    for offset in (0, 10_000):
        assert speech._speech(detector, audio, offset) == [Span(offset + 32, offset + 192)]


@pytest.mark.parametrize("opening, point, runs, expected", [
    # Cut through an utterance or carry a stray syllable of a neighbouring line.
    (True, 2000, [Span(1360, 2544)], 1200),
    (False, 2000, [Span(1200, 2320)], 2480),
    (False, 2000, [Span(176, 1584), Span(1936, 2800)], 1776),
    (False, 2000, [Span(176, 1360), Span(1776, 2736)], 2896),
    (True, 2000, [Span(256, 2080), Span(2480, 3000)], 2240),
    # No additional speech when padding a tight reply.
    (True, 2000, [Span(80, 1350), Span(1550, 2900)], 1450),
    # A long continuous voice is not a license to expand indefinitely.
    (True, 8000, [Span(1600, 14400)], 8000),
    (False, 8000, [Span(1600, 14400)], 8000),
])
def test_select_pause(opening, point, runs, expected):
    assert speech._adjust(point, opening, runs, 0 if opening else 20000) == expected


def test_refinement_uses_local_audio_in_first_picture_time_and_respects_bounds(monkeypatch):
    info = SimpleNamespace(video_start_ms=2500, duration_ms=3_600_000, has_audio=True)
    monkeypatch.setattr(speech, "fast_probe", lambda _: info)
    reads = []

    def audio(source, pts, length):
        reads.append((pts, length))
        return b""

    monkeypatch.setattr(speech, "_audio", audio)
    monkeypatch.setattr(speech, "_speech", lambda vad, data, offset: [Span(offset + 5900, offset + 7000)])
    source_span = Span(1_000_000, 1_020_000)
    limits = Span(999_700, 1_020_400)
    assert speech.refine_edges(None, source_span, limits) == limits
    assert reads == [(996100, 12800), (1016100, 12800)]


def test_silent_video_short_edits_and_loud_tones_do_not_move(marked_episode, rotated_vfr):
    for source in (marked_episode, rotated_vfr):
        for span in (Span(150, 200), Span(400, 1360)):
            assert speech.refine_edges(source, span, Span(0, 2100)) == span


def test_audio_seek_retains_initial_audio_delay(marked_episode, tmp_path):
    delayed = tmp_path / "delayed.mp4"
    ffmpeg("-i", str(marked_episode), "-itsoffset", "0.6", "-i", str(marked_episode),
           "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-output_ts_offset", "2.5", str(delayed))
    info = speech.fast_probe(delayed)
    samples = array("f", speech._audio(delayed, info.video_start_ms + 200, 800))
    assert len(samples) == 12800
    assert max(map(abs, samples[:5000])) < 0.001
    assert max(map(abs, samples[7000:])) > 0.1
