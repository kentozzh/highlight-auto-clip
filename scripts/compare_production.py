"""Compare verified production runs offline.

python -m scripts.compare_production --pair SHOW OLD_DIR NEW_DIR [--pair ...] --out comparison.json
Each directory contains after.json and qa.json. Keep the original events.jsonl
for parallel wall time. No additional model calls, rendering or review.
"""
import argparse
import sys
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import re
from statistics import mean, median

from clipper.batch import _digest
from clipper.selection import Screening
from scripts.check_catalog import _check, _hash

LIVE = {"fresh", "reused_windows"}
EDIT_KEYS = ("start_ms", "end_ms", "duration_ms", "spans", "omissions", "pacing_removed_ms",
             "restored_ms", "restored_reason", "tail_hold_ms", "tail_fade_ms", "attenuation_db")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def ratio(a, b):
    return round(a/b, 6) if b else None


def local_time(stamp):
    return datetime.fromtimestamp(stamp).astimezone().isoformat(timespec="milliseconds")


def sums(rows):
    total = Counter()
    for row in rows:
        total.update(row)
    return dict(total)



def total_or_none(values):
    values = list(values)
    return sum(values) if None not in values else None


def _kind(run, timings):
    mode = run.get("mode")
    if (mode in {"supplement", "supplemental", "repair"} or run.get("supplement")
            or run["batch"].endswith(("-repair", "-supplement"))):
        return "supplement"
    if (run.get("cloud_calls") == 0 or run.get("model_calls") == 0 or run["batch"].endswith("-offline")
            or mode in {"legacy_single", "offline", "replay"}):
        return "offline"
    reused = set(run.get("reused", []))
    reused.update(k for k, stage in run["stages"].items() if stage.get("reused_from"))
    if (run.get("resumed") or run.get("previous_wall_seconds") or timings.get("review_cache_hits")
            or any(k != "merge" and not k.startswith("narrative/") for k in reused)):
        return "resumed"
    usage = timings.get("model_usage", {})
    if mode not in {None, "fresh", "live", "reused_windows"} or not run.get("run_id"):
        return "unknown"
    if not all(usage.get(phase, {}).get("requests", 0) for phase in ("ranking", "review")):
        return "unknown"
    if mode == "reused_windows" or reused or timings.get("cached_windows"):
        return "reused_windows"
    return "fresh" if usage.get("analysis", {}).get("requests", 0) else "unknown"


def validate(run, audit):
    """Reuse the catalog's file, frame and cut validation for every delivered file."""
    stages, target, variants = run["stages"], run["count"], run["variants"]
    snap, qa = run.get("snapshot", {}), audit["summary"]
    decision = stages.get("decision", {}).get("data", {})
    if "highlights" not in decision and not (snap.get("state") == "failed" and snap.get("ready_count") == 0
                                             and snap.get("error")):
        raise ValueError("Missing decision without evidence of a failed run")
    items = decision.get("highlights", [])
    ends = stages["merge"]["data"]["ends"]
    count, files = len(items), len(items) * len(variants)
    if (not run["batch"] or run["batch"] != audit["batch"] or run.get("synthetic")
            or run.get("mode") in {"synthetic", "fixture", "stress"}):
        raise ValueError("Mismatched QA batch or synthetic input")
    if (not run["names"] or len(ends) != len(run["names"]) or len(run["sha256"]) != len(ends)
            or any(b <= a for a, b in zip([0] + ends, ends)) or target <= 0 or count > target
            or not variants or len(set(variants)) != len(variants) or not set(variants) <= {"highlight", "prefixed"}):
        raise ValueError("Invalid source list, timeline, target or variants")
    if (snap.get("ready_count", files) != files or snap.get("highlight_count", target) != target
            or set(snap.get("variants", variants)) != set(variants)
            or len(snap.get("highlights", items)) != count
            or (snap.get("state") == "completed" and count < target)):
        raise ValueError("Snapshot does not match the decision")
    expected = dict(requested=target, selected=count, planned_exports=files, passed=files, decoded=files,
                    failed=0, warnings=sum(bool(row["warnings"]) for row in audit["outputs"]))
    if (any(qa.get(k) != v for k, v in expected.items()) or len(audit["outputs"]) != files
            or any(row.get("errors") for row in audit["outputs"])):
        raise ValueError("Incomplete or inconsistent technical audit")
    if count:
        if _check(run, audit)["verified_files"] != files:
            raise ValueError("Technical verification requires decoded outputs, source frames and all boundaries")
        # New exports bind the technical audit to the actual file bytes.
        # Older checkpoints only have the fingerprint checked above.
        for row in audit["outputs"]:
            key = f"export/{row['rank']}/{row['variant']}"
            stage = stages[key]
            if "sha256" in stage:
                path = Path(stage["path"])
                if (("size_bytes" in stage and path.stat().st_size != stage["size_bytes"])
                        or _hash(path) != stage["sha256"]):
                    raise ValueError(f"Export size or SHA-256 mismatch at {key}")
    else:
        # verify_outputs emits an empty audit for an exhausted candidate pool.
        if (snap.get("state") not in {"failed", "partial"}
                or any(k.startswith("export/") and s.get("state") == "ready" for k, s in stages.items())):
            raise ValueError("Unexpected empty delivery")
        source = Path(stages["merge"]["source"])
        for i, digest in enumerate(run["sha256"], 1):
            if _hash(source if i == 1 else source.with_name(f"source-{i}.mp4")) != digest:
                raise ValueError(f"Source SHA-256 mismatch at episode {i}")
    return items


