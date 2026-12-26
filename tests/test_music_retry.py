"""A music retry may finish earlier, but never before the original ending."""
from array import array
from types import SimpleNamespace

import pytest

from clipper import end_audio
from clipper.media import Span
from clipper.timeline import Track, Timeline


@pytest.fixture
def bed(monkeypatch):
    tl = Timeline(ends=[10500], issues=[], subtitles=[], tracks=[
        Track(number=1, start=0, end=10500, origin=120, audio=True, width=64, height=48)])
    ev = SimpleNamespace(turns=[], shots=set())
    state = SimpleNamespace(timeline=tl, evidence=ev, dip=.04, veto=0, calls=[])

    class Detector:
        context = 0

        def reset(self):
            self.context += 1
            self.index = 0

        def process(self, frame):
            assert len(frame) == 2048
            self.index += 1
            if state.veto == self.context and self.index == (100 if self.context == 1 else 180):
                return .2
            return .01

    def audio(source, start, length):
        state.calls.append((source, start, length))
        raw = array("f", [.18]) * (length*16)
        raw[(5760+800)*16:(5760+1280)*16] = array("f", [state.dip]) * (480*16)
        return raw.tobytes()

    monkeypatch.setattr(end_audio, "_detector", Detector)
    monkeypatch.setattr(end_audio, "_audio", audio)
    state.plan = lambda end=10400: end_audio.repair_bed_end(
        ["original"], tl, Span(0, 8000), Span(0, end), ev)
    return state


def test_quieter_gap_before_a_new_attack_uses_one_decode(bed):
    assert bed.plan() == 9024
    assert bed.calls == [("original", 2360, 8160)]
    bed.dip = .18
    assert bed.plan() is None


def test_cross_episode_retry_needs_a_natural_decay_and_never_reads_next_episode(bed):
    assert bed.plan(10600) is None
    bed.dip = .002
    assert bed.plan(10600) == 9024
    assert bed.calls == [("original", 2360, 8260)] * 2


@pytest.mark.parametrize("context", [1, 2])
def test_one_weak_syllable_vetoes_even_a_near_silent_dip(bed, context):
    bed.veto = context
    bed.dip = .002
    assert bed.plan() is None


def test_dialogue_captions_and_recent_shot_changes_are_protected(bed):
    bed.evidence.turns.append((Span(8840, 9400), "speaker", "wait"))
    assert bed.plan() is None
    bed.evidence.turns.clear()
    bed.timeline.subtitles.append(dict(start_ms=8840, end_ms=9400))
    assert bed.plan() is None
    bed.timeline.subtitles.clear()
    bed.evidence.shots.update({9000, 9200})
    assert bed.plan() is None


def test_short_extension_and_bad_audio_fall_back_to_existing_recut(monkeypatch, bed):
    assert bed.plan(8700) is None
    assert not bed.calls
    monkeypatch.setattr(end_audio, "_audio", lambda *args: b"short")
    assert bed.plan() is None

    def failed(*args):
        raise OSError("probe")

    monkeypatch.setattr(end_audio, "_audio", failed)
    assert bed.plan() is None
