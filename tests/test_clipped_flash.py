"""A clip may end in the middle of a brief, incomplete bright flash."""
from fractions import Fraction
from types import SimpleNamespace

import pytest

from clipper import edges, tail_guard
from clipper.media import Span
from clipper.pacing import Edit
from clipper.preview_qc import _analyze
from test_tail_guard import sample


def detected(levels):
    raw = b"".join(bytes([v])*1024 for v in levels)
    log = "\n".join(f"n: {i} pts: {i*40000} pts_time:0 duration: 40000"
                    for i in range(len(levels))).encode()
    return _analyze(raw, log)


@pytest.mark.parametrize("case", [
    "clipped", "no_peak", "different_shot", "not_rising", "no_clock", "new_speech", "subtitle",
    "short", "unstable", "bad_clock", "overlap", "late_white", "drift", "sudden",
])
def test_clipped_white_ramp_needs_confirmation_and_no_new_content(monkeypatch, case):
    _, _, files, timeline, ev = sample(monkeypatch)
    edit = Edit((Span(10000, 17400),))
    ev.turns = []
    levels = [70]*4 + [78, 99, 128, 168, 225]
    qc = detected(levels)
    after = [242, 237, 212, 171, 110, 78, 70, 71]
    if case == "no_peak":
        after[:2] = [224, 223]
    elif case == "different_shot":
        after[-3:] = [136]*3
    elif case == "not_rising":
        levels[-3] = 86
    elif case == "no_clock":
        qc["short_tail_ms"] = None
    elif case == "new_speech":
        ev.turns = [(Span(17300, 18400), "A", "Watch out!")]
    elif case == "subtitle":
        timeline.subtitles.append(dict(start_ms=17300, end_ms=17500, text="Watch out!"))
    elif case == "short":
        edit = Edit((Span(15500, 17400),))
    elif case == "unstable":
        levels[2] = 118
    elif case == "drift":
        levels[:4] = [49, 56, 63, 70]
    elif case == "sudden":
        levels[2] = 56
    elif case == "bad_clock":
        qc["short_tail_ms"] = 3
    elif case == "overlap":
        ev.turns = [(Span(16000, 17201), "A", "Look!")]
    elif case == "late_white":
        after = [224]*6 + after
    frames = [edges._Frame(7040+40*i, bytes([v])*1024) for i,v in enumerate(levels+after)]
    monkeypatch.setattr(tail_guard, "_frames", lambda *args: frames)
    clock = SimpleNamespace(frames=[Fraction(i,25) for i in range(200)])
    monkeypatch.setattr(edges, "_read_timeline", lambda path: clock)
    assert tail_guard.proposed_hold(qc, edit, files, timeline, ev) == (200 if case=="clipped" else 0)


def test_no_extra_decode_for_exposure_step_or_full_transition():
    for levels in ([66]*9+[224], [58]*5+[93,123,151,200], [70]*5+[84,105,146,211,225,192,100]):
        assert not detected(levels).get("white_rise")