def summary(rows):
    accepted = sum(row["accepted"] for row in rows)
    prices = [row["estimated_cny"] for row in rows]
    backstory = sum(r["requires_backstory"] for r in rows)
    return dict(requires_backstory=backstory, backstory_rate=ratio(backstory, len(rows)),
                reviewed=len(rows), passed=accepted, rejected=len(rows)-accepted, pass_rate=ratio(accepted, len(rows)),
                requests=sum(r["requests"] for r in rows),
                metered_requests=sum(r["metered_requests"] for r in rows),
                reported_tokens=sum(r["reported_tokens"] for r in rows),
                estimated_cny=round(sum(prices), 7) if all(p is not None for p in prices) else None,
                sum_stage_seconds=round(sum(r["stage_seconds"] for r in rows), 3),
                reasons=dict(Counter(reason for row in rows for reason in row["reasons"])))


def screening(rows):
    first = [r for r in rows if r["attempt"] == 1]
    repeat = [r for r in rows if r["attempt"] > 1]
    passed = {(r["id"], tuple(r["events"]), r["anchor_id"]) for r in rows if r["accepted"]}
    return dict(first=summary(first), repeat=summary(repeat), all=summary(rows),
                candidates_passed=len(passed), candidate_pass_rate=ratio(len(passed), len(first)),
                anchor_unknown=sum(r["anchor_id"] is None for r in rows))



def reviews(label, stages, timings):
    # SQLite rowid order is preserved by regress_batch. A checkpoint key
    # identifies one cut, even across repeated log entries or HTTP retries.
    origins = {}
    for group in ("candidates", "window_reserves", "reserves"):
        for pick in stages.get(group, {}).get("data", {}).get("highlights", []):
            origins.setdefault(pick["anchor_id"], group)
    rows, attempts = [], Counter()
    for key, stage in stages.items():
        if not key.startswith("review/") or stage.get("state") != "ready":
            continue
        ids = tuple(stage["events"])
        edit = {k: stage[k] for k in EDIT_KEYS if k in stage}
        anchor = stage.get("anchor_id")
        if not anchor:
            # Legacy checkpoints omitted the anchor. Match Batch._review_key
            # against the actual nominations, never collapse distinct anchors.
            anchor = next((a for a in origins if "review/" + _digest([ids, a, edit]) == key), None)
        if not anchor or not ids:
            raise ValueError(f"{label}: cannot identify candidate for {key}")
        attempts[ids, anchor] += 1
        verdict = Screening.model_validate(stage["data"])
        counters = stage.get("usage", {})
        rate = (timings.get("model_cost") or {}).get("cny_per_million")
        estimated = None
        if rate and counters.get("metered_requests"):
            cached = counters.get("cached_tokens", 0)
            estimated = round(((counters.get("prompt_tokens", 0)-cached)*rate["input"] + cached*rate["cached"]
                               + counters.get("completion_tokens", 0)*rate["output"])/1e6, 7)
        rows.append(dict(id=label, events=ids, anchor_id=anchor, origin=origins.get(anchor),
                         attempt=attempts[ids, anchor], accepted=verdict.accepted,
                         requires_backstory=verdict.requires_backstory,
                         stage_seconds=stage.get("elapsed_seconds", 0), requests=counters.get("requests", 0),
                         metered_requests=counters.get("metered_requests", 0), estimated_cny=estimated,
                         reported_tokens=counters.get("total_tokens", 0),
                         reasons=verdict.rejection_reasons, start_ms=edit["start_ms"], end_ms=edit["end_ms"],
                         duration_ms=edit["duration_ms"], tail_fade_ms=edit.get("tail_fade_ms", 0),
                         attenuation_db=edit.get("attenuation_db", 0), tail_hold_ms=edit.get("tail_hold_ms", 0)))
    logged = timings.get("screenings")
    check = summary(rows)
    if logged and logged != dict(accepted=check["passed"], rejected=check["rejected"], reasons=check["reasons"]):
        raise ValueError(f"{label}: checkpoints and screening counts differ")
    return rows


