"""Offline production summaries with small, local synthetic checkpoints."""
import hashlib
import json
import sys

import pytest

from scripts.package_production import _verified
from scripts.report_production import analysis_windows, main, report


def fixture(folder, *, count=1, selected=True, repaired=False, seconds=15):
    folder.mkdir()
    key = folder.name
    source = folder / "source.mp4"
    source.write_bytes(key.encode())
    decisions, outputs = [], []
    stages = {"merge": dict(source=str(source), data=dict(ends=[10_000])),
              "decision": dict(data=dict(highlights=decisions))}
    verdict = dict(title="An answer", matches_event=True, missing_payoff=False, broken_speech=False,
                   misleading=False, missing_referent=False, abrupt_audio=False, requires_backstory=True,
                   opening=4, conflict=5, ending=4, comment="Actual review")
    if repaired or not selected:
        stages["review/first"] = dict(state="ready", events=["S1"], anchor_id="A", start_ms=0, end_ms=1500,
                                      duration_ms=1500, data=dict(verdict, matches_event=False, missing_payoff=True),
                                      usage=dict(requests=3, retries=2))
    if selected:
        cut = dict(start_ms=0, end_ms=2000, duration_ms=2000, spans=[dict(start_ms=0, end_ms=2000)])
        item = dict(**cut, first_episode=1, last_episode=1, title="A reply", labels=[], quality_score=74,
                    review=verdict, event_ids=["S1"], anchor_id="A", opening_check=dict(risks=["low_motion"]),
                    title_check=dict(needs_review=True, risk_codes=["role"]))
        decisions.append(item)
        stages["review/final"] = dict(**cut, state="ready", data=verdict, events=["S1"], anchor_id="A",
                                      usage=dict(requests=1))
        for variant in ("highlight", "prefixed"):
            mp4 = folder / f"{variant}.mp4"
            mp4.write_bytes(b"output")
            stages[f"export/1/{variant}"] = dict(state="ready", path=str(mp4), source=str(source))
            output = dict(rank=1, variant=variant, path=str(mp4), decoded=True, decoded_frames=7, passed=True,
                          errors=[], warnings=[], start_ms=0, end_ms=2000, expected_ms=2000,
                          source_samples=[dict(frame=n, luma_mae=.2) for n in (0, 2, 3, 6)])
            if variant == "prefixed":
                output.update(expected_ms=12_000, prefix_boundary=dict(at_ms=2000, before_frame=2, after_frame=3))
            else:
                output["warnings"] = ["possible_short_last_shot"]
            outputs.append(output)
    state = "failed" if not selected else "completed" if count == 1 else "partial"
    usage = {k: {"requests": 1} for k in ("analysis", "ranking", "review")}
    snap = dict(id=key, state=state, timings=dict(model_usage=usage), ready_count=len(outputs),
                highlights=[dict(row, rank=1) for row in decisions])
    run = dict(batch=key, run_id=key, names=[f"{key} - E01.mp4"], sha256=[hashlib.sha256(source.read_bytes()).hexdigest()],
               count=count, variants=["highlight", "prefixed"], stages=stages, snapshot=snap, wall_seconds=seconds,
               transfer=dict(sent=5_000_000, active_seconds=2, retries=1, recoveries=0, reductions=0))
    summary = dict(requested=count, selected=len(decisions), planned_exports=len(outputs), passed=len(outputs),
                   failed=0, warnings=len(decisions), decoded=len(outputs))
    qa = dict(batch=key, summary=summary, outputs=outputs)
    return folder, run, qa


def save(data):
    folder, run, qa = data
    (folder / "after.json").write_text(json.dumps(run), encoding="utf8")
    (folder / "qa.json").write_text(json.dumps(qa), encoding="utf8")
    return folder


