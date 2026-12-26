"""Audit analysis retries on fresh regression runs, offline.

python -m scripts.audit_windows --run series path/to/run --out windows.json
"""
import argparse
import json
from pathlib import Path

from scripts.compare_production import read
from scripts.report_production import _planned_windows, analysis_windows


def _count(values, key):
    n = values.get(key, 0)
    if type(n) is not int or n < 0:
        raise ValueError(f"Invalid {key} counter")
    return n


def windows(label, run):
    """Count a recovered window once, even across several kinds of retries."""
    if run.get("resumed") is not False or run.get("reused") != []:
        raise ValueError("Use fresh runs without restored checkpoints")
    coverage = analysis_windows(run, label)
    if coverage["complete"] is None:
        raise ValueError("No window history")
    stages = run["stages"]
    rows = []
    for start, end in _planned_windows(run).items():
        stage = stages.get(f"narrative/{start}", {})
        if stage.get("reused_from"):
            raise ValueError("Window reused from a different run")
        usage = stage.get("usage", {})
        requests = _count(usage, "requests")
        retries = _count(usage, "retries")
        attempts = _count(stage, "attempts")
        ready = stage.get("state") == "ready"
        covered = stage["data"]["duration_ms"] if ready else 0
        full = covered == end - start
        retried = retries > 0 or requests > 1 or attempts > 1
        if retried:
            outcome = "recovered" if full else "unresolved"
        elif not full:
            outcome = "gap"
        else:
            outcome = "first" if requests == 1 else "unknown"
        rows.append(dict(id=label, start_ms=start, end_ms=end, covered_ms=covered,
                         outcome=outcome, requests=requests, retries=retries, attempts=attempts,
                         invalid_schema=_count(usage, "invalid_schema"),
                         invalid_json=_count(usage, "invalid_json"), timeouts=_count(usage, "timeouts"),
                         elapsed_seconds=stage.get("elapsed_seconds")))
    if sum(r["covered_ms"] for r in rows) != coverage["covered_ms"]:
        raise ValueError("Inconsistent coverage")
    return rows


def summarize(rows):
    counts = {key: sum(r["outcome"] == key for r in rows)
              for key in ("first", "recovered", "unresolved", "gap", "unknown")}
    counts["retried"] = counts["recovered"] + counts["unresolved"]
    return dict(windows=len(rows), **counts,
                gap_ms=sum(r["end_ms"] - r["start_ms"] - r["covered_ms"] for r in rows),
                **{key: sum(r[key] for r in rows) for key in
                   ("requests", "retries", "invalid_schema", "invalid_json", "timeouts")})


def audit(runs):
    groups, items, labels, batches = [], [], set(), set()
    for name, folder in runs:
        label = name.strip()
        run = read(Path(folder) / "after.json")
        if not label or label in labels or not run["batch"] or run["batch"] in batches:
            raise ValueError("Provide unique labels and distinct batches")
        labels.add(label)
        batches.add(run["batch"])
        rows = windows(label, run)
        items.extend(rows)
        groups.append(dict(id=label, batch=run["batch"], merge_seconds=run["stages"]["merge"]["elapsed_seconds"],
                           **summarize(rows)))
    if not groups:
        raise ValueError("No runs")
    return dict(totals=summarize(items), groups=groups, items=items, notes=[
        "按最终窗口及其覆盖时长统计。重试后完整覆盖才计恢复。缺少请求记录的完整窗口单列 unknown。",
        "请求内重试和阶段重试可能同时出现。错误计数可重叠，不能将恢复直接归因于某条提示。",
        "elapsed_seconds 是阶段累计工作时间。并发阶段耗时不能直接相加作为生产时间。"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="append", nargs=2, required=True, metavar=("SERIES", "RUN"))
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    try:
        result = audit(args.run)
        raw = json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2)
        with args.out.open("x", encoding="utf8") as f:
            f.write(raw)
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as error:
        parser.error(str(error))
    print(json.dumps(result["totals"]))


if __name__ == "__main__":
    main()
