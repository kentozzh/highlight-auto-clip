"""Audit saved three-turn nominations without rendering or calling a model.

python -m scripts.audit_exchanges --run SERIES RUN_DIR [--run ...] --out exchanges.json
"""
import argparse
from collections import defaultdict
import json
from pathlib import Path

from clipper.batch import _digest
from clipper.dialogue import calibrate_dialogue
from clipper.excerpts import bind_exchange, protects_turns
from clipper.media import Span
from clipper.selection import Evidence, Pick, Screening
from clipper.timeline import Timeline
from scripts.audit_mismatches import LONG_SCENE, load
from scripts.compare_production import EDIT_KEYS, LIVE, _kind, ratio


def _attempts(items):
    known = [a for a in items if a["covered"] is not None]
    passed = sum(a["accepted"] for a in items)
    covered = sum(a["covered"] for a in known)
    return dict(reviewed=len(items), passed=passed, pass_rate=ratio(passed, len(items)), covered=covered,
                coverage_unknown=len(items)-len(known), coverage_rate=ratio(covered, len(known)))


def _summary(items):
    bound = [r for r in items if r["bound"]]
    known = [r for r in bound if not r["unknown"]]
    reviewed = [r for r in known if r["attempts"]]
    passed = sum(any(a["accepted"] for a in r["attempts"]) for r in reviewed)
    selected = [a for r in reviewed if not r["selection_unknown"]
                for a in r["attempts"] if a["selected_rank"] is not None]
    return dict(nominated=len(items), bound=len(bound), unknown=len(bound)-len(known),
                unreviewed=len(known)-len(reviewed), reviewed=len(reviewed), passed=passed,
                pass_rate=ratio(passed, len(reviewed)), selected=len(selected),
                selection_unknown=sum(r["selection_unknown"] for r in bound),
                selected_covered=sum(a["covered"] is True for a in selected),
                first=_attempts([r["attempts"][0] for r in reviewed]),
                repeat=_attempts([a for r in reviewed for a in r["attempts"][1:]]))


def _groups(items):
    return dict(all=_summary(items), **{k: _summary([r for r in items if r["group"] == k])
                                       for k in ("short", "long", "other")})


def _spans(stage):
    raw = stage.get("spans") or [dict(start_ms=stage["start_ms"], end_ms=stage["end_ms"])]
    return [Span(**s) for s in raw]


def _same_cut(stage, winner):
    return (stage["data"] == winner["review"] and _spans(stage) == _spans(winner)
            and all(stage.get(k, 0) == winner.get(k, 0) for k in ("tail_hold_ms", "tail_fade_ms", "attenuation_db")))


