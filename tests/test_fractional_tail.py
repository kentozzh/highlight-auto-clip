from fractions import Fraction
from types import SimpleNamespace

import pytest

from clipper import edges


def shot(ms, value):
    return edges._Frame(ms, bytes([value]) * 1024)


@pytest.mark.parametrize("delta,expected", [(Fraction(-1,3), 1), (0,0), (Fraction(1,3),0), (-2,0)])
def test_probe_frame_on_out_point_only_held_if_rational_pts_is_inside(monkeypatch, delta, expected):
    end = 80417
    frames = [shot(end+i*42, 54 if i < 0 else 164) for i in range(-6,4)]
    times = [(end+delta+42*i)/Fraction(1000) for i in range(-6,4)]
    monkeypatch.setattr(edges, "_read_timeline", lambda _: SimpleNamespace(frames=times))
    assert edges._fractional_hold(None,frames,end) == expected


def test_equal_probe_time_alone_does_not_qualify():
    frames = [shot(1000+40*i, 155 if i==0 else 45) for i in range(-6,4)]
    assert edges._fractional_hold(None,frames,1000) == 0
    assert edges._fractional_hold(None,frames,999) == 0


def test_fractional_picture_hold_respects_guard_switch_and_visual_anchor(tmp_path,monkeypatch):
    path = tmp_path / "src"
    path.touch()
    cut = edges.Span(0,80417)
    track = SimpleNamespace(number=1, origin=43, start=0, audio=True)
    clock = SimpleNamespace(pieces=lambda span: [(track,span)])
    frames = [shot(80417+i*42, 54 if i < 0 else 164) for i in range(-6,4)]
    monkeypatch.setattr(edges, "_frames", lambda *a:frames)
    times = [Fraction(80417+42*i,1000)-Fraction(1,3000) for i in range(-6,4)]
    monkeypatch.setattr(edges, "_read_timeline", lambda _: SimpleNamespace(frames=times))
    for visual in (True,False):
        held = []
        assert edges.refine_tail([path],clock,cut,cut,guarded_hold=held,visual_anchor=visual)==cut
        assert held == ([] if visual else [1])
    assert edges.refine_tail([path],clock,cut,cut)==cut