def test_independent_runs_count_shortages_and_real_first_verdicts(tmp_path):
    a = save(fixture(tmp_path / "a", seconds=11))
    b = save(fixture(tmp_path / "b", count=3, repaired=True, seconds=21))
    c = save(fixture(tmp_path / "c", selected=False, seconds=20))
    result = report([("a", a), ("b", b), ("c", c)])
    assert set(result["totals"]) == {"after"}
    assert all("before" not in p and "delta" not in p for p in result["pairs"])
    stats = result["totals"]["after"]
    assert stats["full_batches"] == 1 and stats["full_batch_rate"] == .333333
    assert [r["selected"] for r in stats["short_batches"]] == [1, 0]
    assert stats["states"] == {"completed": 1, "partial": 1, "failed": 1}
    assert stats["selected"] == 2 and stats["target"] == 5 and stats["fill_rate"] == .4
    assert stats["files"] == 4 and stats["qa"]["passed"] == 4
    assert not stats["qa"]["verified"]
    assert stats["screening"]["first"]["pass_rate"] == .333333
    assert stats["screening"]["first"]["requests"] == 7
    assert stats["screening"]["repeat"]["passed"] == 1
    assert stats["quality"]["semantic"]["first_mismatches"] == 2
    assert stats["quality"]["semantic"]["passed"] == 2
    assert stats["quality"]["requires_backstory"] == 2
    assert stats["quality"]["opening_mean"] == 4
    assert stats["quality"]["opening_risks"] == {"low_motion": 2}
    assert stats["quality"]["titles_pending"] == 2
    assert stats["quality"]["selected_tails"]["unchecked"] == 2
    assert stats["screening"]["preview_tails"]["unchecked"] == 4
    assert stats["delivery"]["median_wall_seconds"] == 20
    assert stats["delivery"]["min_wall_seconds"] == 11
    assert stats["delivery"]["max_wall_seconds"] == 21
    assert stats["delivery"]["sum_wall_seconds"] == 52
    assert stats["delivery"]["wall_seconds"] is None
    assert stats["transfer"]["weighted_mb_s"] == 2.5 and stats["transfer"]["retries"] == 3
    assert [(r["id"], r["rank"], r["variant"]) for r in stats["qa"]["warning_files"]] == [
        ("a", 1, "highlight"), ("b", 1, "highlight")]


def test_cli_and_package_validator_agree_without_copying_media(tmp_path, monkeypatch):
    a = save(fixture(tmp_path / "a"))
    b = save(fixture(tmp_path / "b", seconds=22))
    out = tmp_path / "report.json"
    monkeypatch.setattr(sys, "argv", ["report", "--run", "a", str(a), "--run", "b", str(b), "--out", str(out)])
    main()
    result = json.loads(out.read_text(encoding="utf8"))
    assert result["totals"]["after"]["delivery"]["median_wall_seconds"] == 18.5
    for pair in result["pairs"]:
        assert len(list(_verified(tmp_path / pair["id"], pair))) == 1
    with pytest.raises(SystemExit):
        main()


@pytest.mark.parametrize("fault", ["reused", "resume", "cache", "offline", "repair", "qa", "stale", "cut",
                                   "changed", "time", "unverified", "external", "title", "variants"])
def test_reject_unreliable_runs(tmp_path, fault):
    data = fixture(tmp_path / "v")
    folder, run, qa = data
    if fault == "reused":
        run["reused"] = ["narrative/0"]
    elif fault == "resume":
        run["resumed"] = True
    elif fault == "cache":
        run["snapshot"]["timings"]["cached_windows"] = 1
    elif fault == "offline":
        run["cloud_calls"] = 0
    elif fault == "repair":
        run["mode"] = "supplement"
    elif fault == "qa":
        qa["batch"] = "other"
    elif fault == "stale":
        run["stages"]["review/final"]["data"] = dict(run["stages"]["review/final"]["data"], matches_event=False)
    elif fault == "cut":
        run["stages"]["review/final"]["tail_fade_ms"] = 80
    elif fault == "changed":
        (folder / "source.mp4").write_bytes(b"replaced")
    elif fault == "time":
        run["wall_seconds"] = -1
    elif fault == "unverified":
        qa["outputs"][0]["source_samples"].pop()
    elif fault == "external":
        run["stages"]["merge"]["source"] = str(tmp_path / "other.mp4")
    elif fault == "title":
        run["snapshot"]["highlights"][0]["title"] = "Other"
    elif fault == "variants":
        run["variants"] = ["highlight"]
    with pytest.raises(ValueError):
        report([("v", save(data))])


@pytest.mark.parametrize("fault", ["id", "sha256", "names", "run_id"])
def test_reject_double_counting(tmp_path, fault):
    first, second = fixture(tmp_path / "first"), fixture(tmp_path / "second")
    label = "FIRST" if fault == "id" else "second"
    if fault != "id":
        second[1][fault] = first[1][fault]
    with pytest.raises(ValueError, match="duplicate"):
        report([("first", save(first)), (label, save(second))])


def windows(folder, *, count=1, split=False):
    data = fixture(folder, count=count)
    _, run, qa = data
    stages = run["stages"]
    stages["merge"]["data"]["ends"] = [300_000]
    qa["outputs"][1]["expected_ms"] = 302_000
    timings = run["snapshot"]["timings"]
    timings["window_count"] = 3 if split else 2
    if split:
        stages["window_plan/0"] = dict(state="ready", split_ms=160_000, end_ms=240_000)
        timings["split_windows"] = [[0, 160_000, 240_000]]
        stages["narrative/160000"] = dict(state="ready", data=dict(duration_ms=80_000))
    stages["narrative/0"] = dict(state="ready", data=dict(duration_ms=160_000 if split else 240_000))
    stages["narrative/240000"] = dict(state="ready", data=dict(duration_ms=60_000))
    return data


