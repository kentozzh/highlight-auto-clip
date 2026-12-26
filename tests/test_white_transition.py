from fractions import Fraction
from types import SimpleNamespace

import pytest

from clipper import edges
from clipper.media import Span


def transition(*, same=False, jump=False):
    def level(x):
        return bytes([x] * 512 + [200-x] * 512)

    left = level(40)
    right = left if same else level(160)
    def fade(scene, amount):
        return bytes(round(p+(255-p)*amount) for p in scene)

    ramp = [.23, .46, .69, .92]
    if jump:
        ramp = [0, 0, 0, .92]
    values = [left]*5 + [fade(left, n) for n in ramp] + [fade(right, n) for n in ramp[::-1]] + [right]*8
    # A non-integral origin from the decoder places these 1 ms early.
    return [edges._Frame(7439+i*40, v) for i,v in enumerate(values)]


def test_identify_two_sided_white_transition(monkeypatch):
    frames = transition()
    assert edges._white_transition(frames, 8000) == 7639
    timeline = SimpleNamespace(frames=[Fraction(i,25) for i in range(220)])
    monkeypatch.setattr(edges, "_read_timeline", lambda p: timeline)
    assert edges._transition_hold(None, frames, 8000) == 360


@pytest.mark.parametrize("case", ["flash", "hard", "missing", "black", "late", "early", "gap", "one_peak"])
def test_leave_ambiguous_transitions_alone(case):
    frames = transition(same=case=="flash", jump=case=="hard")
    if case == "missing":
        frames = frames[:14]
    if case == "black":
        frames = [edges._Frame(f.ms, bytes(1024)) for f in frames]
    if case == "gap":
        del frames[7]
    if case == "one_peak":
        frames[8] = frames[4]
    end = {"late": 8280, "early": 7780}.get(case, 8000)
    assert edges._white_transition(frames,end) is None


@pytest.mark.parametrize("case", ["normal", "visual", "subtitle", "short", "anchor", "disabled", "silent"])
def test_keeps_audio_and_respects_visual_anchors(tmp_path, monkeypatch, case):
    path = tmp_path/"source.mp4"
    path.touch()
    track = SimpleNamespace(number=1, origin=0, start=0, audio=case!="silent")
    clock = SimpleNamespace(pieces=lambda span: [(track,span)],
                            subtitles=[{"start_ms":7800,"end_ms":8100}] if case=="subtitle" else [])
    monkeypatch.setattr(edges, "_frames", lambda *a: transition())
    monkeypatch.setattr(edges, "_read_timeline", lambda p: SimpleNamespace(frames=[Fraction(i,25) for i in range(220)]))
    cut = Span(3000 if case=="short" else 0, 8000)
    core = Span(7700 if case=="anchor" else 4200,7900)
    hold = []
    assert edges.refine_tail([path], clock, cut, core, visual_anchor=case=="visual",
                             guarded_hold=hold, protect_transition=case!="disabled") == cut
    assert hold == ([360] if case=="normal" else [])