def quality(items):
    scores = [c["score"] for c in items if c["score"] is not None]
    reviews = [c for c in items if c["requires_backstory"] is not None]
    needs = sum(c["requires_backstory"] for c in reviews)
    result = dict(score_mean=round(mean(scores), 2) if scores else None,
                  score_median=median(scores) if scores else None, score_min=min(scores, default=None),
                  score_max=max(scores, default=None), scores=scores, scored=len(scores),
                  labels=dict(Counter(t for c in items for t in c["labels"])),
                  flagged_clips=sum(bool(c["labels"]) for c in items),
                  reviewed=len(reviews), requires_backstory=needs, backstory_rate=ratio(needs, len(reviews)),
                  warnings=dict(Counter(w for c in items for f in c["files"].values() for w in f["warnings"])),
                  duration_ms=sum(c["duration_ms"] for c in items))
    for k in ("opening", "conflict", "ending"):
        values = [c[k] for c in items if c[k] is not None]
        result[k + "_mean"] = round(mean(values), 2) if values else None
    return result



def clips(label, highlights, audit, stages=None):
    by_rank = {(o["rank"], o["variant"]): o for o in audit["outputs"]}
    result = []
    for rank, item in enumerate(highlights, 1):
        review = item.get("review") or {}
        files = {mode: dict(path=row["path"], warnings=row["warnings"], passed=row["passed"])
                 for (n, mode), row in by_rank.items() if n == rank}
        if stages is not None:
            for mode, details in files.items():
                export = stages[f"export/{rank}/{mode}"]
                if "sha256" in export:
                    details["sha256"] = export["sha256"]
        result.append(dict(id=label, rank=rank, title=item.get("title"), files=files,
                           score=item.get("quality_score"), labels=item.get("labels", []),
                           duration_ms=item.get("duration_ms", item["end_ms"] - item["start_ms"]),
                           **{k: item.get(k) for k in ("event_ids", "anchor_id", "first_episode", "last_episode",
                                                       "start_ms", "end_ms", "tail_fade_ms", "attenuation_db")},
                           **{k: review.get(k) for k in ("opening", "conflict", "ending", "requires_backstory")}))
    return result


def usage(timings, selected, kind):
    phases = timings.get("model_usage", {})
    costs = timings.get("model_cost") or {}
    if kind == "offline":
        phases, costs = {}, {}
    value = costs.get("estimated_cny")
    counters = sums(phases.values()) or dict(requests=0, retries=0, total_tokens=0)
    return dict(**counters, phases=phases, estimated_cny=value,
                per_selected_cny=ratio(value, selected) if value is not None else None,
                model=costs.get("model"), rates=costs.get("cny_per_million"), phase_cny=costs.get("phase_cny"))


def read_events(folder, run):
    path = folder / "events.jsonl"
    if not path.is_file() or not run.get("run_id"):
        return [], None
    log = [json.loads(line) for line in path.read_text(encoding="utf8").splitlines() if line.strip()]
    events = [e for e in log if e["run_id"] == run["run_id"]]
    if (not events or events[-1]["stage"] != "result" or events[-1]["state"] != run["snapshot"]["state"]
            or (len(events) != len(log) and not run.get("resumed"))):
        raise ValueError(f"{folder}: mixed or incomplete event log")
    stat = path.stat()
    # On Unix ctime is the last metadata change, not file creation.
    birth = getattr(stat, "st_birthtime", stat.st_ctime if sys.platform == "win32" else None)
    start = birth - events[0]["seconds"] if birth and len(events) == len(log) else None
    return events, start


