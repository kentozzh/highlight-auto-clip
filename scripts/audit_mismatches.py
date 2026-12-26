"""Explain first-screening event mismatches from saved regression logs, offline.

python -m scripts.audit_mismatches --pair SERIES OLD_DIR NEW_DIR --out audit.json
Repeat --pair for additional series, or repeat --run SERIES DIR for one round.
Accepts directories or after.json paths. No media decoding or new model calls.
"""
import argparse
from collections import Counter
import json
from pathlib import Path

from clipper.dialogue import calibrate_dialogue
from clipper.event_similarity import _compact, _kept, _units
from clipper.media import Span
from clipper.selection import Evidence, Pick
from clipper.timeline import Timeline
from scripts.compare_production import LIVE, _kind, ratio, read, reviews

EDGE_TOLERANCE = 250
LONG_SCENE = 55_000


def _union(spans):
    result = []
    for span in sorted(spans, key=lambda s: s.start_ms):
        if not 0 <= span.start_ms < span.end_ms:
            raise ValueError("Invalid source interval")
        if result and span.start_ms <= result[-1].end_ms:
            previous = result.pop()
            span = Span(previous.start_ms, max(span.end_ms, previous.end_ms))
        result.append(span)
    return result


def _coverage(span, cuts):
    duration = span.end_ms - span.start_ms
    retained = _kept(span, cuts)
    status = "full" if retained == duration else "partial" if retained else "absent"
    return dict(start_ms=span.start_ms, end_ms=span.end_ms, retained_ms=retained, status=status)


def _nomination(stages, ids, anchor):
    matches = set()
    for key in ("candidates", "window_reserves", "reserves"):
        for raw in stages.get(key, {}).get("data", {}).get("highlights", []):
            pick = Pick.model_validate(raw)
            if (pick.event_id == ids[0] and pick.anchor_id == anchor
                    and (pick.through_event_id or pick.event_id) == ids[-1]):
                matches.add(Span(pick.start_ms, pick.end_ms))
    if len(matches) != 1:
        raise ValueError(f"Missing or ambiguous nomination for {ids}, {anchor}")
    return matches.pop()


def _dialogue(evidence, ids, cuts, anchor, texts):
    # Only whole lines contained in a cited scene are in the scene denominator.
    # Include an anchor crossing a boundary separately in the anchor record.
    lines = {k: span for k, span in evidence.lines.items()
             if any(evidence.events[i].start_ms <= span.start_ms < span.end_ms <= evidence.events[i].end_ms
                    for i in ids)}
    frequency = Counter(texts[k] for k in lines)
    notes = [(evidence.events[k], _compact(field)) for w in evidence.catalog
             for k, _, _, event, scene in w["events"] if k in ids for field in (event, scene)]
    rows = []
    for key, line in lines.items():
        phrase = texts[key]
        quoted = (_units(phrase) >= 12 and frequency[phrase] == 1
                  and any(s.start_ms <= line.start_ms < line.end_ms <= s.end_ms and phrase in note
                          for s, note in notes))
        rows.append(dict(id=key, anchor=key == anchor, quoted=quoted, **_coverage(line, cuts)))
    return rows


