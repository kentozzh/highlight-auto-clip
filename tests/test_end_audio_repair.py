"""The audio-only repair requires an unambiguous gap under both VAD contexts."""
from array import array
from subprocess import TimeoutExpired

import pytest

from clipper import end_audio
from clipper.media import Span
from clipper.timeline import Track, Timeline


class Detector:
    def __init__(self, changes=None, speech=True):
        self.context = 0
        self.changes = changes or {}
        self.speech = speech

    def reset(self):
        self.context += 1
        self.offset = -3200 if self.context == 1 else -5760

    def process(self, frame):
        assert len(frame) == 2048
        t = self.offset
        self.offset += 32
        if (self.context, t) in self.changes:
            return self.changes[self.context, t]
        if self.speech and -1300 <= t < -640:
            return .97
        return .27 if t == -384 else .05


def _samples(level=.2):
    return array("f", [level]) * (6560 * 16)


@pytest.mark.parametrize("silence", [0, 8, 48, 80])
def test_sustained_music_gets_time_to_decay_even_at_packet_end(tmp_path, monkeypatch, silence):
    path = tmp_path / "audio.mp4"
    path.touch()
    tl = Timeline(ends=[8000], issues=[], subtitles=[], tracks=[
        Track(number=1, start=0, end=8000, origin=0, audio=True, width=64, height=48)])
    raw = _samples()
    raw[(5760-silence)*16:] = array("f", [0]) * ((800+silence)*16)
    monkeypatch.setattr(end_audio, "_audio", lambda p, start, length:
                        raw[(start-2240)*16:(start-2240+length)*16].tobytes())
    monkeypatch.setattr(end_audio, "_detector", lambda: Detector({(1, -384): .05, (2, -384): .05},
                                                                speech=False))
    assert end_audio.preview_fade_ms([path], tl, [Span(0, 8000)]) == 640
    # A cached waveform decision must not override a transcribed last line.
    turns = [(Span(5699, 7699), "A", "Do you like it?")]
    assert end_audio.preview_fade_ms([path], tl, [Span(0, 8000)], turns=turns) <= 144
    assert end_audio.preview_fade_ms([path], tl, [Span(0, 8000)], turns=[]) == 640
    tl.subtitles.append({"start_ms": 7000, "end_ms": 7500, "text": "last word"})
    assert end_audio.preview_fade_ms([path], tl, [Span(0, 8000)]) <= 144


def test_long_release_requires_clear_voice_margin_in_both_contexts(monkeypatch):
    raw = _samples()
    def measure(at=None, level=.9):
        changes = {(1, -384): .05, (2, -384): .05}
        if at is not None:
            changes[2, at] = level
        monkeypatch.setattr(end_audio, "_detector", lambda: Detector(changes, speech=False))
        return end_audio._bed_release(raw.tobytes())
    assert measure(-736) == 480
    assert measure(-544) == 320
    assert measure(-448, .2) == 0
    assert measure(64) == 0
    assert measure(-160, float("nan")) == 0
    raw[(5760-320)*16:5760*16] = array("f", [.01]) * (320*16)
    assert measure() == 0
    raw = _samples(.001)
    raw[(5760-70)*16:5760*16] = array("f", [.4]) * (70*16)
    assert measure() == 0


def test_uncertain_low_confidence_tail_is_rechecked_on_the_same_clock(monkeypatch):
    raw = _samples().tobytes()
    monkeypatch.setattr(end_audio, "_detector", Detector)
    assert end_audio._measure(raw[(5760-3200)*64:(5760+96)*64]) == 0
    vad = Detector()
    monkeypatch.setattr(end_audio, "_detector", lambda: vad)
    assert end_audio._repair_measure(raw) == 144
    assert vad.context == 2


def test_preview_uses_one_decode_and_honors_last_caption(monkeypatch, tmp_path):
    src = tmp_path / "audio.mp4"
    src.write_bytes(b"sample")
    tl = Timeline(ends=[9000], issues=[], subtitles=[], tracks=[
        Track(number=1, start=0, end=9000, origin=120, audio=True, width=64, height=48)])
    calls = []

    def decode(path, start, length):
        calls.append((start, length))
        return _samples().tobytes()[:length*64]

    monkeypatch.setattr(end_audio, "_detector", Detector)
    monkeypatch.setattr(end_audio, "_audio", decode)
    spans = [Span(0, 8000)]
    assert end_audio.preview_fade_ms([src], tl, spans) == 144
    assert end_audio.preview_fade_ms([src], tl, spans) == 144
    assert calls == [(2360, 6560)]
    tl.subtitles.append({"start_ms": 7750, "end_ms": 8050, "text": "wait"})
    assert end_audio.preview_fade_ms([src], tl, spans) == 0
    assert end_audio.repair_fade_ms([src], tl, spans) == 0
    assert calls == [(2360, 6560)]


@pytest.mark.parametrize("change", [
    {(1, -384): .05}, {(2, -384): .38}, {(2, -160): .16},
    {(2, -64): .71}, {(1, -512): .82}, {(2, 480): .7},
    {(1, 32): .21}, {(2, 64): float("nan")},
])
def test_single_uncertain_syllable_or_context_disagreement_vetoes_repair(monkeypatch, change):
    monkeypatch.setattr(end_audio, "_detector", lambda: Detector(change))
    assert end_audio._repair_measure(_samples().tobytes()) == 0


def test_no_previous_speech_quiet_tails_fades_and_sharp_attacks_stay_untouched(monkeypatch):
    monkeypatch.setattr(end_audio, "_detector", lambda: Detector(speech=False))
    assert not end_audio._repair_measure(_samples().tobytes())
    monkeypatch.setattr(end_audio, "_detector", Detector)
    assert not end_audio._repair_measure(_samples(.05).tobytes())
    assert not end_audio._repair_measure(_samples().tobytes()[:-4])
    for ms, level in ((40, .07), (100, .8)):
        raw = _samples()
        raw[(5760-ms)*16:5760*16] = array("f", [level]) * (ms*16)
        assert not end_audio._repair_measure(raw.tobytes())


def test_repair_needs_real_context_and_preserves_original_on_probe_failure(monkeypatch):
    tl = Timeline(ends=[9000], issues=[], subtitles=[], tracks=[
        Track(number=1, start=0, end=9000, origin=120, audio=True, width=64, height=48)])
    calls = []

    def audio(*args):
        calls.append(args)
        return _samples().tobytes()

    monkeypatch.setattr(end_audio, "_audio", audio)
    monkeypatch.setattr(end_audio, "_detector", Detector)
    assert not end_audio.repair_fade_ms(["source"], tl, [Span(0, 8700)])
    assert not end_audio.repair_fade_ms(["source"], tl, [Span(0, 5000)])
    assert not calls
    assert end_audio.repair_fade_ms(["source"], tl, [Span(0, 8000)]) == 144
    assert calls == [("source", 2360, 6560)]

    def timeout(*args):
        raise TimeoutExpired("ffmpeg", 3)

    monkeypatch.setattr(end_audio, "_audio", timeout)
    assert not end_audio.repair_fade_ms(["source"], tl, [Span(0, 8000)])
