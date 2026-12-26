"""Audit abrupt-audio verdicts and recuts from original screening logs offline.

python -m scripts.audit_audio --run SHOW DIR [--run ...] --out audio.json
python -m scripts.audit_audio --pair SHOW OLD_DIR NEW_DIR [--pair ...] --out audio.json
Accepts run directories or after.json paths. No model calls or media decoding.
"""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

from clipper.repair import _tail_complaint
from clipper.selection import Screening
from scripts.audit_mismatches import load
from scripts.compare_production import LIVE, _kind, ratio, reviews


def _item(row, data):
    abrupt = "abrupt_audio" in row["reasons"]
    # Use the same optional-field validator as live review. A malformed
    # diagnostic cannot erase a rejection or identify a position by itself.
    issue = Screening.model_validate(data).audio_issue if abrupt else None
    return dict(**row, abrupt_audio=abrupt, audio_only=abrupt and len(row["reasons"]) == 1,
                position=issue.position if issue else "unknown",
                source=issue.source if issue else "unknown", evidence=issue.evidence.strip() if issue else "",
                comment_tail_hint=abrupt and bool(_tail_complaint(data["comment"])))


def _diagnosis(rows):
    classified = sum(r["position"] != "unknown" and r["source"] != "unknown" for r in rows)
    return dict(with_evidence=sum(bool(r["evidence"]) for r in rows),
                located=sum(r["position"] != "unknown" for r in rows),
                identified=sum(r["source"] != "unknown" for r in rows),
                positions=dict(Counter(r["position"] for r in rows)),
                sources=dict(Counter(r["source"] for r in rows)),
                classified=classified, classified_rate=ratio(classified, len(rows)),
                comment_tail_hints=sum(r["comment_tail_hint"] for r in rows))


def _counts(rows):
    audio = [r for r in rows if r["abrupt_audio"]]
    only = [r for r in audio if r["audio_only"]]
    return dict(reviewed=len(rows), rejected=sum(not r["accepted"] for r in rows),
                abrupt_audio=len(audio), audio_rate=ratio(len(audio), len(rows)),
                audio_only=len(only), co_rejected=len(audio)-len(only),
                co_reasons=dict(Counter(k for r in audio for k in r["reasons"] if k != "abrupt_audio")),
                faded=sum(r["tail_fade_ms"] > 0 for r in audio),
                audio_only_faded=sum(r["tail_fade_ms"] > 0 for r in only),
                diagnosis=_diagnosis(audio), audio_only_diagnosis=_diagnosis(only))


def _recovery(groups):
    """A later non-audio rejection is not a pass. Never assume an untried edit failed."""
    recuts = [g[1:] for g in groups if len(g) > 1]
    failed = [cuts[-1] for cuts in recuts if not any(r["accepted"] for r in cuts)]
    passed = len(recuts) - len(failed)
    persistent = sum(r["abrupt_audio"] for r in failed)
    return dict(first_audio=len(groups), recut=len(recuts), not_recut=len(groups)-len(recuts),
                passed=passed, pass_rate=ratio(passed, len(recuts)), still_abrupt=persistent,
                other_rejection=len(failed)-persistent,
                requests=sum(r["requests"] for cuts in recuts for r in cuts),
                sum_stage_seconds=round(sum(r["stage_seconds"] for cuts in recuts for r in cuts), 3))


def summarize(rows):
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["id"], tuple(row["events"]), row["anchor_id"]].append(row)
    affected = [g for g in grouped.values() if g[0]["abrupt_audio"]]
    return dict(first=_counts([g[0] for g in grouped.values()]),
                repeat=_counts([r for r in rows if r["attempt"] > 1]), all=_counts(rows),
                recovery=_recovery(affected),
                audio_only_recovery=_recovery([g for g in affected if g[0]["audio_only"]]))


