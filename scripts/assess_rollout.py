"""Assess consecutive fresh production reports in launch order, entirely offline.

python -m scripts.assess_rollout A/production.json B/production.json \
    --exclude previous/production.json --out rollout.json

One production.json is one timed cohort. Repeated titles are distinguished
from repeated inputs. This reads verified summaries, never the underlying files.
"""
import argparse
from collections import Counter
from datetime import datetime
import json
import math
from pathlib import Path
import re

from scripts.check_catalog import _titles
from scripts.compare_production import quality, ratio, read, total_or_none


_DEFAULT = 3, 30, 10


def _identity(report):
    batches, hashes, titles, names = Counter(), Counter(), Counter(), Counter()
    for pair in report["pairs"]:
        group, files, digests = pair["after"], pair["names"], pair["sha256"]
        batch = group["batch"]
        if (not isinstance(batch, str) or not batch.strip() or not files
                or len(files) != group["episodes"] or len(digests) != len(files)
                or any(not re.fullmatch("[0-9a-fA-F]{64}", s) for s in digests)):
            raise ValueError("Missing or invalid batch or episode identity")
        batches[batch] += 1
        hashes.update(s.lower() for s in digests)
        # Numeric filenames alone do not establish a title or episode identity.
        series = set(_titles(files))
        if len(series) > 1:
            raise ValueError("Mixed series in one group")
        titles.update(series)
        names.update(Path(n).name.casefold() for n in files if list(_titles([n])))
    if not batches:
        raise ValueError("No groups")
    return batches, hashes, titles, names


def _metrics(groups):
    """Pool the raw counts and item scores, including the failed cohorts."""
    def total(key, section=None):
        rows = ((g.get(section) or {}) for g in groups) if section else groups
        return total_or_none(row.get(key) for row in rows)

    target, selected = total("target"), total("selected")
    first = [x for g in groups for x in g["screening"]["items"] if x["attempt"] == 1]
    passed = sum(x["accepted"] for x in first)
    mismatch = sum("event_mismatch" in x["reasons"] for x in first)
    audio = sum("abrupt_audio" in x["reasons"] for x in first)
    items = [x for g in groups for x in g["quality"]["items"]]
    q = quality(items)
    source, covered = total("source_ms"), total("covered_ms", "analysis")
    cost = total("estimated_cny", "usage")
    return dict(groups=len(groups), episodes=total("episodes"), source_ms=source, covered_ms=covered,
                coverage_rate=ratio(covered, source) if covered is not None else None,
                target=target, selected=selected, fill_rate=ratio(selected, target), files=total("files"),
                verified_files=total("passed", "qa"), warnings=total("warnings", "qa"),
                first_reviewed=len(first), first_passed=passed, first_rate=ratio(passed, len(first)),
                first_mismatches=mismatch, first_mismatch_rate=ratio(mismatch, len(first)),
                first_audio=audio, first_audio_rate=ratio(audio, len(first)),
                scored=q["scored"], score_mean=q["score_mean"], opening_mean=q["opening_mean"],
                conflict_mean=q["conflict_mean"], ending_mean=q["ending_mean"],
                model_reviewed=q["reviewed"], independent=q["reviewed"]-q["requires_backstory"],
                independent_rate=ratio(q["reviewed"]-q["requires_backstory"], q["reviewed"]),
                requests=total("requests", "usage"), retries=total("retries", "usage"),
                timeouts=total("timeouts", "usage"), metered_requests=total("metered_requests", "usage"),
                estimated_cny=round(cost, 7) if cost is not None else None,
                per_selected_cny=ratio(cost, selected) if cost is not None else None,
                transfer_bytes=total("sent", "transfer"), disconnect_retries=total("retries", "transfer"))


def _verify(row, metrics):
    # A missing or contradictory denominator must never yield a green check.
    for key in ("episodes", "source_ms", "target", "selected", "files"):
        if type(row[key]) is not int or row[key] < 0 or row[key] != metrics[key]:
            raise ValueError(f"Inconsistent {key}")
    first = row["screening"]["first"]
    for k in ("reviewed", "passed"):
        if type(first[k]) is not int or first[k] != metrics["first_" + k]:
            raise ValueError(f"Inconsistent first {k}")


def _complete(row):
    a = row["analysis"]
    return (a["complete"] is True and a["source_ms"] == a["covered_ms"] == row["source_ms"] > 0
            and a["gap_ms"] == a["failed_windows"] == 0 and not a["gaps"]
            and a["total_windows"] == a["successful_windows"] > 0)


def _technical(row):
    q = row["qa"]
    return (q["verified"] is True and q["failed"] == 0
            and q["decoded"] == q["passed"] == q["planned_exports"] == row["files"] == 2*row["selected"] > 0
            and type(q["warnings"]) is int and 0 <= q["warnings"] <= row["files"])


def _both_variants(group):
    if sorted(group["variants"]) != ["highlight", "prefixed"]:
        return False
    return all(set(item["files"]) == {"highlight", "prefixed"}
               and all(f["passed"] is True for f in item["files"].values())
               for item in group["quality"]["items"])


