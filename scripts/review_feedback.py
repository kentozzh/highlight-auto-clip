"""Count local first-view responses for one review package, separately by question."""
import argparse
from collections import Counter
import json
from pathlib import Path
import re


# The first answer in each tuple names the rate. "Unsure" stays in its denominator.
_OPTIONS = {
    "choice": ("clear", "context", "unsure"),
    "opening": ("hooked", "uninterested", "unsure"),
    "ending": ("complete", "incomplete", "unsure"),
    "audio": ("abrupt", "smooth", "unsure"),
}


def _key(row):
    group, rank = row["id"], row["rank"]
    if not isinstance(group, str) or not group or type(rank) is not int or rank <= 0:
        raise ValueError("Expected a group and positive integer rank")
    return group, rank


def _answers(row, legacy):
    # The original comprehension answer stays at the top level for old players.
    if legacy and any(k in row for k in ("session", "watched", "opening", "ending", "audio")):
        raise ValueError("Missing review session")
    for field, options in _OPTIONS.items():
        if field == "choice":
            if row["choice"] is None and row["saw_context"] is None and row.get("watched") is None:
                continue
            value, entry = row["choice"], row
        elif field in row:
            entry = row[field]
            value = entry.get("value") if isinstance(entry, dict) else None
        else:
            continue
        if value not in options or type(entry.get("saw_context")) is not bool:
            raise ValueError(f"Invalid answer or missing context flag for {field}")
        if not legacy and type(entry.get("watched")) is not bool:
            raise ValueError(f"Missing playback flag for {field}")
        if entry["saw_context"]:
            state = "after_context"
        elif legacy:
            state = "unknown_playback"
        else:
            state = "first" if entry["watched"] else "incomplete_playback"
        yield field, value, state


def report(manifest, exports):
    """One export per page session. Neither page IDs nor playback prove viewer identity."""
    media, clips = {}, {}
    for item in manifest["files"]:
        key = _key(item)
        digest = item["files"]["highlight"]["sha256"]
        if key in media or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("Duplicate clip or invalid highlight digest")
        media[key] = digest
        clips[key] = dict(index=item["index"], id=key[0], rank=key[1],
                          first={k: Counter() for k in _OPTIONS})
    if not media or len(media) != manifest["count"]:
        raise ValueError("Expected a complete manifest")

    questions = {k: dict(first=dict.fromkeys(options, 0), first_count=0, after_context=0,
                         incomplete_playback=0, unknown_playback=0, unanswered=0)
                 for k, options in _OPTIONS.items()}
    sessions, complete = set(), set()
    for rows in exports:
        if not isinstance(rows, list) or not rows or not all(isinstance(r, dict) for r in rows):
            raise ValueError("Expected a nonempty list of responses")
        session = rows[0].get("session")
        legacy = session is None
        if not legacy and (not isinstance(session, str) or not session.strip()):
            raise ValueError("Missing review session")
        # Old exports have no page ID. At least reject exact duplicate sets.
        token = session if not legacy else json.dumps(sorted(rows, key=_key), sort_keys=True)
        if (legacy, token) in sessions:
            raise ValueError("Duplicate review export. Supply the last export per session.")
        sessions.add((legacy, token))
        for counts in questions.values():
            counts["unanswered"] += len(media)
        seen = set()
        for row in rows:
            key = _key(row)
            if row.get("session") != session or key in seen or key not in media or row["sha256"] != media[key]:
                raise ValueError(f"Mixed session, repeated clip or wrong package for {key}")
            seen.add(key)
            answers = list(_answers(row, legacy))
            if not answers:
                raise ValueError("Empty response")
            if sum(state == "first" for _, _, state in answers) == len(_OPTIONS):
                complete.add(key)
            for field, value, state in answers:
                counts = questions[field]
                counts["unanswered"] -= 1
                if state == "first":
                    clips[key]["first"][field][value] += 1
                    counts["first"][value] += 1
                    counts["first_count"] += 1
                else:
                    counts[state] += 1
    for field, counts in questions.items():
        target, n = _OPTIONS[field][0], counts["first_count"]
        counts[target + "_rate"] = round(counts["first"][target] / n, 6) if n else None
    return dict(exports=len(sessions), package_clips=len(media), complete_first_clips=len(complete),
                questions=questions, clips=list(clips.values()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Review package containing manifest.json")
    parser.add_argument("exports", type=Path, nargs="*", help="Latest JSON per page session")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    try:
        def read(path):
            return json.loads(path.read_text(encoding="utf-8-sig"))

        result = report(read(args.directory / "manifest.json"), map(read, args.exports))
        if args.out:
            with args.out.open("x", encoding="utf8") as stream:
                json.dump(result, stream, ensure_ascii=False, indent=2)
        print(json.dumps(result))
    except (OSError, ValueError, TypeError, KeyError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
