"""Two-frame borderline cuts must be corroborated by longer source footage."""
from dataclasses import replace
from fractions import Fraction
from types import SimpleNamespace

import pytest

from clipper import edges, tail_guard
from clipper.media import Span
from clipper.preview_qc import _analyze
from test_tail_guard import sample


def screen(pictures):
    log = "\n".join(f"n: {i} pts: {i*40000} pts_time:0 duration: 40000"
                    for i in range(len(pictures))).encode()
    return _analyze(b"".join(pictures), log)


@pytest.mark.parametrize("case", [
    "confirmed", "flash", "new_motion", "old_motion", "no_future", "wrong_pts", "slow_frames",
    "dialogue", "caption", "no_hint", "short", "brightness", "partial_change", "clock_disagrees",
])
def test_two_frame_tail_requires_stable_shots_and_no_dialogue(monkeypatch, case):
    _, edit, files, tl, ev = sample(monkeypatch)
    ev.turns = []
    edit = replace(edit, spans=(Span(11000, 17160),))
    a, b = bytes([56, 95])*512, bytes([95, 56])*512
    q = screen([a]*4+[b]*2)
    assert q.get("two_frame_cut") and not q["high_confidence"]
    pictures = [a]*4 + [b]*6
    if case == "flash":
        pictures[-2:] = [a, a]
    elif case == "new_motion":
        pictures[-1] = bytes([110, 67])*512
    elif case == "old_motion":
        pictures[1] = b
    elif case == "no_future":
        pictures.pop()
    elif case == "wrong_pts":
        q["short_tail_ms"] = 79
    elif case == "dialogue":
        ev.turns.append((Span(16000, 17000), "speaker", "Still speaking."))
    elif case == "caption":
        tl.subtitles.append(dict(start_ms=16800, end_ms=17110))
    elif case == "no_hint":
        q.pop("two_frame_cut")
    elif case == "short":
        edit = replace(edit, spans=(Span(13000, 17160),))
    elif case == "brightness":
        pictures[4:] = [bytes([95, 134])*512]*6
        assert not screen(pictures[:6]).get("two_frame_cut")
    elif case == "partial_change":
        pictures[4:] = [a[:640]+bytes([180, 4])*192]*6
    frames = [edges._Frame(6920+40*i, pic) for i, pic in enumerate(pictures)]
    if case == "slow_frames":
        frames[-1] = edges._Frame(7480, b)
    monkeypatch.setattr(tail_guard, "_frames", lambda *args: frames)
    clock = [Fraction(i, 25) for i in range(200)]
    if case == "clock_disagrees":
        clock.pop(177)
    monkeypatch.setattr(edges, "_read_timeline", lambda f: SimpleNamespace(frames=clock))
    assert tail_guard.proposed_hold(q, edit, files, tl, ev) == (80 if case == "confirmed" else 0)
