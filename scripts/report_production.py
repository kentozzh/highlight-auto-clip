"""Report independent, fresh production batches. No baseline or media copies.

python -m scripts.report_production --run v1 outputs/round14/v1 --run v2 outputs/round14/v2 \
    --out outputs/round14/production.json

Keep the report next to its named run directories to use package_production.
"""
import argparse
from collections import Counter
import json
import math
from pathlib import Path
import re
from statistics import median

from clipper.batch import _WINDOW_MS
from clipper.timeline import Timeline
from scripts.check_catalog import _titles
from scripts.compare_production import _kind, collect, ratio, read, totals
from scripts.package_production import _inside, _VARIANTS, _WARNINGS


def _inputs(folder):
    run = read(_inside(folder, "after.json"))
    _inside(folder, "qa.json")
    snapshot = run["snapshot"]
    if (_kind(run, snapshot["timings"]) != "fresh" or snapshot["id"] != run["batch"]
            or snapshot["state"] not in {"completed", "partial", "failed"}
            or set(run["variants"]) != set(_VARIANTS)):
        raise ValueError(f"{folder}: require a fresh, finished production batch with both variants")
    wall = run.get("wall_seconds")
    if wall is not None and (not math.isfinite(wall) or wall < 0):
        raise ValueError("Invalid wall time")
    # Do not follow a copied report into another batch's original files.
    stages = run["stages"]
    source = _inside(folder, stages["merge"]["source"])
    sources = {_inside(folder, source if i == 1 else source.with_name(f"source-{i}.mp4"))
               for i in range(1, len(run["sha256"]) + 1)}
    stages["merge"]["source"] = str(source)
    for key, stage in stages.items():
        if key.startswith("export/") and stage.get("state") == "ready":
            path = _inside(folder, stage["path"])
            if path.suffix.lower() != ".mp4" or path in sources or _inside(folder, stage["source"]) != source:
                raise ValueError("Export must be a separate MP4 from this batch")
            stage.update(source=str(source), path=str(path))
    return run


def _selected(run, after):
    # A valid encoding alone does not establish that the selected edit was
    # screened. Bind each delivered highlight to a distinct accepted cut.
    stages = run["stages"]
    rows = stages.get("decision", {}).get("data", {}).get("highlights", [])
    checks = [v for k, v in stages.items() if k.startswith("review/") and v.get("state") == "ready"]
    accepted = [v for v, verdict in zip(checks, after["screening"]["items"], strict=True) if verdict["accepted"]]
    for rank, (row, saved) in enumerate(zip(rows, run["snapshot"]["highlights"], strict=True), 1):
        if saved["rank"] != rank or any(saved.get(k) != v for k, v in row.items()):
            raise ValueError(f"Decision differs from snapshot at rank {rank}")
        for i, stage in enumerate(accepted):
            if (stage["data"] == row["review"] and stage["events"] == row["event_ids"]
                    and stage.get("tail_check") == row.get("tail_check")
                    and all(stage.get(k, 0) == row.get(k, 0) for k in (
                        "start_ms", "end_ms", "duration_ms", "spans", "tail_hold_ms", "tail_fade_ms", "attenuation_db"))):
                accepted.pop(i)
                break
        else:
            raise ValueError(f"No matching accepted screening at rank {rank}")
    return rows


def _tails(rows):
    counts = Counter()
    for row in rows:
        check = row.get("tail_check") or {}
        if not check.get("checked"):
            counts["unchecked"] += 1
        elif check.get("kind") == "clean" and not check.get("warnings"):
            counts["clean"] += 1
            counts["corrected"] += int(bool(check.get("fixed_ms")))
        else:
            counts["flagged"] += 1
    return {key: counts[key] for key in ("clean", "corrected", "flagged", "unchecked")}


def _quality(record, rows):
    first = record["screening"]["first"]
    mismatch = first["reasons"].get("event_mismatch", 0)
    openings = [row["opening_check"] for row in rows if row.get("opening_check") is not None]
    titles = [row["title_check"] for row in rows if row.get("title_check") is not None]
    independent = sum(row["review"].get("requires_backstory") is False for row in rows)
    record["quality"].update(
        independent_clips=independent, independent_rate=ratio(independent, record["quality"]["reviewed"]),
        selected_tails=_tails(rows),
        related_clips=sum(any("相邻片段涉及同一冲突" in label for label in row["labels"]) for row in rows),
        semantic=dict(reviewed=len(rows), passed=len(rows), first_mismatches=mismatch,
                      first_mismatch_rate=ratio(mismatch, first["reviewed"]), reasons=first["reasons"]),
        opening_checks=len(openings), opening_risk_clips=sum(bool(x["risks"]) for x in openings),
        opening_risks=dict(Counter(code for x in openings for code in x["risks"])),
        title_checks=len(titles), titles_pending=sum(bool(x.get("needs_review")) for x in titles),
        title_risks=dict(Counter(code for x in titles for code in x.get("risk_codes", []))),
    )