def _item(stage, verdict, stages, timeline, evidence, texts):
    ids, anchor = verdict["events"], verdict["anchor_id"]
    visual = anchor in ids
    core = evidence.events[anchor] if visual else evidence.lines[anchor]
    pick = _nomination(stages, ids, anchor)
    scenes = _union(evidence.events[k] for k in ids)
    raw = stage.get("spans") or [dict(start_ms=stage["start_ms"], end_ms=stage["end_ms"])]
    cuts = [Span(**s) for s in raw]
    if (cuts[0].start_ms != stage["start_ms"] or cuts[-1].end_ms != stage["end_ms"]
            or any(a.end_ms > b.start_ms for a, b in zip(cuts, cuts[1:]))
            or sum(s.end_ms - s.start_ms for s in cuts) != stage["duration_ms"]):
        raise ValueError("Inconsistent or overlapping screening spans")
    cuts = _union(cuts)
    timeline.pieces(Span(cuts[0].start_ms, cuts[-1].end_ms))
    episodes = sorted({track.number for cut in cuts for track, _ in timeline.pieces(cut)})
    duration = sum(s.end_ms - s.start_ms for s in scenes)
    picked = sum(_kept(s, [pick]) for s in scenes)
    retained = sum(_kept(s, cuts) for s in scenes)
    head = sum(max(0, min(s.end_ms, cuts[0].start_ms) - s.start_ms) for s in scenes)
    tail = sum(max(0, s.end_ms - max(s.start_ms, cuts[-1].end_ms)) for s in scenes)
    lines = _dialogue(evidence, ids, cuts, anchor, texts)
    core_timing = _coverage(core, cuts)
    cropped = duration - retained > EDGE_TOLERANCE
    planned = duration - picked > EDGE_TOLERANCE
    if cropped and planned and len(ids) == 1 and duration > LONG_SCENE:
        pattern = "long_scene_excerpt"
    elif cropped:
        pattern = "other_crop"
    else:
        pattern = "near_full_scene"
    flags = dict(dialogue_anchor=not visual, visual_anchor=visual, anchor_incomplete=core_timing["status"] != "full",
                 short_scene=duration <= 20_000, medium_scene=20_000 < duration <= LONG_SCENE,
                 long_scene=duration > LONG_SCENE, proposal_cropped=planned, scene_cropped=cropped,
                 cross_episode=len(episodes) > 1, multi_scene=len(ids) > 1, jump_cut=len(cuts) > 1,
                 anchor_prompt=bool(stage.get("context", {}).get("anchor_prompt")),
                 missing_dialogue=any(r["status"] == "absent" for r in lines),
                 partial_dialogue=any(r["status"] == "partial" for r in lines),
                 quoted_dialogue=any(r["quoted"] for r in lines),
                 quote_not_fully_kept=any(r["quoted"] and r["status"] != "full" for r in lines))
    return dict(events=list(ids), anchor_id=anchor, anchor_kind="visual" if visual else "dialogue",
                anchor=core_timing, episodes=episodes, proposal=[pick.start_ms, pick.end_ms],
                spans=[[s.start_ms, s.end_ms] for s in cuts],
                scenes=[dict(id=k, **_coverage(evidence.events[k], cuts)) for k in ids],
                scene_ms=duration, uncovered_ms=duration-retained, proposed_uncovered_ms=duration-picked,
                uncovered_head_ms=head, uncovered_tail_ms=tail, uncovered_inside_ms=duration-retained-head-tail,
                dialogue=lines, pattern=pattern, flags=flags, accepted=verdict["accepted"],
                mismatch="event_mismatch" in verdict["reasons"], reasons=verdict["reasons"],
                requires_backstory=verdict["requires_backstory"], comment=stage["data"]["comment"])


def _counts(items):
    passed = sum(r["accepted"] for r in items)
    mismatches = sum(r["mismatch"] for r in items)
    return dict(first=len(items), passed=passed, rejected=len(items)-passed, mismatches=mismatches,
                mismatch_rate=ratio(mismatches, len(items)), share_of_rejections=ratio(mismatches, len(items)-passed))


def summarize(items):
    patterns = {key: _counts([r for r in items if r["pattern"] == key])
                for key in ("long_scene_excerpt", "other_crop", "near_full_scene")}
    groups = {key: _counts([r for r in items if r["flags"][key]]) for key in (items[0]["flags"] if items else ())}
    return dict(**_counts(items), patterns=patterns, groups=groups,
                reasons=dict(Counter(k for r in items for k in r["reasons"])),
                co_reasons=dict(Counter(k for r in items if r["mismatch"]
                                        for k in r["reasons"] if k != "event_mismatch")))


