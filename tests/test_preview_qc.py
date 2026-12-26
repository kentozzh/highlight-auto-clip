"""Final-picture checks agree with offline QA, without treating every flash as a cut."""
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from clipper import preview_qc
from scripts.verify_outputs import _short_tail


A = bytes([44, 146]) * 512
B = bytes([153, 55]) * 512
BLACK = bytes(1024)
DIM = bytes([18]) * 1024
FLASH = bytes([113, 215]) * 512


def probe(monkeypatch, frames, *, duration=40000, timing=True):
    logs = []
    for n, frame in enumerate(frames):
        last = n == len(frames)-1
        if timing:
            logs.append(f"n: {n:3d} pts: {40000*n} pts_time:{n*.04} duration: {duration if last else 40000}")
        if frame == BLACK:
            logs.append(f"frame:{n} pblack:100")
    calls = []

    def run(cmd, *, capture_output, check, timeout):
        calls.append(cmd)
        assert 0 < timeout <= 15 and check and capture_output
        assert cmd[cmd.index("-sseof")+1] == "-0.8"
        assert "-an" in cmd and "-fps_mode" in cmd
        return SimpleNamespace(stdout=b"".join(frames), stderr="\n".join(logs).encode())

    monkeypatch.setattr(preview_qc.subprocess, "run", run)
    result = preview_qc.inspect_tail(Path("movie.mp4"))
    assert len(calls) == 1
    return result


@pytest.mark.parametrize(("frames", "duration", "length_ms"), [
    (1, 333, 1), (1, 24000, 24), (2, 40000, 80), (3, 40000, 120),
])
def test_stable_cut_uses_actual_duration_including_submillisecond_picture(monkeypatch, frames, duration, length_ms):
    pictures = [A]*10 + [B]*frames
    out = probe(monkeypatch, pictures, duration=duration)
    assert out["checked"] and out["high_confidence"] and out["kind"] == "hard_cut"
    assert out["short_tail_ms"] == length_ms
    assert (out["short_tail_frames"], out["short_tail_transition"]) == _short_tail(b"".join(pictures))
    assert out["warnings"] == ["possible_short_last_shot"]


@pytest.mark.parametrize("pictures", [
    [A]*7 + [FLASH], [A]*7 + [BLACK]*3 + [DIM], [A]*7 + [B, A, B],
    [A]*7 + [BLACK]*3 + [B], [A]*6 + [B, FLASH],
])
def test_ambiguous_shots_remain_review_only(monkeypatch, pictures):
    out = probe(monkeypatch, pictures)
    assert out["checked"] and not out["high_confidence"] and out["kind"] == "uncertain"
    assert (out["short_tail_frames"], out["short_tail_transition"]) == _short_tail(b"".join(pictures))


@pytest.mark.parametrize("options", [{"duration": 0}, {"duration": 140000}, {"timing": False}])
def test_no_automatic_repair_for_untimed_or_long_final_picture(monkeypatch, options):
    out = probe(monkeypatch, [A]*8 + [B], **options)
    assert out["kind"] == "uncertain" and not out["high_confidence"]


def test_black_count_uses_only_final_run_and_takes_priority(monkeypatch):
    out = probe(monkeypatch, [BLACK, A, A, A, B, BLACK, BLACK])
    assert out["black_tail_frames"] == 2 and out["kind"] == "black"
    assert out["warnings"] == ["black_frames_at_edge"]
    assert out["short_tail_frames"] == 0 and out["short_tail_ms"] is None


@pytest.mark.parametrize("pictures", [[A]*7, [A]*7 + [B]*4, [BLACK]*3 + [A]*7])
def test_clean_tail_including_a_real_shot_or_old_black_preroll(monkeypatch, pictures):
    out = probe(monkeypatch, pictures)
    assert out["checked"] and out["kind"] == "clean"
    assert out["warnings"] == [] and not out["high_confidence"]


@pytest.mark.parametrize("pictures", [[], [A]*4, [A]*10 + [b"fragment"], [A]*120])
def test_cannot_verify_incomplete_or_truncated_tail(monkeypatch, pictures):
    out = probe(monkeypatch, pictures)
    assert out["kind"] == "unavailable" and not out["checked"] and not out["high_confidence"]


@pytest.mark.parametrize("failure", [OSError("missing"), subprocess.TimeoutExpired("ffmpeg", 15),
                                     subprocess.CalledProcessError(1, "ffmpeg")])
def test_failed_probe_is_not_a_clean_bill_of_health(monkeypatch, failure):
    def fail(*args, **kwargs):
        raise failure
    monkeypatch.setattr(preview_qc.subprocess, "run", fail)
    out = preview_qc.inspect_tail(Path("missing.mp4"))
    assert out["kind"] == "unavailable" and not out["checked"]
