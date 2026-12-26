"""Offline comparison of the same accepted events before and after editing.

Reuse the recorded scores as inputs to sorting. This command never calls a
model or marks an edited clip as having passed a fresh semantic review.
"""
import argparse
import hashlib
import json
from pathlib import Path
from time import perf_counter

from clipper.dialogue import calibrate_dialogue
from clipper.edges import refine_tail
from clipper.event_similarity import duplicate_event
from clipper.lead_in import restore_lead
from clipper.media import Span
from clipper.opening import assess_opening
from clipper.pacing import Edit, tighten
from clipper.selection import Beats, Evidence, Ranking, editorial_checks, order_highlights
from clipper.timeline import audio_join_mode, render_edit
from scripts.benchmark_windows import inputs
from scripts.verify_outputs import verify


def _plan(report, sources, timeline, *, pacing, round3, round4=False, observations=None, new_openings=False,
          quality=False):
    stages = report["stages"]
    originals = stages["decision"]["data"]["highlights"]
    if any(item.get("omissions") or item.get("pacing_removed_ms") or len(item.get("spans", [])) > 1
           for item in originals):
        raise ValueError("Replay requires continuous originals. Use the report from before pacing edits.")
    records = sorted((dict(offset_ms=int(k.split("/")[1]), **v["data"])
                      for k, v in stages.items() if k.startswith("narrative/") and v["state"] == "ready"),
                     key=lambda r: r["offset_ms"])
    records, repairs = (records, []) if round3 else calibrate_dialogue(records)
    evidence = Evidence(records, timeline.runs())
    candidates = []
    for name in ("candidates", "window_reserves", "reserves"):
        if stages.get(name, {}).get("state") == "ready":
            for pick in Ranking.model_validate(stages[name]["data"]).highlights:
                if candidate := evidence.resolve(pick):
                    candidates.append(candidate)

    edits, duplicates = [], []
    for rank, item in enumerate(originals, 1):
        match = next((c for c in candidates if c.events == item["event_ids"]
                      and c.pick.anchor_id == item["anchor_id"]), None)
        if not match:
            raise ValueError(f"Missing original evidence for rank {rank}")
        cut = Span(item["start_ms"], item["end_ms"])
        refined = refine_tail(sources, timeline, cut, match.core, trim_black=quality,
                              visual_anchor=item["anchor_id"] in item["event_ids"])
        edit = (tighten(sources, timeline, refined, match, evidence, legacy=not new_openings)
                if pacing else Edit((refined,)))
        if quality and pacing:
            proposed = restore_lead(sources, timeline, edit, match, evidence)
            if proposed.restored_ms and not any(
                    proposed.spans[0].start_ms < h["end_ms"] and h["start_ms"] < cut.start_ms
                    for h in edits):
                edit = proposed
        row = dict(item, original_rank=rank, **edit.metadata(),
                   first_episode=timeline.pieces(edit.spans[0])[0][0].number,
                   last_episode=timeline.pieces(refined)[-1][0].number,
                   tail_trim_ms=cut.end_ms - refined.end_ms)
        if not (round3 or round4):
            duplicate = duplicate_event(evidence, match.events, edit.spans, edits)
            if duplicate:
                duplicates.append(duplicate)
                continue
            if observations is not None:
                note = observations[str(rank)]
                if note["event_ids"] != match.events:
                    raise ValueError(f"Observations refer to a different event at original rank {rank}")
                row["observations"] = Beats.model_validate(note["beats"]).model_dump()
            row.update(editorial_checks(item["review"]["title"], evidence, match, edit.spans, item["labels"],
                                        edits, beats=row.get("observations") or item["review"].get("beats"),
                                        legacy=not quality))
        edits.append(row)
    return order_highlights(edits), evidence, repairs, duplicates


def rerank(report, sources, timeline, *, pacing=True):
    return _plan(report, sources, timeline, pacing=pacing, round3=False)[0]


