"""Sequential rollout gates consume real report_production summaries, without media or API calls."""
from datetime import datetime, timedelta, timezone
import json
import sys

import pytest

from scripts.assess_rollout import assess, main
from scripts.report_production import report
from test_report_production import save, windows


def sample(tmp_path, index, *, series="show", episode=1, seconds=1500, count=1):
    folder, run, audit = data = windows(tmp_path / f"batch{index}", count=count)
    run["names"] = [f"{series} - E{episode:02d}.mp4"]
    run["wall_seconds"] = seconds
    result = report([("same_label", save(data))])
    start = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(hours=index)
    result["totals"]["after"]["delivery"].update(
        start_local=start.isoformat(), finish_local=(start + timedelta(seconds=seconds)).isoformat())
    return result


def check(*reports, exclude=()):
    return assess(reports, exclude=exclude, expected=(1, 1, 1))


def test_new_episodes_count_toward_streak_but_not_new_titles(tmp_path):
    a = sample(tmp_path, 1)
    b = sample(tmp_path, 2, series="SHOW", episode=11)
    result = check(a, b)
    assert result["current_streak"] == result["longest_streak"] == 2
    assert result["known_series"] == result["new_series"] == 1
    assert result["all_series_distinct"] is False
    second = result["cohorts"][1]
    assert second["returning_series"] == ["show"] and second["repeated_names"] == []
    assert second["metrics"]["warnings"] == 1  # Advisory, no technical error.
    assert result["pooled"]["estimated_cny"] is None
    assert result["human_review"] == "not_assessed"
    old = check(b, exclude=[a])
    assert old["current_streak"] == 1 and old["new_series"] == 0
    assert old["cohorts"][0]["prior_series"] == ["show"]


@pytest.mark.parametrize("key", ["batch", "sha256"])
def test_duplicate_check_includes_exclusions_and_resets_streak(tmp_path, key):
    a = sample(tmp_path, 1)
    b = sample(tmp_path, 2, series="Other")
    if key == "batch":
        b["pairs"][0]["after"]["batch"] = a["pairs"][0]["after"]["batch"]
    else:
        b["pairs"][0]["sha256"] = [a["pairs"][0]["sha256"][0].upper()]
    for result in [check(a, b), check(b, exclude=[a])]:
        assert result["current_streak"] == 0
        assert "duplicate_" + key in result["cohorts"][-1]["issues"]
        assert result["pooled"] is None


def test_failed_cohort_stays_in_the_denominators(tmp_path):
    a, b, c = (sample(tmp_path, i, episode=i, seconds=1501 if i == 2 else 1500) for i in (1, 2, 3))
    # First passes 2/5, 1/4, 1/1. The pooled rate meets the threshold, the second cohort does not.
    for r, passes in [(a, [True, True, False, False, False]), (b, [True, False, False, False])]:
        group = r["pairs"][0]["after"]["screening"]
        first = group["items"][0]
        group["items"] = [dict(first, events=[str(i)], accepted=p) for i, p in enumerate(passes)]
        for summary in [group, r["totals"]["after"]["screening"]]:
            summary["first"].update(passed=sum(passes), reviewed=len(passes))
    result = check(a, b, c)
    assert result["current_streak"] == result["longest_streak"] == 1
    assert result["passed"] == 2
    assert result["pooled"]["first_rate"] == 0.4
    assert result["cohorts"][1]["issues"] == ["first_pass", "time"]
    assert result["cohorts"][0]["passed"]


@pytest.mark.parametrize("fault", ["missing", "wall", "qa", "analysis", "unknown", "not_fresh", "variant",
                                    "missing_variant", "invalid_hash", "wrong_total", "wrong_counts", "comparison"])
def test_fail_closed(tmp_path, fault):
    doc = sample(tmp_path, 1)
    totals = doc["totals"]["after"]
    pair = doc["pairs"][0]
    row = pair["after"]
    if fault == "missing":
        del totals["screening"]
    elif fault == "wall":
        totals["delivery"]["wall_seconds"] = None
    elif fault == "qa":
        totals["qa"]["passed"] = 1
    elif fault == "analysis":
        row["analysis"]["gap_ms"] = 1
    elif fault == "unknown":
        row["analysis"]["complete"] = None
    elif fault == "not_fresh":
        row["kind"] = "resumed"
    elif fault == "variant":
        row["variants"] = ["highlight"]
    elif fault == "missing_variant":
        del row["quality"]["items"][0]["files"]["prefixed"]
    elif fault == "invalid_hash":
        pair["sha256"] = ["bad"]
    elif fault == "wrong_total":
        totals["source_ms"] += 5
    elif fault == "wrong_counts":
        row["screening"]["first"]["passed"] = 3
    elif fault == "comparison":
        pair["before"] = {}
    result = check(doc)
    assert result["passed"] == 0 and result["cohorts"][0]["issues"]


def test_shortage_explicit_even_when_all_available_files_verified(tmp_path):
    doc = sample(tmp_path, 1, count=2)
    outcome = assess([doc], expected=(1, 1, 2))
    assert outcome["passed"] == 0
    assert outcome["pooled"]["fill_rate"] == 0.5
    assert "full" in outcome["cohorts"][0]["issues"]


def test_full_output_does_not_obscure_an_incomplete_task(tmp_path):
    doc = sample(tmp_path, 1)
    doc["pairs"][0]["after"]["state"] = "partial"
    cohort, = check(doc)["cohorts"]
    assert cohort["gates"]["full"] and not cohort["gates"]["completed"]
    assert not cohort["passed"] and cohort["issues"] == ["completed"]


def test_order_and_size(tmp_path):
    a, b = sample(tmp_path, 1), sample(tmp_path, 2)
    assert "order" in check(b, a)["cohorts"][1]["issues"]
    assert assess([a])["passed"] == 0
    assert check(a, b)["cohorts"][1]["repeated_names"]
    with pytest.raises(ValueError):
        check()


def test_cli_refuses_overwrite(tmp_path, monkeypatch):
    path, out = tmp_path / "production.json", tmp_path / "rollout.json"
    path.write_text(json.dumps(sample(tmp_path, 1)), encoding="utf8")
    monkeypatch.setattr(sys, "argv", ["assess", str(path), "--expected", "1", "1", "1", "--out", str(out)])
    main()
    assert json.loads(out.read_text(encoding="utf8"))["passed"] == 1
    with pytest.raises(SystemExit):
        main()
