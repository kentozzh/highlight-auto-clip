"""Pair offline opening edits by event and check that the rest of each cut survived."""
import argparse
import hashlib
import json
from pathlib import Path

from clipper.speech import _audio, _detector, _speech


def _read(folder, name):
    return json.loads((folder / name).read_text(encoding="utf-8"))


def _key(h):
    return tuple(h["event_ids"]), h["anchor_id"]


def _offset(before, after):
    a, b = before["spans"], after["spans"]
    delta = b[0]["start_ms"] - a[0]["start_ms"]
    if (delta < 0 or a[0]["end_ms"] != b[0]["end_ms"] or a[1:] != b[1:]
            or before["duration_ms"] - after["duration_ms"] != delta):
        raise ValueError("Comparison requires identical retained intervals after the new in point")
    return delta


def _sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _onset(path, window, offset=0):
    runs = _speech(_detector(), _audio(path, 0, window), 0)
    if any(s.start_ms < offset < s.end_ms for s in runs):
        raise ValueError(f"Cut falls inside detected speech in {path.name}")
    return next((s.start_ms for s in runs if s.start_ms >= offset), None)


def compare(before, after):
    first, last = (_read(d, "edits.json") for d in (before, after))
    if not first["sha256"] or first["sha256"] != last["sha256"]:
        raise ValueError("Source files differ")
    a, b = (d["stages"]["decision"]["data"]["highlights"] for d in (first, last))
    original = {_key(h): (i, h) for i, h in enumerate(a, 1)}
    if (not a or len(a) != len(b) or len(a) != len(original)
            or original.keys() != {_key(h) for h in b}):
        raise ValueError("Cannot pair different or duplicate events")
    qa = [_read(d, "qa.json")["summary"] for d in (before, after)]
    if any(q["passed"] != len(a) or q["failed"] for q in qa):
        raise ValueError("Both versions require complete technical verification")

    rows = []
    for n, new in enumerate(b, 1):
        i, old = original[_key(new)]
        left = before / f"{i:02}-highlight.mp4"
        right = after / f"{n:02}-highlight.mp4"
        delta = _offset(old, new)
        hashes = [_sha(left), _sha(right)]
        if (delta == 0) != (hashes[0] == hashes[1]):
            raise ValueError(f"Unexpected output change for rank {n}")
        row = dict(rank=n, old_rank=i, title=new["title"], event_ids=new["event_ids"],
                   sha256=hashes, removed_ms=delta,
                   duration_ms=[old["duration_ms"], new["duration_ms"]],
                   first_voice_3s_ms=[h["opening_check"]["speech_wait_ms"] for h in (old, new)])
        if delta:
            # Match the first *retained* utterance. Discarded audio can include
            # a previous speaker, so the very first speech is not comparable.
            window = min(new["duration_ms"], 6000)
            start = _onset(left, window+delta, delta)
            current = _onset(right, window)
            row.update(reason=new["omissions"][0]["reason"], retained_voice_ms=[start, current],
                       onset_drift_ms=None if start is None or current is None else current-(start-delta))
        rows.append(row)
    return dict(episodes=len(first["sha256"]), qa=qa,
                wall_seconds=[d["wall_seconds"] for d in (first, last)],
                duration_ms=[sum(h["duration_ms"] for h in group) for group in (a, b)],
                changed=sum(bool(r["removed_ms"]) for r in rows), clips=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("before", "after", "output"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    result = compare(args.before, args.after)
    with args.output.open("x", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(result["changed"], "changed. Duration in ms:", result["duration_ms"])


if __name__ == "__main__":
    main()
