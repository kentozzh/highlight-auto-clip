"""Only a matching source cut may justify a picture-only tail hold."""
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest

from clipper import edges, tail_guard
from clipper.media import Span
from clipper.pacing import Edit
from clipper.timeline import Timeline, Track


def sample(monkeypatch, length=24, fractional=False):
    tl = Timeline(tracks=[Track(number=i+1, start=i*10000, end=(i+1)*10000, audio=True,
                                width=64, height=48, origin=125) for i in range(2)],
                  ends=[10000, 20000], issues=[], subtitles=[])
    sources = [Path("first.mp4"), Path("last.mp4")]
    stamp = 5000 + length
    first_picture = 5001 if fractional else 5000

    def frames(source, origin, end):
        assert source == sources[1] and origin == 125 and end == stamp
        a, b = bytes([40, 150])*512, bytes([150, 40])*512
        return ([edges._Frame(ms, a) for ms in range(4600, 5000, 40)] +
                [edges._Frame(ms, b) for ms in range(first_picture, 5400, 40)])

    def clock(source):
        assert source == sources[1]
        start = Fraction(5000667, 1000000) if fractional else Fraction(5)
        times = [Fraction(ms, 1000) for ms in range(0, 5000, 40)]
        times.extend(start + Fraction(n, 25) for n in range(8))
        return SimpleNamespace(frames=tuple(times))

    monkeypatch.setattr(tail_guard, "_frames", frames)
    monkeypatch.setattr(edges, "_read_timeline", clock)
    qc = dict(checked=True, high_confidence=True, kind="hard_cut", short_tail_frames=(length+39)//40,
              short_tail_transition="cut", short_tail_ms=length, black_tail_frames=0)
    edit = Edit((Span(11000, 10000+stamp),), attenuation_db=3)
    evidence = SimpleNamespace(turns=[(Span(14000, 16500), "speaker", "A continuous sentence.")])
    return qc, edit, sources, tl, evidence


def test_no_freeze_when_source_is_silent(monkeypatch):
    qc, edit, sources, tl, evidence = sample(monkeypatch)
    tl.tracks[1] = tl.tracks[1].model_copy(update={"audio": False})
    assert tail_guard.proposed_hold(qc, edit, sources, tl, evidence) == 0


@pytest.mark.parametrize("length,fractional", [(1, True), (24, False), (80, False), (120, False)])
def test_full_source_clock_confirmation_keeps_ongoing_audio(monkeypatch, length, fractional):
    args = sample(monkeypatch, length, fractional)
    original = args[1].metadata()
    assert tail_guard.proposed_hold(*args) == length
    assert args[1].metadata() == original


@pytest.mark.parametrize("fault", [
    "unchecked", "uncertain", "after_black", "black", "weak", "four", "zero", "long", "unknown",
    "held", "cross_episode", "short", "jump", "new_line", "first_caption", "no_evidence",
])
def test_non_actionable_report_or_unsafe_edit_never_reads_source(monkeypatch, fault):
    qc, edit, sources, timeline, ev = sample(monkeypatch)
    changes = {"unchecked": dict(checked=False), "uncertain": dict(kind="uncertain"),
               "after_black": dict(short_tail_transition="after_black"), "black": dict(black_tail_frames=1),
               "weak": dict(high_confidence=False), "four": dict(short_tail_frames=4),
               "zero": dict(short_tail_ms=0), "long": dict(short_tail_ms=121),
               "unknown": dict(short_tail_ms=None)}
    qc.update(changes.get(fault, {}))
    if fault == "held":
        edit = replace(edit, tail_hold_ms=10)
    if fault == "cross_episode":
        edit = Edit((Span(8000, 15024),))
    if fault == "short":
        edit = Edit((Span(14501, 15024),))
    if fault == "jump":
        edit = Edit((Span(11000, 12000), Span(13000, 15024)))
    if fault == "new_line":
        ev.turns.append((Span(15000, 15800), "other", "Stop."))
    if fault == "first_caption":
        timeline.subtitles.append(dict(start_ms=15020, end_ms=16000, text="Stop."))
    if fault == "no_evidence":
        ev = None
    monkeypatch.setattr(tail_guard, "_frames", lambda *a: pytest.fail("Unexpected decode"))
    assert tail_guard.proposed_hold(qc, edit, sources, timeline, ev) == 0


@pytest.mark.parametrize("fault", ["frame_count", "duration", "no_frames", "black_interval", "flash"])
def test_inconsistent_rendered_and_original_boundaries_preserve_original(monkeypatch, fault):
    qc, edit, sources, timeline, ev = sample(monkeypatch)
    if fault == "frame_count":
        qc["short_tail_frames"] = 2
    if fault == "duration":
        qc["short_tail_ms"] = 25
    if fault == "no_frames":
        monkeypatch.setattr(tail_guard, "_frames", lambda *args: [])
    if fault == "black_interval":
        monkeypatch.setattr(tail_guard, "_proposal", lambda *a, **kw: (4990, 5000))
    if fault == "flash":
        original = tail_guard._frames
        def frames(*args):
            result = original(*args)
            result[-9] = edges._Frame(5040, result[0].pixels)
            return result
        monkeypatch.setattr(tail_guard, "_frames", frames)
    assert tail_guard.proposed_hold(qc, edit, sources, timeline, ev) == 0