def _planned_windows(run):
    """Rebuild the actual leaf intervals, replacing each split parent once."""
    stages = run["stages"]
    timings = run["snapshot"]["timings"]
    merge = stages["merge"]
    data = merge["data"]
    size = merge.get("context", {}).get("window_ms", _WINDOW_MS)
    if type(size) is not int or size <= 0:
        raise ValueError("Invalid analysis window size")
    end = data["ends"][-1]
    if "tracks" in data:
        windows = [(w.start_ms, w.end_ms) for w in Timeline.model_validate(data).windows(size)]
    else:
        windows = [(a, min(a+size, end)) for a in range(0, end, size)]
    splits = {}
    for start, cut, stop in timings.get("split_windows", []):
        if start in splits:
            raise ValueError("Duplicate analysis split")
        splits[start] = (cut, stop)
    for key, stage in stages.items():
        if key.startswith("window_plan/") and stage.get("state") == "ready":
            start = int(key.split("/")[1])
            plan = stage["split_ms"], stage["end_ms"]
            if key != f"window_plan/{start}" or splits.setdefault(start, plan) != plan:
                raise ValueError("Inconsistent analysis split")
    leaves = {}
    cursor = 0
    for a, b in windows:
        if a != cursor or b <= a:
            raise ValueError("Discontinuous or overlapping window plan")
        cursor = b
        if a in splits:
            cut, stop = splits.pop(a)
            if stop != b or type(cut) is not int or not a + 60_000 <= cut <= b - 60_000:
                raise ValueError("Invalid analysis split")
            leaves[a] = cut
            a = cut
        leaves[a] = b
    if splits or cursor != end or timings.get("window_count", len(leaves)) != len(leaves):
        raise ValueError("Analysis plan does not match timeline or window count")
    return leaves


def analysis_windows(run, label):
    """Audit a single log, including retries, independently of the fresh-run gate."""
    stages, snapshot = run["stages"], run["snapshot"]
    source_ms = stages["merge"]["data"]["ends"][-1]
    logged = {k: v for k, v in stages.items() if k.startswith("narrative/")}
    # Old reports can have model counters but no individual checkpoint history.
    if not logged and not any(k.startswith("window_plan/") for k in stages):
        return dict(source_ms=source_ms, total_windows=snapshot["timings"].get("window_count"),
                    successful_windows=None, failed_windows=None, covered_ms=None, gap_ms=None, gaps=[],
                    coverage_rate=None, complete=None, status_conflict=None)
    plan = _planned_windows(run)
    gaps = []
    for start, end in plan.items():
        stage = logged.pop(f"narrative/{start}", {})
        state = stage.get("state", "missing")
        if state == "ready":
            duration = stage["data"]["duration_ms"]
            if type(duration) is not int or not 0 < duration <= end-start:
                raise ValueError(f"Invalid or overlapping analysis at {start}")
            start += duration
            if start == end:
                continue
            state = "short"
        gaps.append(dict(id=label, start_ms=start, end_ms=end, duration_ms=end-start,
                         state=state, error=stage.get("error")))
    if logged:
        raise ValueError(f"Unplanned or duplicate analysis windows: {sorted(logged)}")
    gap_ms = sum(g["duration_ms"] for g in gaps)
    return dict(source_ms=source_ms, total_windows=len(plan), successful_windows=len(plan)-len(gaps),
                failed_windows=sum(g["state"] == "failed" for g in gaps), covered_ms=source_ms-gap_ms,
                gap_ms=gap_ms, gaps=gaps, coverage_rate=ratio(source_ms-gap_ms, source_ms), complete=not gaps,
                status_conflict=snapshot["state"] == "completed" and bool(gaps))


def _analysis_summary(records):
    rows = [r["analysis"] for r in records]
    unknown = [r["id"] for r in records if r["analysis"]["complete"] is None]
    incomplete = any(r["complete"] is False for r in rows)
    result = dict(unknown_batches=unknown, complete=False if incomplete else None if unknown else True,
                  status_conflicts=[r["id"] for r in records if r["analysis"]["status_conflict"]],
                  gaps=[gap for r in rows for gap in r["gaps"]])
    for key in ("total_windows", "successful_windows", "failed_windows", "source_ms", "covered_ms", "gap_ms"):
        result[key] = sum(r[key] for r in rows) if all(r[key] is not None for r in rows) else None
    result["coverage_rate"] = ratio(result["covered_ms"], result["source_ms"]) if not unknown else None
    return result


def _warnings(pairs):
    for pair in pairs:
        for item in pair["after"]["quality"]["items"]:
            for variant, file in item["files"].items():
                codes = file["warnings"]
                if codes:
                    yield dict(id=pair["id"], rank=item["rank"], title=item["title"], variant=variant,
                               warnings=codes, messages=[_WARNINGS.get(code, code) for code in codes])