def _check(report, expected, previous_end, result):
    if "before" in report["totals"] or any("before" in p for p in report["pairs"]):
        raise ValueError("Use report_production output, not a comparison")
    groups = [p["after"] for p in report["pairs"]]
    summary = report["totals"]["after"]
    if summary["batches"] != len(groups) or any(g["kind"] != "fresh" for g in groups):
        raise ValueError("Require fresh groups")
    for g in groups:
        if (g["target"] <= 0 or not 0 <= g["selected"] <= g["target"]
                or len(g["quality"]["items"]) != g["selected"]
                or any(type(x["accepted"]) is not bool or type(x["attempt"]) is not int or x["attempt"] < 1
                       for x in g["screening"]["items"])):
            raise ValueError("Invalid selection or screening records")
        _verify(g, _metrics([g]))
    metrics = result["metrics"] = _metrics(groups)
    _verify(summary, metrics)
    all_rows = groups + [summary]
    delivery = summary["delivery"]
    wall = result["wall_seconds"] = delivery["wall_seconds"]
    start = datetime.fromisoformat(delivery["start_local"])
    end = datetime.fromisoformat(delivery["finish_local"])
    if (start.utcoffset() is None or end.utcoffset() is None or type(wall) not in (float, int)
            or not math.isfinite(wall) or wall <= 0 or abs((end-start).total_seconds()-wall) > .002):
        raise ValueError("Missing or inconsistent delivery clock")
    result.update(start_local=start.isoformat(), finish_local=end.isoformat())
    gates = dict(
        size=(len(groups), metrics["episodes"], metrics["target"]) == expected,
        order=previous_end is None or previous_end <= start,
        coverage=all(_complete(r) for r in all_rows),
        full=all(g["selected"] == g["target"] for g in groups),
        completed=all(g["state"] == "completed" for g in groups),
        technical=all(_technical(r) for r in all_rows) and all(_both_variants(g) for g in groups),
        first_pass=metrics["first_reviewed"] > 0 and metrics["first_passed"]*5 >= metrics["first_reviewed"]*2,
        time=wall <= 1500,
    )
    result["gates"] = gates
    result["issues"].extend(key for key, ok in gates.items() if not ok)
    return groups, end


def assess(reports, *, exclude=(), expected=_DEFAULT):
    if not reports or len(expected) != 3 or any(type(n) is not int or n < 1 for n in expected):
        raise ValueError("Specify reports and a positive group, episode and highlight count")
    seen_batches, seen_hashes, prior_titles, seen_names = set(), set(), set(), set()
    for report in exclude:
        for seen, incoming in zip((seen_batches, seen_hashes, prior_titles, seen_names), _identity(report)):
            seen.update(incoming)
    cohorts, groups, titles = [], [], Counter()
    previous_end = None
    streak = longest = passed = 0
    poolable = True
    for index, report in enumerate(reports, 1):
        issues = []
        row = dict(index=index, issues=issues)
        try:
            batches, hashes, series, names = _identity(report)
            for key, incoming, seen in (("batch", batches, seen_batches), ("sha256", hashes, seen_hashes)):
                if seen.intersection(incoming) or max(incoming.values()) > 1:
                    issues.append("duplicate_" + key)
                    poolable = False
                seen.update(incoming)
            row.update(series=sorted(series), returning_series=sorted(titles.keys() & series.keys()),
                       prior_series=sorted(prior_titles.intersection(series)),
                       repeated_names=sorted(seen_names.intersection(names)))
            titles.update(series)
            seen_names.update(names)
            records, end = _check(report, tuple(expected), previous_end, row)
            groups.extend(records)
            previous_end = max(previous_end, end) if previous_end else end
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as error:
            issues.append("insufficient_evidence")
            row["detail"] = str(error)
            poolable = False
        streak = 0 if issues else streak + 1
        longest = max(streak, longest)
        passed += int(not issues)
        row.update(passed=not issues, streak=streak)
        cohorts.append(row)
    identified = sum(titles.values()) == len(groups) and all("insufficient_evidence" not in r["issues"] for r in cohorts)
    return dict(expected=dict(groups=expected[0], episodes=expected[1], target=expected[2],
                              min_first_rate=.4, max_wall_seconds=1500),
                cohorts=cohorts, passed=passed, current_streak=streak, longest_streak=longest,
                known_series=len(titles), new_series=len(titles.keys()-prior_titles),
                all_series_distinct=len(titles) == len(groups) if identified else None,
                pooled=_metrics(groups) if poolable else None, human_review="not_assessed", notes=[
                    "按输入顺序逐批检查原始生产报告。耗时计至双版导出，不含事后技术验收和审片。",
                    "剧名按明确集号后缀识别。不同集可计连续通过，同剧只计一次。历史查重仅涵盖传入的排除报告。",
                    "按原始条数加权汇总，含不达标批次。批次或文件重复、关键证据不全时不合并。费用只按有记录的用量估算。",
                    "技术提示保留供编辑复看。评分与前情依赖来自模型，未对真人观感或自动发布作出判断。"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", nargs="+", type=Path)
    parser.add_argument("--exclude", action="append", type=Path, default=[])
    parser.add_argument("--expected", nargs=3, type=int, default=_DEFAULT, metavar=("GROUPS", "EPISODES", "TARGET"))
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    try:
        result = assess([read(p) for p in args.reports], exclude=[read(p) for p in args.exclude],
                        expected=args.expected)
        for cohort, path in zip(result["cohorts"], args.reports):
            cohort["report"] = str(path)
        result["excluded_reports"] = list(map(str, args.exclude))
        payload = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
        with args.out.open("x", encoding="utf8") as f:
            f.write(payload)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        parser.error(str(error))
    summary = {k: result[k] for k in ("passed", "current_streak", "known_series", "new_series")}
    print(json.dumps(dict(**summary, issues=[c["issues"] for c in result["cohorts"]])))


if __name__ == "__main__":
    main()