def delivery(run, events, start):
    t = run.get("snapshot", {}).get("timings", {})
    wall = run.get("wall_seconds")
    def ready(mode):
        return [e["seconds"] for e in events if e["state"] == "ready"
                and e["stage"].startswith("export/") and e["stage"].endswith("/" + mode)]
    h, p = ready("highlight"), ready("prefixed")
    return dict(start_local=local_time(start) if start else None,
                finish_local=local_time(start+wall) if start and wall is not None else None,
                wall_seconds=round(wall, 3) if wall is not None else None, first_highlight_seconds=min(h, default=None),
                highlight_seconds=max(h, default=None), prefixed_seconds=max(p, default=None),
                **{k:t.get(k) for k in ("analysis_wall_seconds", "selection_wall_seconds", "publish_wall_seconds",
                                        "extra_review_seconds", "exports", "prefetch", "screenings", "priority",
                                        "contenders","window_count","cached_windows","duplicate_events_skipped",
                                        "guarded_tails","audio_fades","gain_reductions","setup_trims","restored_ms")})



def collect(label, folder, run):
    audit = read(folder / "qa.json")
    highlights = validate(run, audit)
    snapshot = run.get("snapshot", {})
    t = snapshot.get("timings", {})
    kind = _kind(run, t)
    items = clips(label, highlights, audit, run["stages"])
    target, selected = run["count"], len(items)
    events, start = read_events(folder, run)
    interval = (start, start + run["wall_seconds"]) if start and run.get("wall_seconds") is not None else None
    checks = reviews(label, run["stages"], t) if kind in LIVE else []
    transfer = run.get("transfer")
    if transfer:
        mb = transfer["sent"] / 1e6
        transfer = dict(transfer, sent_mb=round(mb, 3), average_mb_s=ratio(mb, transfer["active_seconds"]))
    title = re.sub(r"\s*-\s*E\d+\.mp4$", "", run["names"][0], flags=re.I)
    return dict(id=label, title=title, kind=kind, batch=run["batch"], state=snapshot.get("state", kind),
                error=snapshot.get("error"),
                shortage_reason=run["stages"].get("decision", {}).get("data", {}).get("shortage_reason"),
                episodes=len(run["names"]), target=target, selected=selected, fill_rate=ratio(selected, target),
                files=len(audit["outputs"]), variants=run["variants"],
                source_ms=run["stages"]["merge"]["data"]["ends"][-1],
                screening=dict(**screening(checks), items=checks), quality=dict(**quality(items), items=items),
                delivery=delivery(run, events, start), usage=usage(t, selected, kind),
                transfer=transfer, qa=dict(**audit["summary"], verified=bool(selected))), interval


def combined_delivery(intervals, runs):
    total = total_or_none(r["delivery"]["wall_seconds"] for r in runs)
    if None in intervals:
        return dict(sum_wall_seconds=total, wall_seconds=total if len(runs) == 1 else None,
                    active_seconds=None, idle_seconds=None, peak_concurrent=None, overlap_seconds=None,
                    start_local=None, finish_local=None, last_highlight_seconds=None)
    # Sweep endpoints rather than summing overlapping wall times.
    endpoints = sorted((stamp, delta) for a,b in intervals for stamp,delta in ((a,1),(b,-1)))
    active = peak = 0
    start = previous = endpoints[0][0]
    end = endpoints[-1][0]
    seconds = Counter()
    for stamp, delta in endpoints:
        seconds[active] += stamp - previous
        active += delta
        peak = max(peak, active)
        previous = stamp
    last_highlight = max((a + r["delivery"]["highlight_seconds"] for (a,_), r in zip(intervals, runs, strict=True)
                          if r["delivery"]["highlight_seconds"] is not None), default=None)
    return dict(start_local=local_time(start), finish_local=local_time(end), wall_seconds=round(end-start, 3),
                active_seconds=round(end-start-seconds[0], 3), idle_seconds=round(seconds[0], 3),
                overlap_seconds=round(sum(v for k,v in seconds.items() if k >= 2), 3), peak_concurrent=peak,
                sum_wall_seconds=round(sum(b-a for a,b in intervals), 3),
                last_highlight_seconds=round(last_highlight-start, 3) if last_highlight else None,
                phase_seconds_sum={k:round(sum(r["delivery"][k] or 0 for r in runs), 3) for k in
                                   ("analysis_wall_seconds","selection_wall_seconds","publish_wall_seconds")},
                export_seconds_sum={mode:round(sum((r["delivery"]["exports"] or {}).get(mode,{}).get("seconds",0)
                                                    for r in runs), 3) for mode in ("highlight","prefixed")})