def audit(report, label):
    stages = report["stages"]
    timings = report["snapshot"]["timings"]
    kind = _kind(report, timings)
    if kind not in LIVE or report.get("synthetic"):
        raise ValueError(f"{label}: require original live screenings, got {kind}")
    timeline = Timeline.model_validate(stages["merge"]["data"])
    windows = sorted((dict(s["data"], offset_ms=int(k.split("/")[1])) for k, s in stages.items()
                      if k.startswith("narrative/") and s["state"] == "ready"), key=lambda w: w["offset_ms"])
    windows, repairs = calibrate_dialogue(windows)
    if timings.get("dialogue_repairs", repairs) != repairs:
        raise ValueError(f"{label}: cannot reproduce recorded dialogue clock")
    evidence = Evidence(windows, timeline.runs())
    items, candidates = [], []
    by_events = defaultdict(list)
    for origin in ("candidates", "window_reserves", "reserves"):
        for raw in stages.get(origin, {}).get("data", {}).get("highlights", []):
            pick = Pick.model_validate(raw)
            c = evidence.resolve(pick)
            ids = tuple(c.events) if c else (pick.event_id,)
            scene = evidence.events.get(pick.event_id)
            duration = scene.end_ms - scene.start_ms if scene and len(ids) == 1 else None
            group = "other" if duration is None else "long" if duration > LONG_SCENE else "short"
            bound = bool(pick.setup_id and pick.anchor_id and pick.response_id)
            if bound and c:
                c = bind_exchange(c, timeline, evidence)
            turns = [evidence.lines.get(k) for k in (pick.setup_id, pick.anchor_id, pick.response_id)]
            by_events[ids].append(len(items))
            candidates.append(c)
            items.append(dict(group=group, origin=origin, events=list(ids), scene_ms=duration, bound=bound,
                              setup_id=pick.setup_id, anchor_id=pick.anchor_id, response_id=pick.response_id,
                              turns=[[s.start_ms, s.end_ms] if s else None for s in turns] if bound else [],
                              unknown=not c or (bound and not c.required), selection_unknown=False, attempts=[]))

    # Old checkpoints omit anchor_id. Reconstruct the saved key, never
    # infer a match just because the scene or a timestamp is close.
    unknown_reviews = unknown_selected = 0
    linked = defaultdict(list)
    for key, stage in stages.items():
        if not key.startswith("review/") or stage.get("state") != "ready":
            continue
        ids = tuple(stage.get("events", ()))
        edit = {k: stage[k] for k in EDIT_KEYS if k in stage}
        matches = []
        for i in by_events[ids]:
            anchor = items[i]["anchor_id"]
            if stage.get("anchor_id"):
                match = stage["anchor_id"] == anchor
            else:
                match = "review/" + _digest([ids, anchor, edit]) == key
            if match:
                matches.append(i)
        if len(matches) != 1:
            unknown_reviews += 1
            for i in matches or by_events[ids]:
                items[i]["unknown"] = True
            continue
        i = matches[0]
        item = items[i]
        if not item["bound"]:
            continue
        verdict = Screening.model_validate(stage["data"])
        spans = _spans(stage)
        covered = None if item["unknown"] else protects_turns(candidates[i], evidence, spans)
        attempt = dict(accepted=verdict.accepted, reasons=verdict.rejection_reasons, covered=covered,
                       spans=[[s.start_ms, s.end_ms] for s in spans], selected_rank=None)
        item["attempts"].append(attempt)
        if verdict.accepted:
            linked[i].append((stage, attempt))

    for rank, h in enumerate(stages.get("decision", {}).get("data", {}).get("highlights", []), 1):
        indices = [i for i in by_events[tuple(h["event_ids"])] if items[i]["anchor_id"] == h["anchor_id"]]
        if len(indices) == 1 and not items[indices[0]]["bound"]:
            continue
        hits = [a for i in indices for stage, a in linked[i] if _same_cut(stage, h)]
        if len(indices) != 1 or len(hits) != 1 or hits[0]["selected_rank"] or items[indices[0]]["unknown"]:
            unknown_selected += 1
            for i in indices:
                items[i]["selection_unknown"] = True
        else:
            hits[0]["selected_rank"] = rank
    return dict(id=label, batch=report["batch"], kind=kind, items=items, unknown_reviews=unknown_reviews,
                unknown_selected=unknown_selected, **_groups(items))


def summarize(groups):
    runs, seen, labels = [], set(), set()
    for label, directory in groups:
        report = load(directory)
        if not label.strip() or label.casefold() in labels or seen.intersection(report["sha256"]):
            raise ValueError("Duplicate label or repeated source")
        labels.add(label.casefold())
        seen.update(report["sha256"])
        runs.append(audit(report, label))
    if not runs:
        raise ValueError("At least one run is required")
    totals = _groups([item for r in runs for item in r["items"]])
    for key in ("unknown_reviews", "unknown_selected"):
        totals[key] = sum(r[key] for r in runs)
    return dict(runs=runs, totals=totals, notes=[
        "按原始单场景时长分组，短场不超过 55 秒，长场超过 55 秒，多场景归入其他。",
        "提名数含候补。其余计数针对绑定铺垫、锚点和回应三处对白的候选。无法唯一归属的记录标为未知，未审不计入通过率。",
        "候选任一版本通过即计一次通过，入选需核对实际试剪、复核结果和决策。首审与复剪按有效判定分别统计，网络重试不另计。",
        "对白和试剪使用合并时轴毫秒。每句允许两端偏差各不超过 350 毫秒与句长五分之一中的较小值。时间覆盖不证明视听内容完整。"
    ])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="append", nargs=2, required=True, metavar=("SERIES", "DIR"))
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    if args.out.suffix.lower() != ".json" or args.out.exists():
        parser.error("Use a new JSON output path")
    try:
        result = summarize(args.run)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        parser.error(str(exc))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("x", encoding="utf8") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2, allow_nan=False)
    print(json.dumps(result["totals"]["all"]))


if __name__ == "__main__":
    main()