def report(groups):
    pairs, intervals, selected, screened = [], [], [], []
    labels, batches, runs, hashes, titles = set(), set(), set(), set(), set()
    for label, directory in groups:
        if (not re.fullmatch(r"[\w-]+", label) or label.casefold() in labels
                or re.fullmatch(r"CON|PRN|AUX|NUL|COM\d|LPT\d", label, re.I)):
            raise ValueError(f"Invalid or duplicate group: {label}")
        folder = Path(directory).resolve(strict=True)
        run = _inputs(folder)
        series = set(_titles(run["names"]))
        if (run["batch"] in batches or run["run_id"] in runs or hashes.intersection(run["sha256"])
                or len(set(run["sha256"])) != len(run["sha256"]) or titles.intersection(series) or len(series) > 1):
            raise ValueError(f"{label}: duplicate batch, source or series, or mixed series")
        labels.add(label.casefold())
        batches.add(run["batch"])
        runs.add(run["run_id"])
        hashes.update(run["sha256"])
        titles.update(series)
        after, interval = collect(label, folder, run)
        after["analysis"] = analysis_windows(run, label)
        after["full"] = after["selected"] == after["target"]
        after["complete_full"] = (after["full"] and after["state"] == "completed" and after["qa"]["verified"]
                                  and after["analysis"]["complete"])
        rows = _selected(run, after)
        checks = [v for k, v in run["stages"].items() if k.startswith("review/") and v["state"] == "ready"]
        after["screening"]["preview_tails"] = _tails(checks)
        screened.extend(checks)
        _quality(after, rows)
        selected.extend(rows)
        intervals.append(interval)
        # package_production consumes this exact after.qa and quality.items.
        pairs.append(dict(id=label, title=after["title"], names=run["names"], sha256=run["sha256"], after=after))

    if not pairs:
        raise ValueError("At least one run is required")
    records = [p["after"] for p in pairs]
    summary = totals(records, intervals)
    summary["screening"]["preview_tails"] = _tails(screened)
    _quality(summary, selected)
    full = sum(r["full"] for r in records)
    complete = sum(r["complete_full"] is True for r in records)
    rate = ratio(complete, len(records)) if all(r["complete_full"] is not None for r in records) else None
    summary.update(analysis=_analysis_summary(records), full_batches=full, full_batch_rate=ratio(full, len(records)),
                   complete_full_batches=complete, complete_full_batch_rate=rate,
                   short_batches=[{k: r[k] for k in ("id", "target", "selected", "state", "error", "shortage_reason")}
                                  for r in records if r["selected"] < r["target"]])
    times = [r["delivery"]["wall_seconds"] for r in records if r["delivery"]["wall_seconds"] is not None]
    summary["delivery"].update(timed_batches=len(times), median_wall_seconds=round(median(times), 3) if times else None,
                               min_wall_seconds=min(times, default=None), max_wall_seconds=max(times, default=None))
    summary["qa"]["warning_files"] = list(_warnings(pairs))
    return dict(pairs=pairs, totals=dict(after=summary), notes=[
        "各剧均为独立全新批次。使用 pairs[].after 供交付脚本读取，未建立新旧配对。",
        "足额率按达到目标的剧数除以总剧数。交付率按实际入选高光数除以总目标，两种版本分别验收。",
        "完整足额另要求批次完成、全部成片验收通过且分析覆盖整条时间线。缺少窗口历史时不推定成功，未确认的覆盖率留空。",
        "分片后仅统计子窗口。时长覆盖率按有效分析毫秒数除以素材总毫秒数，缺口以各剧源时间线标注。",
        "独立理解条数统计复核中明确标记无需前情的入选高光，比例以有前情判定的高光为分母。",
        "首审按剧、事件组和锚点识别首次有效复核，复剪和网络重试另计。首审拒绝原因可重叠，获准候选可能未入选。",
        "语义通过数只统计找到对应获准复核的成片。开场评分和前情依赖来自入选片段的模型复核，不能代表观众留存。",
        "送审片尾与最终入选片尾分别统计。修正并复查通过计入正常，缺少本地探测记录计入未检查。相邻冲突数仅统计带提示的后续片段。",
        "单批耗时分布基于已记录的墙钟。组合墙钟按原始事件日志创建时刻估算，含批间空档，缺少依据时不推算并行耗时。",
        "传输按十进制 MB 和各任务活动上传时长之和计算。传输重试单计断连，模型重试另计。费用依报告用量和单价估算。"
    ])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="append", nargs=2, required=True, metavar=("SERIES", "DIR"))
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.out.suffix.lower() != ".json" or args.out.exists():
        parser.error("Use a new JSON output path")
    try:
        result = report(args.run)
        payload = json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        parser.error(str(exc))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("x", encoding="utf8") as stream:
        stream.write(payload)
    summary = result["totals"]["after"]
    print(json.dumps({k: summary[k] for k in ("batches", "full_batches", "target", "selected", "files")}))


if __name__ == "__main__":
    main()