def totals(runs, intervals):
    counts = {k:sum(r[k] for r in runs) for k in ("episodes","target","selected","files","source_ms")}
    items = [item for r in runs for item in r["quality"]["items"]]
    reviews = [item for r in runs for item in r["screening"]["items"]]
    phases = {k:sums(r["usage"]["phases"].get(k, {}) for r in runs) for k in ("analysis","ranking","review")}
    costs = [r["usage"]["estimated_cny"] for r in runs]
    money = round(sum(costs),7) if all(x is not None for x in costs) else None
    prices = sums(r["usage"]["phase_cny"] or {} for r in runs)
    u = dict(**sums(phases.values()), phases=phases, estimated_cny=money,
             per_selected_cny=ratio(money, counts["selected"]) if money is not None else None,
             phase_cny={k: round(v, 7) for k, v in prices.items()} if money is not None else None)

    network = None
    if all(r["transfer"] for r in runs):
        network = {k:sum(r["transfer"][k] for r in runs) for k in ("sent","retries","reductions","recoveries")}
        network["sent_mb"] = round(network["sent"]/1e6,3)
        network["sum_active_seconds"] = round(sum(r["transfer"]["active_seconds"] for r in runs),6)
        network["weighted_mb_s"] = ratio(network["sent"]/1e6, network["sum_active_seconds"])
    keys = ("planned_exports", "decoded", "passed", "warnings", "failed", "black_edges", "short_tails",
            "source_frames_compared", "prefix_boundaries", "prefix_boundaries_compared", "jump_cuts",
            "jump_cuts_compared")
    qa = {k: total_or_none(r["qa"].get(k) for r in runs) for k in keys}
    for k in ("max_video_error_ms","max_audio_error_ms","max_luma_mae","max_true_peak_dbtp","min_lufs","max_lufs"):
        f = min if k == "min_lufs" else max
        qa[k] = f((r["qa"][k] for r in runs if r["qa"].get(k) is not None), default=None)
    qa["verified"] = all(r["qa"]["verified"] for r in runs)
    kinds = Counter(r["kind"] for r in runs)
    return dict(**counts, kinds=dict(kinds), kind=next(iter(kinds)), batches=len(runs),
                states=dict(Counter(r["state"] for r in runs)),
                fill_rate=ratio(counts["selected"],counts["target"]), screening=screening(reviews),
                quality=quality(items), delivery=combined_delivery(intervals,runs), usage=u, transfer=network, qa=qa)



def delta(before, after):
    """Absolute changes. Only match live verdicts, never price a replay as a cold start."""
    both = {before["kind"], after["kind"]}
    live = both <= LIVE
    fresh = both == {"fresh"}

    def change(a, b, keys, allow=True):
        return {k: round(b[k] - a[k], 7) if allow and a.get(k) is not None and b.get(k) is not None else None
                for k in keys}

    def group(key, keys, allow=True):
        return change(before[key], after[key], keys, allow)

    screening_delta = {}
    for key in ("first", "repeat", "all"):
        old, new = before["screening"][key], after["screening"][key]
        screening_delta[key] = change(old, new, ("reviewed", "passed", "rejected", "pass_rate",
                                                 "requires_backstory", "backstory_rate"), live)
        screening_delta[key]["reasons"] = (
            {k: new["reasons"].get(k, 0) - old["reasons"].get(k, 0)
             for k in sorted(old["reasons"].keys() | new["reasons"].keys())} if live else None)
    return dict(live_comparable=live, fresh_comparable=fresh,
                **change(before, after, ("selected", "files", "fill_rate"), live),
                screening=screening_delta,
                quality=group("quality", ("score_mean", "score_min", "requires_backstory", "backstory_rate",
                                          "opening_mean", "conflict_mean", "ending_mean", "flagged_clips"), live),
                qa=group("qa", ("warnings", "short_tails", "black_edges", "passed"), live),
                usage=group("usage", ("requests", "total_tokens", "estimated_cny", "per_selected_cny"), fresh),
                delivery=group("delivery", ("wall_seconds", "sum_wall_seconds", "active_seconds",
                                           "overlap_seconds", "selection_wall_seconds", "publish_wall_seconds"), fresh))


