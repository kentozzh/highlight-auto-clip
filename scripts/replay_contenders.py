"""Measure incremental selection cost on an existing shortlist, without a model."""
import argparse
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from shutil import copyfile
from time import perf_counter
from types import SimpleNamespace

from clipper.batch import Batch
from clipper.contenders import improve
from clipper.dialogue import calibrate_dialogue
from clipper.opening import assess_opening
from clipper.selection import Evidence, Ranking, Screening
from clipper.timeline import audio_join_mode
from scripts.benchmark_windows import inputs
from scripts.replay_batch import replay
from scripts.verify_outputs import verify


def _read(path):
    return json.loads(path.read_text(encoding="utf8"))


def _save(path, data):
    with path.open("x", encoding="utf8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, allow_nan=False)


def _key(row):
    return tuple(row["event_ids"]), row["anchor_id"]


def _remaining(evidence, picks, highlights):
    # The historic job stopped immediately after reaching the requested count.
    used = {_key(h) for h in highlights}
    for i, pick in enumerate(picks, 1):
        c = evidence.resolve(pick)
        if c:
            used.discard((tuple(c.events), pick.anchor_id))
        if not used:
            return picks[i:]
    raise ValueError("Cannot identify the stopping point in the original shortlist")


class _Offline(Batch):
    """Render the real preview and accept only a review bound to those exact bytes."""

    def __init__(self, sources, timeline, notes):
        super().__init__(SimpleNamespace(sources=sources), None, None)
        self.refinements = False  # Compare only the edits covered by the recorded review hashes.
        self.timeline = timeline
        self.context["editor"] = 6 if audio_join_mode() == "adaptive" else 5
        self.pacing = True
        self.notes = notes
        self.paths = {}

    def inspect(self, candidate, edit, directory, evidence):
        path = directory / f"preview-{len(self.paths)+1:02}.mp4"
        key = tuple(candidate.events), candidate.pick.anchor_id
        self.paths[key] = path
        self.render_spans(edit.spans, path)
        note = self.notes[candidate.events[0]]
        with path.open("rb") as f:
            sha = hashlib.file_digest(f, "sha256").hexdigest()
        if note["event_ids"] != candidate.events or sha != note["sha256"]:
            raise ValueError("Preview differs from the reviewed file")
        review = Screening.model_validate(note["review"])
        return review, assess_opening(edit.spans, evidence, preview=path)


def compare(report, sources, timeline, output, observations, notes, budget, *, new_openings=False, quality=False):
    base, new, previews = (output / name for name in ("baseline", "optimized", "previews"))
    output.mkdir(parents=True, exist_ok=False)
    for folder in (base, new, previews):
        folder.mkdir()
    baseline = replay(report, sources, timeline, base, observations=observations, new_openings=new_openings,
                      quality=quality)
    _save(base / "edits.json", baseline)
    upgraded = deepcopy(baseline)
    stages = upgraded["stages"]
    decision = stages["decision"]["data"]
    winners = decision["highlights"]
    if not winners or len(winners) != report["count"]:
        raise ValueError("Expected a full set of previously selected highlights")
    files = {_key(h): base / f"{i:02}-highlight.mp4" for i, h in enumerate(winners, 1)}
    records = sorted((dict(offset_ms=int(k.split("/")[1]), **v["data"])
                      for k, v in report["stages"].items()
                      if k.startswith("narrative/") and v["state"] == "ready"), key=lambda r: r["offset_ms"])
    evidence = Evidence(calibrate_dialogue(records)[0], timeline.runs())
    picks = Ranking.model_validate(report["stages"]["candidates"]["data"]).highlights
    pending = _remaining(evidence, picks, winners)
    batch = _Offline(sources, timeline, notes)
    batch.legacy_quality = not quality

    def preview(c, current):
        return batch._screen_pick(c, evidence, previews, current, decision["duplicate_events"], optional=True,
                                  legacy_pacing=not new_openings)

    start = perf_counter()
    log = improve(evidence, timeline, pending, winners, budget, preview)
    extra = perf_counter() - start
    decision["contenders"] = log
    if log["warnings"]:
        _save(output / "incomplete.json", log)
        raise ValueError(f"Invalid or missing preview review. Inspect {previews} and incomplete.json")
    files.update(batch.paths)
    for rank, row in enumerate(winners, 1):
        path = new / f"{rank:02}-highlight.mp4"
        copyfile(files[_key(row)], path)
        stages[f"export/{rank}/highlight"]["path"] = str(path.resolve())
    upgraded.update(scope="Shared baseline plus extra trials. Offline observations only. "
                          "Timings exclude QA and copying comparison files.",
                    extra_review_seconds=extra, pending=len(pending),
                    wall_seconds=baseline["wall_seconds"] + extra)
    _save(new / "edits.json", upgraded)
    print(log, extra, flush=True)
    for folder, result in ((base, baseline), (new, upgraded)):
        qa = verify(result, compare=True)
        _save(folder / "qa.json", qa)
        print(folder.name, qa["summary"], flush=True)
        if qa["summary"]["passed"] != report["count"]:
            raise ValueError("Incomplete or invalid exports")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("report", "output", "observations", "screenings"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--budget", type=int, choices=range(4), default=2)
    parser.add_argument("--new-openings", action="store_true", help="Apply updated openings to both passes")
    parser.add_argument("--quality", action="store_true", help="Apply guarded lead-ins, tail and title checks")
    args = parser.parse_args()
    compare(*inputs(args.report), args.output, _read(args.observations), _read(args.screenings), args.budget,
            new_openings=args.new_openings, quality=args.quality)


if __name__ == "__main__":
    main()