def audit(report, label):
    stages = report["stages"]
    timings = report["snapshot"]["timings"]
    kind = _kind(report, timings)
    if kind not in LIVE or report.get("synthetic"):
        raise ValueError(f"{label}: require original live screenings, got {kind}")
    # Reuse the production report's exact anchor reconstruction, row order and
    # verdict count consistency check. One row per completed, distinct edit.
    rows = reviews(label, stages, timings)
    logged = (s["data"] for k, s in stages.items() if k.startswith("review/") and s.get("state") == "ready")
    items = [_item(row, data) for row, data in zip(rows, logged, strict=True)]
    stats = summarize(items)
    counts = timings.get("audio_faults")
    if counts is not None and any(counts[name] != stats["all"]["diagnosis"][name]
                                  for name in ("positions", "sources")):
        raise ValueError(f"{label}: checkpoints and audio fault counts differ")
    return dict(batch=report["batch"], kind=kind, items=items,
                skipped_repairs=timings.get("skipped_repairs", {}), **stats)


def _compare(before, after):
    delta = None
    if before is not None:
        delta = {}
        for key in ("first", "repeat", "all", "recovery", "audio_only_recovery"):
            delta[key] = {k: round(v-before[key][k], 6) if None not in (v, before[key][k]) else None
                          for k, v in after[key].items() if not isinstance(v, dict)}
    return dict(before=before, after=after, delta=delta)


def compare(pairs):
    results, labels, seen = [], set(), set()
    for label, old, new in pairs:
        label = label.strip()
        current = load(new)
        if not label or label.casefold() in labels or seen.intersection(current["sha256"]):
            raise ValueError("Duplicate label or repeated media")
        labels.add(label.casefold())
        seen.update(current["sha256"])
        prior = None
        if old is not None:
            previous = load(old)
            if (previous["batch"] == current["batch"] or previous["run_id"] == current["run_id"]
                    or any(previous[k] != current[k] for k in ("names", "sha256", "variants", "count"))
                    or previous["stages"]["merge"]["data"]["ends"] != current["stages"]["merge"]["data"]["ends"]):
                raise ValueError(f"{label}: require different runs on matching sources, timeline and target")
            prior = audit(previous, label)
        results.append(dict(id=label, **_compare(prior, audit(current, label))))
    if not results or len({r["before"] is None for r in results}) != 1:
        raise ValueError("Supply either single runs or paired runs")

    def total(side):
        if results[0][side] is None:
            return None
        return summarize([item for pair in results for item in pair[side]["items"]])

    return dict(pairs=results, totals=_compare(total("before"), total("after")), notes=[
        "按剧组、事件组与锚点识别首次有效判定。后续不同版本计入复剪。失败请求与网络重试不另计判定。",
        "音频突断只统计明确标为 abrupt_audio 的判定。比例分母为该组所有判定。faded 指突断判定中已有片尾淡出的次数。",
        "位置和声源只统计有非空证据的结构化记录，缺失为 unknown。评语中能识别的片尾线索单列，不能替代结构化判定。",
        "复剪恢复仅跟踪首审含突断的候选。通过率以实际复剪的候选数为分母，任一版本通过即计一次通过，仍被拒时按最后判定归类。",
        "请求数与阶段耗时累计这些候选的全部复剪判定。阶段耗时可能重叠。通过不保证最终入选。未复剪不代表修复失败或节省已知时长。",
        "差值为本轮减上轮，分母为零时比例留空。两批可能重新提名，差值不能单独归因于某项调整。"
    ])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--pair", action="append", nargs=3, metavar=("SERIES", "OLD", "NEW"))
    group.add_argument("--run", action="append", nargs=2, metavar=("SERIES", "RUN"))
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.out.suffix.lower() != ".json" or args.out.exists():
        parser.error("Use a new JSON output path")
    try:
        result = compare(args.pair or [(label, None, path) for label, path in args.run])
        payload = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
    except (OSError, KeyError, ValueError, TypeError) as exc:
        parser.error(str(exc))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("x", encoding="utf8") as stream:
        stream.write(payload)
    print(json.dumps(result["totals"]["after"]["all"]))


if __name__ == "__main__":
    main()
