"""Render offline review copies of single-episode tails flagged by verify_outputs.

Keep every audio packet and the original out point. Originals and paid
screenings stay untouched. A review copy never inherits a screening verdict.
"""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess

from clipper.edges import _fractional_hold, _frames, _picture_hold, _proposal
from clipper.media import Span, export, media_timeout
from clipper.timeline import Timeline
from scripts.verify_outputs import verify


def _audio_hash(path):
    return subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-map", "0:a:0",
         "-c:a", "copy", "-f", "hash", "-hash", "sha256", "-"],
        check=True, capture_output=True, timeout=media_timeout(),
    ).stdout.decode("ascii").strip()


def _hold(source, track, local, expected_frames):
    frames = _frames(source, track.origin, local.end_ms)
    proposal = _proposal(frames, local.end_ms)
    if not proposal and expected_frames == 1 and local.end_ms-local.start_ms >= 501:
        return _fractional_hold(source, frames, local.end_ms)
    if not proposal or proposal[0] != proposal[1]:
        return 0
    boundary = proposal[0]
    if boundary - local.start_ms < 500:
        return 0
    return _picture_hold(source, boundary, local.end_ms, expected_frames=expected_frames)


def prepare(report, audit, dest):
    if report["batch"] != audit["batch"]:
        raise ValueError("Audit belongs to a different batch")
    stages = report["stages"]
    layout = stages["merge"]["data"]
    timeline = Timeline.model_validate(layout)
    clips = stages["decision"]["data"]["highlights"]
    variants = report["variants"]
    approved = []
    for item in audit["outputs"]:
        if (item["variant"] != "highlight" or not item["passed"]
                or item.get("short_tail_transition") != "cut"):
            continue
        rank = item["rank"]
        clip = clips[rank - 1]
        stage = stages[f"export/{rank}/highlight"]
        if (Path(stage["path"]).resolve() != Path(item["path"]).resolve()
                or clip["start_ms"] != item["start_ms"] or clip["end_ms"] != item["end_ms"]):
            raise ValueError("Audit no longer matches the selected highlight")
        if clip.get("tail_hold_ms") or len(clip.get("spans") or []) > 1:
            continue
        parts = timeline.pieces(Span(clip["start_ms"], clip["end_ms"]))
        if len(parts) != 1:
            continue
        track, local = parts[0]
        source = Path(stage["source"])
        if track.number > 1:
            source = source.with_name(f"source-{track.number}.mp4")
        with source.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != report["sha256"][track.number - 1]:
                raise ValueError("Input media changed")
        hold = _hold(source, track, local, item["short_tail_frames"])
        if hold:
            approved.append((rank, source, track, local, hold))
    if not approved:
        raise ValueError("No eligible short tails")
    dest.mkdir(parents=True, exist_ok=False)
    edits = []
    draft = {"merge": {"data": layout}, "decision": {"data": {"highlights": edits}}}
    for i, (rank, source, track, local, hold) in enumerate(approved, 1):
        clip = clips[rank - 1]
        edits.append(dict(original_rank=rank, first_episode=track.number, last_episode=track.number,
                          start_ms=clip["start_ms"], end_ms=clip["end_ms"], tail_hold_ms=hold))
        for variant in variants:
            original = stages[f"export/{rank}/{variant}"]
            if original["state"] != "ready":
                raise ValueError("Expected a completed original")
            path = export(source, [local], variant, dest / f"{rank}-{variant}.mp4",
                          attenuation_db=clip.get("attenuation_db", 0), tail_hold_ms=hold,
                          tail_fade_ms=clip.get("tail_fade_ms", 0))
            digest = _audio_hash(path) if track.audio else None
            if track.audio and (not digest or digest != _audio_hash(original["path"])):
                raise ValueError(f"Audio changed at rank {rank}")
            draft[f"export/{i}/{variant}"] = dict(state="ready", source=original["source"],
                                                   path=str(path), audio_hash=digest)
    result = dict(batch=report["batch"], count=len(edits), variants=variants, stages=draft,
                  screening="unreviewed", model_calls=0)
    audit = verify(result, max_sample_mae=5)
    for item in audit["outputs"]:
        item["original_rank"] = edits[item["rank"]-1]["original_rank"]
    for name, content in (("drafts.json", result), ("qa.json", audit)):
        (dest / name).write_text(json.dumps(content, indent=2, ensure_ascii=False), encoding="utf8")
    return audit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("report", "audit", "output"):
        parser.add_argument("--" + flag, required=True, type=Path)
    args = parser.parse_args()
    audit = prepare(json.loads(args.report.read_text(encoding="utf8")),
                    json.loads(args.audit.read_text(encoding="utf8")), args.output.resolve())
    print(json.dumps(audit["summary"]))
    if audit["summary"]["failed"] or audit["summary"]["short_tails"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
