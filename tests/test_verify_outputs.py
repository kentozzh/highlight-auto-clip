import json
from pathlib import Path
import subprocess
import sys

import pytest

from clipper.media import Span, export
from clipper.timeline import index_sources, render_edit
from conftest import ffmpeg
from scripts.verify_outputs import _short_tail, _spans, verify


def test_offline_audit_flags_short_cuts_and_fade_ins_only_near_the_end():
    def frames(*values):
        return b"".join(bytes([v]) * 1024 for v in values)

    assert _short_tail(frames(80, 81, 79, 130, 131)) == (2, "cut")
    assert _short_tail(frames(0, 0, 0, 12, 26, 40)) == (3, "after_black")
    assert _short_tail(frames(47, 33, 15, 0)) == (0, None)
    assert _short_tail(frames(54, 120, 116, 115, 114)) == (0, None)


def report(source, outputs, start=0, end=2100):
    stages = {
        "merge": {"data": {"ends": [2100]}},
        "decision": {"data": {"highlights": [
            {"start_ms": start, "end_ms": end, "first_episode": 1, "last_episode": 1}
        ]}},
    }
    for variant, path in outputs.items():
        stages[f"export/1/{variant}"] = {"state": "ready", "source": str(source), "path": str(path)}
    return dict(batch="test", count=1, variants=list(outputs), stages=stages)


def test_offline_audit_cli_compares_original_frames(marked_episode, tmp_path):
    files = {variant: export(marked_episode, [Span(435, 1650)], variant, tmp_path / f"{variant}.mp4",
                             prefer_nvenc=False) for variant in ("highlight", "prefixed")}
    baseline, dest = tmp_path / "report.json", tmp_path / "audit.json"
    baseline.write_text(json.dumps(report(marked_episode, files, 435, 1650)), encoding="utf-8")
    script = Path(__file__).resolve().parents[1] / "scripts" / "verify_outputs.py"
    subprocess.run([sys.executable, str(script), "--report", str(baseline), "--out", str(dest),
                    "--compare-source"], check=True)
    data = json.loads(dest.read_text(encoding="utf-8"))
    summary = data["summary"]
    assert summary["passed"] == summary["decoded"] == 2
    assert summary["source_frames_compared"] == 8
    assert summary["prefix_boundaries"] == summary["prefix_boundaries_compared"] == 1
    assert summary["max_prefix_luma_mae"] < 5
    assert summary["max_luma_mae"] < 5
    assert summary["max_video_error_ms"] <= 1
    assert summary["max_audio_error_ms"] <= 1
    assert summary["black_edges"] == 0
    assert -70 < summary["min_lufs"] < 0
    assert summary["max_true_peak_dbtp"] < 0
    assert [row["expected_ms"] for row in data["outputs"]] == [1215, 3315]


def test_audit_reports_bad_file_timing_and_black_edges(marked_episode, tmp_path):
    dark = tmp_path / "dark.mp4"
    ffmpeg("-i", str(marked_episode), "-vf", "drawbox=c=black:t=fill:enable='lt(n,2)+gte(n,18)'",
           "-c:v", "libx264", "-c:a", "copy", str(dark))
    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"bad")
    data = verify(report(marked_episode, {"highlight": dark, "prefixed": broken}, end=1900))
    assert data["summary"]["failed"] == 2
    assert data["summary"]["decoded"] == 1
    first, second = data["outputs"]
    assert first["black_head_frames"] == 2 and first["black_tail_frames"] == 3
    assert "video_timing" in first["errors"] and "audio_timing" in first["errors"]
    assert not second["decoded"]