def replay(report, sources, timeline, output, *, pacing=True, round3=False, round4=False, observations=None,
           new_openings=False, quality=False):
    started = perf_counter()
    if new_openings and (not pacing or round3 or round4):
        raise ValueError("Updated openings require pacing and cannot be applied to a legacy baseline")
    if quality and not new_openings:
        raise ValueError("Quality replay requires --new-openings")
    if observations is not None and (round3 or round4):
        raise ValueError("A baseline cannot use new observations")
    edits, evidence, repairs, duplicates = _plan(report, sources, timeline, pacing=pacing, round3=round3,
                                               round4=round4, observations=observations, new_openings=new_openings,
                                               quality=quality)
    sort_seconds = perf_counter() - started
    mode = "legacy" if round3 else audio_join_mode()
    opening_seconds = 0
    stages = {"merge": {"data": timeline.model_dump()},
              "decision": {"data": {"highlights": edits, "duplicate_events": duplicates}}}
    for rank, item in enumerate(edits, 1):
        path = output / f"{rank:02}-highlight.mp4"
        spans = [Span(**s) for s in item["spans"]]
        options = {"attenuation_db": item["attenuation_db"]} if item.get("attenuation_db") else {}
        render_edit(sources, timeline, spans, path, audio_joins=mode, **options)
        if observations is not None:
            with path.open("rb") as f:
                digest = hashlib.file_digest(f, "sha256").hexdigest()
            if digest != observations[str(item["original_rank"])]["sha256"]:
                raise ValueError(f"Edited media differs from the observed version at rank {rank}")
        if not round3:
            probe_start = perf_counter()
            item["opening_check"] = assess_opening(spans, evidence, preview=path)
            opening_seconds += perf_counter() - probe_start
        stages[f"export/{rank}/highlight"] = dict(state="ready", path=str(path.resolve()),
                                                 source=str(sources[0]))
        print(f"{item['original_rank']} -> {rank}, tail -{item['tail_trim_ms']} ms, "
              f"pace -{item['pacing_removed_ms']} ms", flush=True)
    return dict(batch=report["batch"] + "-offline", names=report["names"], variants=["highlight"],
                count=report["count"], stages=stages, sha256=report["sha256"], cloud_calls=0,
                scope="Recorded initial screening; edited cuts have NOT been screened again",
                pacing=pacing, audio_joins=mode, dialogue_repairs=repairs, round3=round3, round4=round4,
                local_observations=observations is not None, new_openings=new_openings,
                quality_revision=int(quality),
                opening_probe_seconds=opening_seconds, editing_seconds=sort_seconds,
                wall_seconds=perf_counter()-started)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--no-pacing", action="store_true", help="Reproduce the continuous-cut baseline")
    parser.add_argument("--new-openings", action="store_true", help="Apply the seventh-round opening rules")
    parser.add_argument("--quality", action="store_true", help="Apply guarded lead-ins, tail and title checks")
    version = parser.add_mutually_exclusive_group()
    version.add_argument("--round3", action="store_true",
                         help="Use original dialogue timing and legacy audio joins, skip opening checks")
    version.add_argument("--round4", action="store_true", help="Skip editorial changes")
    version.add_argument("--observations", type=Path,
                         help="Use separate conflict and ending observations bound to the rendered MP4 hashes")
    args = parser.parse_args()
    report, sources, timeline = inputs(args.report)
    args.output.mkdir(parents=True, exist_ok=False)
    notes = json.loads(args.observations.read_text(encoding="utf-8")) if args.observations else None
    result = replay(report, sources, timeline, args.output, pacing=not args.no_pacing, round3=args.round3,
                    round4=args.round4, observations=notes, new_openings=args.new_openings, quality=args.quality)
    (args.output/"edits.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    qa = verify(result, compare=True)
    (args.output/"qa.json").write_text(json.dumps(qa, ensure_ascii=False, indent=2), encoding="utf-8")
    print(qa["summary"])
    if not qa["outputs"] or qa["summary"]["failed"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
