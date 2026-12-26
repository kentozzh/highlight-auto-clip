"""The voice check may confirm a cut through new dialogue, never just a loud ending."""
from array import array
from subprocess import TimeoutExpired

import pytest

from clipper import end_audio
from clipper.timeline import Timeline, Track


class Detector:
    def __init__(self, changes):
        self.changes = changes
        self.resets = 0

    def reset(self):
        self.resets += 1
        self.index = -100 if self.resets == 1 else -180

    def process(self, frame):
        assert len(frame) == 2048
        i = self.index
        self.index += 1
        return self.changes.get((self.resets, i), .95)


def samples():
    return array("f", [.05]) * (6080 * 16)


def timeline():
    return Timeline(ends=[8000, 16000], issues=[], subtitles=[], tracks=[
        Track(number=1, start=0, end=8000, origin=0, audio=True, width=64, height=64),
        Track(number=2, start=8000, end=16000, origin=50, audio=True, width=64, height=64),
    ])


def test_shared_grid_and_short_consonant_dip(monkeypatch):
    scores = {(n, i): .3 for n in (1, 2) for i in range(-2, 3)}
    vad = Detector(scores)
    monkeypatch.setattr(end_audio, "_detector", lambda: vad)
    calls = []

    def audio(source, start, duration):
        calls.append((source, start, duration))
        return samples().tobytes()

    monkeypatch.setattr(end_audio, "_audio", audio)
    assert end_audio.speech_continues(["one", "two"], timeline(), 14000)
    assert calls == [("two", 290, 6080)]
    assert vad.resets == 2 and vad.index == 10


@pytest.mark.parametrize("changes", [
    {(1, 0): float("nan")}, {(2, -1): 1.01}, {(2, 2): .01},
    {(1, j): .4 for j in range(-3, 0)}, {(2, j): .4 for j in range(4)},
    {(2, j): .1 for j in range(4, 10)}, {(1, j): .1 for j in range(-10, -4)},
    {(1, j): .01 for j in range(-10, 10)},
])
def test_one_disagreeing_context_or_one_sided_speech_keeps_review(monkeypatch, changes):
    monkeypatch.setattr(end_audio, "_detector", lambda: Detector(changes))
    assert not end_audio._continuous_voice(samples().tobytes())


def test_invalid_input_or_silent_gap_overrides_vad(monkeypatch):
    monkeypatch.setattr(end_audio, "_detector", lambda: Detector({}))
    raw = samples()
    assert not end_audio._continuous_voice(raw.tobytes()[:-4])
    raw[0] = float("nan")
    assert not end_audio._continuous_voice(raw.tobytes())
    raw = samples()
    raw[5760*16:5760*16+512] = array("f", [0.0]) * 512
    assert not end_audio._continuous_voice(raw.tobytes())


def test_never_borrow_context_from_another_episode_or_use_probe_failures(monkeypatch):
    calls = []

    def timeout(*args):
        calls.append(args)
        raise TimeoutExpired("ffmpeg", 1)

    monkeypatch.setattr(end_audio, "_audio", timeout)
    tl = timeline()
    tl.tracks[0].audio = False
    for end in (6000, 8000, 13759, 15681, 17000):
        assert not end_audio.speech_continues(["one", "two"], tl, end)
    assert not end_audio.speech_continues(["one"], tl, 14000)
    assert not calls
    assert not end_audio.speech_continues(["one", "two"], tl, 14000)
    assert len(calls) == 1