def test_multi_span_audit_matches_jump_frames_and_full_first_episode(marked_episode, tmp_path):
    # The clip starts in episode two. Its full-length suffix must not use
    # either the first upload or the episode containing the final beat.
    first, second, third = [tmp_path / n for n in ("source.mp4", "source-2.mp4", "source-3.mp4")]
    ffmpeg("-i", str(marked_episode), "-vf", "negate,scale=48:64", "-c:v", "libx264",
           "-c:a", "copy", str(third))
    first.write_bytes(third.read_bytes())
    second.write_bytes(marked_episode.read_bytes())
    sources = [first, second, third]
    timeline = index_sources(sources)
    spans = [Span(3535, 3900), Span(4000, 4400), Span(4700, 5100)]
    files = {v: render_edit(sources, timeline, spans, tmp_path / f"{v}.mp4", variant=v)
             for v in ("highlight", "prefixed")}
    baseline = report(first, files, 3535, 5100)
    baseline["stages"]["merge"]["data"] = timeline.model_dump()
    clip = baseline["stages"]["decision"]["data"]["highlights"][0]
    clip.update(first_episode=2, last_episode=3, spans=[vars(s) for s in spans])
    result = verify(baseline, compare=True)
    summary = result["summary"]
    assert summary["passed"] == 2, result
    assert summary["jump_cuts"] == summary["jump_cuts_compared"] == 4, result
    assert summary["max_jump_luma_mae"] < 5 and summary["max_luma_mae"] < 5
    assert summary["source_frames_compared"] == 16
    highlight, prefixed = result["outputs"]
    assert [highlight["expected_ms"], prefixed["expected_ms"]] == [1165, 3265]
    for item in result["outputs"]:
        assert item["span_count"] == 3 and item["removed_ms"] == 400
        assert [(s["at_ms"], s["before_frame"], s["after_frame"]) for s in item["jump_cuts"]] == [
            (365, 2, 3), (765, 6, 7)]
        frames = {s["frame"]: (s["episode"], s["original_pts_us"]) for s in item["source_samples"]}
        assert [frames[n] for n in (2, 3, 6, 7)] == [
            (2, 1_700_000), (2, 1_900_000), (3, 100_000), (3, 500_000)]
        if item is prefixed:
            assert item["prefix_boundary"]["at_ms"] == 1165
            assert frames[10] == (3, 800_000) and frames[11] == (2, 0)
            assert frames[16] == (2, 500_000) and frames[31] == (2, 2_000_000)


def test_strict_source_audit_rejects_wrong_or_missing_original(marked_episode, tmp_path):
    wrong = tmp_path / "wrong.mp4"
    ffmpeg("-i", str(marked_episode), "-vf", "negate", "-c:v", "libx264", "-c:a", "copy", str(wrong))
    baseline = report(wrong, {"highlight": marked_episode})
    assert "source_sample_mismatch" in verify(baseline, max_sample_mae=5)["outputs"][0]["errors"]
    baseline["stages"]["export/1/highlight"]["source"] = str(tmp_path / "absent.mp4")
    assert "source_comparison_unavailable" in verify(baseline, max_sample_mae=5)["outputs"][0]["errors"]


@pytest.mark.parametrize("spans", [
    None, [], [{"start_ms": 0, "end_ms": 350}, {"start_ms": 350, "end_ms": 2100}],
])
def test_empty_or_touching_intervals_keep_continuous_edit(spans):
    clip = dict(start_ms=0, end_ms=2100, first_episode=1, last_episode=1, spans=spans)
    assert _spans(clip, [2100]) == [(0, 2100)]


@pytest.mark.parametrize("spans", [
    [{"start_ms": 0, "end_ms": 1000}, {"start_ms": 950, "end_ms": 2100}],
    [{"start_ms": 1600, "end_ms": 2000}, {"start_ms": 0, "end_ms": 1000}],
    [{"start_ms": 0, "end_ms": 0}], [{"start_ms": -1, "end_ms": 2100}],
    [{"start_ms": 0, "end_ms": 2101}], [{"start_ms": 100, "end_ms": 2100}],
    [{"start_ms": 0, "end_ms": 2000}], [{"start_ms": False, "end_ms": 2100}],
    [{"start_ms": 0.0, "end_ms": 2100}], [None], [{}], "invalid",
])
def test_malformed_edit_is_rejected_even_without_comparison(tmp_path, spans):
    baseline = report(tmp_path / "source.mp4", {"highlight": tmp_path / "absent.mp4"})
    baseline["stages"]["decision"]["data"]["highlights"][0]["spans"] = spans
    result = verify(baseline)
    assert result["summary"]["failed"] == 1
    assert "span" in result["outputs"][0]["errors"][0]


def test_edit_cannot_hide_a_missing_episode_in_a_jump_cut():
    clip = dict(start_ms=0, end_ms=3100, first_episode=1, last_episode=3,
                spans=[dict(start_ms=0, end_ms=1000), dict(start_ms=2600, end_ms=3100)])
    with pytest.raises(ValueError, match="missing episode"):
        _spans(clip, [2100, 2100, 4200])


@pytest.mark.parametrize("first,ends", [(True, [2100]), (1.0, [2100]), (2, [2100]), (1, [2100, 1900])])
def test_invalid_episode_reference_is_rejected(first, ends):
    with pytest.raises(ValueError, match="span"):
        _spans(dict(start_ms=0, end_ms=2000, first_episode=first, last_episode=1), ends)
