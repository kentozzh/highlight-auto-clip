"""Compare two shortlist orders on an immutable log of actual first screenings.

A missing verdict is unknown. Never apply a repaired edit's approval to its
first attempt. This checks nomination order only, without re-editing footage.
"""
import argparse
from collections import Counter
import json
from pathlib import Path

from clipper.dialogue import calibrate_dialogue
from clipper.priority import prioritize
from clipper.selection import Evidence, Ranking, Screening
from clipper.timeline import Timeline


def compare(report):
    stages = report["stages"]
    timeline = Timeline.model_validate(stages["merge"]["data"])
    records = sorted((dict(v["data"], offset_ms=int(k.split("/")[1]))
                      for k, v in stages.items() if k.startswith("narrative/") and v["state"] == "ready"),
                     key=lambda r: r["offset_ms"])
    evidence = Evidence(calibrate_dialogue(records)[0], list(timeline.runs()))
    original = Ranking.model_validate(stages["candidates"]["data"])
    reordered, info = prioritize(original, evidence, timeline)
    initial = {}
    # regress_batch.read preserves checkpoint insertion order (SQLite rowid).
    for key, stage in stages.items():
        if key.startswith("review/") and stage.get("events"):
            initial.setdefault(tuple(stage["events"]), stage)
    keys = [tuple(c.events) if (c := evidence.resolve(p)) else () for p in original.highlights]
    frequencies = Counter(keys)
    top = min(report["count"], len(keys))

    def summarize(ranking):
        items = []
        for pick in ranking.highlights[:top]:
            pos = original.highlights.index(pick)
            key = keys[pos]
            stage = initial.get(key)
            # Different anchor choices for the same event are not interchangeable.
            verdict = None
            if stage and frequencies[key] == 1 and stage.get("state") == "ready":
                verdict = Screening.model_validate(stage["data"])
            items.append(dict(event_ids=key, original_position=pos + 1,
                              accepted=verdict.accepted if verdict else None,
                              reasons=verdict.rejection_reasons if verdict else None))
        known = [row for row in items if row["accepted"] is not None]
        passed = sum(row["accepted"] for row in known)
        return dict(first_attempts=len(known), unknown=top - len(known), accepted=passed,
                    accepted_range=[passed, passed + top - len(known)], rows=items,
                    reasons=dict(Counter(reason for row in known for reason in row["reasons"])))

    return dict(batch=report["batch"], first_n=top, scope="historical first attempts only",
                cloud_calls=0, priority=info, original=summarize(original), reordered=summarize(reordered))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.out.resolve() == args.report.resolve() or args.out.suffix.lower() != ".json":
        parser.error("--out must be a separate JSON file")
    report = json.loads(args.report.read_text(encoding="utf8"))
    result = compare(report)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")
    print(result["batch"], result["priority"], result["original"]["accepted_range"],
          result["reordered"]["accepted_range"])


if __name__ == "__main__":
    main()