def test_complete_and_count_only_batches_and_independent_clips(tmp_path):
    full = windows(tmp_path / "full")
    full[1]["stages"]["review/final"]["data"]["requires_backstory"] = False
    partial = windows(tmp_path / "partial")
    partial[1]["snapshot"]["state"] = "partial"
    partial[1]["stages"]["narrative/0"] = dict(state="failed", error="timeout",
                                               data=dict(duration_ms=240_000))
    short = windows(tmp_path / "short", count=2)
    result = report([(x[0].name, save(x)) for x in (full, partial, short)])
    assert [p["after"]["full"] for p in result["pairs"]] == [True, True, False]
    assert [p["after"]["complete_full"] for p in result["pairs"]] == [True, False, False]
    assert result["pairs"][0]["after"]["quality"]["independent_clips"] == 1
    summary = result["totals"]["after"]
    assert summary["full_batches"] == 2 and summary["complete_full_batches"] == 1
    assert summary["complete_full_batch_rate"] == .333333
    assert summary["quality"]["independent_clips"] == 1 and summary["quality"]["independent_rate"] == .333333
    stats = summary["analysis"]
    assert stats["total_windows"] == 6 and stats["successful_windows"] == 5 and stats["failed_windows"] == 1
    assert stats["covered_ms"] == 660_000 and stats["source_ms"] == 900_000 and stats["coverage_rate"] == .733333
    assert stats["gaps"] == [dict(id="partial", start_ms=0, end_ms=240_000, duration_ms=240_000,
                                   state="failed", error="timeout")]


def test_legacy_coverage_stays_unknown_without_checkpoint_evidence(tmp_path):
    data = fixture(tmp_path / "legacy")
    result = report([("legacy", save(data))])
    row = result["pairs"][0]["after"]
    assert row["full"] and row["complete_full"] is None
    assert row["analysis"]["complete"] is None and row["analysis"]["covered_ms"] is None
    summary = result["totals"]["after"]
    assert summary["analysis"]["coverage_rate"] is None
    assert summary["analysis"]["unknown_batches"] == ["legacy"]
    assert summary["complete_full_batches"] == 0 and summary["complete_full_batch_rate"] is None


@pytest.mark.parametrize("definition", ["both", "plan", "timings"])
def test_split_replaces_parent_without_double_counting(tmp_path, definition):
    _, run, _ = windows(tmp_path / "v", split=True)
    if definition == "plan":
        del run["snapshot"]["timings"]["split_windows"]
    if definition == "timings":
        del run["stages"]["window_plan/0"]
    stats = analysis_windows(run, "v")
    assert stats["complete"] and stats["successful_windows"] == stats["total_windows"] == 3
    assert stats["covered_ms"] == 300_000 and stats["coverage_rate"] == 1
    run["stages"]["narrative/160000"] = dict(state="failed", error="timeout")
    stats = analysis_windows(run, "v")
    assert stats["status_conflict"] and not stats["complete"]
    assert stats["covered_ms"] == 220_000 and stats["gap_ms"] == 80_000
    assert stats["gaps"][0]["start_ms"] == 160_000 and stats["gaps"][0]["end_ms"] == 240_000


def test_short_and_missing_windows_leave_exact_uncovered_intervals(tmp_path):
    data = windows(tmp_path / "v")
    _, run, _ = data
    run["stages"]["narrative/0"]["data"]["duration_ms"] = 239_000
    del run["stages"]["narrative/240000"]
    summary = report([("v", save(data))])["totals"]["after"]
    assert summary["full_batches"] == 1 and summary["complete_full_batches"] == 0
    assert summary["analysis"]["status_conflicts"] == ["v"]
    assert summary["analysis"]["gap_ms"] == 61_000
    assert [g["state"] for g in summary["analysis"]["gaps"]] == ["short", "missing"]


@pytest.mark.parametrize("fault", ["duplicate", "overlap", "alias", "plan", "count", "out_of_range"])
def test_reject_ambiguous_overlapping_or_duplicate_window_evidence(tmp_path, fault):
    _, run, _ = windows(tmp_path / "v", split=True)
    stages = run["stages"]
    timings = run["snapshot"]["timings"]
    if fault == "duplicate":
        timings["split_windows"] *= 2
    elif fault == "overlap":
        stages["narrative/0"]["data"]["duration_ms"] = 240_000
    elif fault == "alias":
        stages["narrative/00"] = stages["narrative/0"]
    elif fault == "plan":
        stages["window_plan/0"]["split_ms"] += 1
    elif fault == "count":
        timings["window_count"] += 1
    elif fault == "out_of_range":
        stages["narrative/240000"]["data"]["duration_ms"] += 1
    with pytest.raises(ValueError):
        analysis_windows(run, "v")