def audit(report, label):
    stages = report["stages"]
    timings = report["snapshot"]["timings"]
    kind = _kind(report, timings)
    if kind not in LIVE or report.get("synthetic"):
        raise ValueError(f"{label}: require original live screenings, got {kind}")
    timeline = Timeline.model_validate(stages["merge"]["data"])
    records = sorted((dict(v["data"], offset_ms=int(k.split("/")[1])) for k, v in stages.items()
                      if k.startswith("narrative/") and v["state"] == "ready"), key=lambda r: r["offset_ms"])
    records, repairs = calibrate_dialogue(records)
    if timings.get("dialogue_repairs", repairs) != repairs:
        raise ValueError(f"{label}: dialogue clock changed since this screening")
    evidence = Evidence(records, timeline.runs())
    # The ranking catalog shortens very long lines. A matching excerpt
    # cannot establish that the scene notes quote an entire line.
    texts = {f"W{w['offset_ms']}-D{i}": _compact(line["text"]) for w in records
             for i, line in enumerate(w["dialogue"], 1)}
    # compare_production reconstructs old missing anchor IDs and checks
    # verdict totals against the batch. Both iterators follow SQLite rowid.
    logged = (v for k, v in stages.items() if k.startswith("review/") and v.get("state") == "ready")
    verdicts = reviews(label, stages, timings)
    items = [_item(stage, verdict, stages, timeline, evidence, texts)
             for stage, verdict in zip(logged, verdicts, strict=True) if verdict["attempt"] == 1]
    return dict(batch=report["batch"], kind=kind, items=items, excluded_repeats=len(verdicts)-len(items),
                **summarize(items))


def _compare(before, after):
    delta = None
    if before is not None:
        delta = {k: round(after[k]-before[k], 6) if None not in (after[k], before[k]) else None
                 for k in ("first", "passed", "rejected", "mismatches", "mismatch_rate", "share_of_rejections")}
        delta["pattern_mismatches"] = {k: v["mismatches"] - before["patterns"][k]["mismatches"]
                                       for k, v in after["patterns"].items()}
    return dict(before=before, after=after, delta=delta)


def load(path):
    path = Path(path)
    report = read(path / "after.json" if path.is_dir() else path)
    if not report["sha256"] or len(report["sha256"]) != len(report["names"]):
        raise ValueError("Missing source fingerprints or episode names")
    return report


def compare(pairs):
    results, labels, seen = [], set(), set()
    for label, old, new in pairs:
        label = label.strip()
        current = load(new)
        if not label or label in labels or seen.intersection(current["sha256"]):
            raise ValueError("Duplicate label or repeated media")
        labels.add(label)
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
        rows = [r[side] for r in results]
        if rows[0] is None:
            return None
        return dict(**summarize([item for row in rows for item in row["items"]]),
                    excluded_repeats=sum(row["excluded_repeats"] for row in rows))

    return dict(pairs=results, totals=_compare(total("before"), total("after")), notes=[
        "按剧、事件组与锚点识别首个有效判定，排除复剪和网络重试。比例以全部首审为分母，另列拒绝中的错配占比。",
        "只读原始报告，比较报告中的素材指纹及顺序。每轮可能重新提名，比较总体分布，不能视为同一镜头的因果实验。",
        "时间为合并源时间线毫秒，区间左闭右开。按场景并集和实际保留段求交，累计未覆盖超过 250ms 计作裁减。",
        "长场景摘剪指单场景超过 55 秒，提名与实际试剪均有裁减。短场景按合计不超过 20 秒分组。各类特征可同时存在。",
        "对白计入所属场景完整涵盖的台词，另列指定锚点。引述为场景文字含完整且不重复的对白，标准化后至少 12 单位，宽字符计 2。",
        "时轴取自分析记录。未覆盖台词或场景引述可作为排查线索，不能据此认定缺少必要对白。是否听到台词或出现动作仍需看原片。"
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
    with args.out.open("x", encoding="utf8") as f:
        f.write(payload)
    print(json.dumps(_counts([r for p in result["pairs"] for r in p["after"]["items"]])))


if __name__ == "__main__":
    main()