def grouped_totals(results, intervals):
    # A cached job overlapping a fresh batch must not inflate fresh throughput.
    groups = {}
    for i, pair in enumerate(results):
        key = pair["before"]["kind"], pair["after"]["kind"]
        groups.setdefault(key, []).append(i)
    cohorts = []
    for indices in groups.values():
        group = {k: totals([results[i][k] for i in indices], [times[i] for i in indices])
                 for k, times in intervals.items()}
        group["delta"] = delta(group["before"], group["after"])
        group["series"] = [results[i]["id"] for i in indices]
        cohorts.append(group)
    return cohorts[0] if len(cohorts) == 1 else dict(before=None, after=None, delta=None, cohorts=cohorts)


def compare(pairs):
    results = []
    labels, seen = set(), set()
    intervals = {"before": [], "after": []}
    for label, old, new in pairs:
        label = label.strip()
        if not label or label in labels:
            raise ValueError("Require distinct nonempty series labels")
        labels.add(label)
        a, b = (read(Path(directory) / "after.json") for directory in (old, new))
        for key in ("names", "sha256", "count", "variants"):
            if a[key] != b[key]:
                raise ValueError(f"{label}: different {key} or order")
        if a["stages"]["merge"]["data"]["ends"] != b["stages"]["merge"]["data"]["ends"]:
            raise ValueError(f"{label}: different source timeline")
        if a["batch"] == b["batch"] or (a.get("run_id") and a["run_id"] == b.get("run_id")):
            raise ValueError(f"{label}: comparing a run to itself")
        if seen.intersection(a["sha256"]):
            raise ValueError(f"{label}: source repeated under another label")
        seen.update(a["sha256"])
        before, left = collect(label, Path(old), a)
        after, right = collect(label, Path(new), b)
        intervals["before"].append(left)
        intervals["after"].append(right)
        results.append(dict(id=label, title=before["title"], sha256=a["sha256"], names=a["names"],
                            before=before, after=after, delta=delta(before, after)))
    if not results:
        raise ValueError("Supply at least one pair")
    summary = grouped_totals(results, intervals)
    return dict(pairs=results, totals=summary, notes=[
        "差值为本轮减上轮。比例为 0 到 1，缺失数据或分母为零时留空。交付按独立高光计，技术验收按导出文件计，零交付无成片可验。",
        "全新与复用分析窗口的批次可对照实际复核结果。只有全新对全新计算全程耗时和费用变化。补测、离线和恢复批次不计入首审或复剪。",
        "当各剧采用不同的运行方式时，按前后两轮运行方式分组，分组统计在 totals.cohorts 中，不混算总计。",
        "首审按剧、剧情事件组及锚点去重。再次试剪仅计拿到判定的不同版本，网络重试另计。拒绝原因可重叠，获准候选可能在增审中被替换。",
        "评分及前情依赖按入选高光计算。screening 单列全部试剪及其前情依赖。费用按上报用量及记录单价估算，缺报部分不计，以账单为准。",
        "组合墙钟从最早开始到最后结束，包含批间空档。开始时刻按原始事件文件创建时刻减首条日志耗时估算。缺少时钟依据时只提供单批耗时之和。"
    ])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pair", action="append", nargs=3, required=True, metavar=("SERIES", "OLD", "NEW"))
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.out.suffix.lower() != ".json" or args.out.exists():
        parser.error("Use a new JSON output path")
    try:
        result = compare(args.pair)
        payload = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
    except (OSError, KeyError, ValueError, TypeError) as exc:
        parser.error(str(exc))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("x", encoding="utf8") as stream:
        stream.write(payload)
    stats = result["totals"]
    print(json.dumps([dict(series=g["series"], delta=g["delta"]) for g in stats.get("cohorts", [stats])],
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
