"""Package fresh, audited pairs from a comparison report without rendering or submitting media."""
import argparse
import csv
import hashlib
import json
from pathlib import Path, PureWindowsPath
import re
from tempfile import TemporaryDirectory
import unicodedata

from clipper.store import _version
from scripts.check_catalog import _hash
from scripts.compare_production import _kind, clips, validate
from scripts.verify_outputs import _spans


_VARIANTS = {"highlight": "独立版", "prefixed": "前置版"}
_WARNINGS = {"black_frames_at_edge": "片头或片尾有黑帧", "possible_short_last_shot": "片尾可能有短镜头",
             "silent_audio": "可能没有声音", "true_peak_at_or_above_0_dbtp": "真峰值达到或超过 0 dBTP"}


def _read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _inside(folder, value):
    path = Path(value)
    if not path.is_absolute():
        path = folder / path
    if (".." in path.parts or not path.is_relative_to(folder)
            or any(":" in part for part in path.relative_to(folder).parts)):
        raise ValueError(f"Unexpected path outside the group: {value}")
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(folder) or not resolved.is_file():
        raise ValueError(f"Unexpected file outside the group: {value}")
    return resolved


def _source_pieces(clip, ends, names):
    """Locate each retained piece in its original episode, including cuts across files."""
    pieces = []
    if len(names) != len(ends):
        raise ValueError("Missing original episode names")
    for start, end in _spans(clip, ends):
        for i, (lo, hi) in enumerate(zip([0] + ends, ends)):
            left, right = max(lo, start), min(hi, end)
            if left < right:
                pieces.append(dict(episode=i+1, name=PureWindowsPath(names[i]).name,
                                   start_ms=left-lo, end_ms=right-lo))
    return pieces


def _verified(folder, pair):
    """Bind every report and every path to this group before opening any media."""
    run = _read(_inside(folder, folder / "after.json"))
    audit = _read(_inside(folder, folder / "qa.json"))
    group, after = pair["id"], pair["after"]
    snapshot = run["snapshot"]
    if (after["id"] != group or after["batch"] != run["batch"] or snapshot.get("id") != run["batch"]
            or _kind(run, snapshot["timings"]) != "fresh"
            or any(pair[k] != run[k] for k in ("sha256", "names"))
            or set(run["variants"]) != set(_VARIANTS) or after["variants"] != run["variants"]
            or after["qa"] != dict(audit["summary"], verified=bool(after["selected"]))):
        raise ValueError(f"Comparison does not match fresh run and audit for {group}")
    stages = run["stages"]
    source = Path(stages["merge"]["source"])
    if not source.is_absolute():
        source = folder / source
    stages["merge"]["source"] = str(source)
    inputs = {_inside(folder, source if n == 1 else source.with_name(f"source-{n}.mp4"))
              for n in range(1, len(run["sha256"]) + 1)}
    by_rank = {}
    for qa in audit["outputs"]:
        rank, mode = qa["rank"], qa["variant"]
        if type(rank) is not int or rank < 1 or mode not in _VARIANTS:
            raise ValueError("Invalid audit output key")
        stage = stages[f"export/{rank}/{mode}"]
        path = _inside(folder, qa["path"])
        if (path.suffix.lower() != ".mp4" or path in inputs or path != _inside(folder, stage["path"])
                or _inside(folder, stage["source"]) not in inputs
                or qa.get("passed") is not True or qa.get("decoded") is not True):
            raise ValueError(f"Unverified export for {group} #{rank} {mode}")
        # The comparison validator opens paths as recorded. In particular,
        # never let a relative path fall through to the process working directory.
        stage["source"] = str(_inside(folder, stage["source"]))
        qa["path"] = stage["path"] = str(path)
        by_rank[rank, mode] = (path, dict(qa, _source_version=_version(path, path.stat())))

    # Same checks as compare_production, including source hashes, fingerprints,
    # frame comparisons, cut durations and the prefixed restart position.
    selected = validate(run, audit)
    items = sorted(after["quality"]["items"], key=lambda row: row["rank"])
    if (after["selected"] != len(selected) or after["files"] != len(by_rank)
            or len(items) != len(selected)):
        raise ValueError(f"Selected count mismatch for {group}")
    for rank, (item, expected, saved) in enumerate(
            zip(items, clips(group, selected, audit, stages), snapshot["highlights"], strict=True), 1):
        for mode in _VARIANTS:
            details = item["files"][mode]
            details["path"] = str(_inside(folder, details["path"]))
            # A summary created by an older build may omit this field. Never
            # overwrite a conflicting digest supplied in the comparison.
            if "sha256" in expected["files"][mode]:
                details.setdefault("sha256", expected["files"][mode]["sha256"])
        if (type(item["rank"]) is not int or any(item.get(k) != v for k, v in expected.items())
                or saved["rank"] != rank or saved["title"] != item["title"]
                or saved["review"] != selected[rank-1]["review"]):
            raise ValueError(f"Inconsistent selection for {group} #{rank}")
        pieces = _source_pieces(selected[rank-1], stages["merge"]["data"]["ends"], run["names"])
        located = dict(item, source_names=[p["name"] for p in pieces], source_pieces=pieces)
        yield located, saved["review"].get("comment", ""), {v: by_rank[rank, v] for v in _VARIANTS}


def _text(value):
    if not isinstance(value, str):
        raise ValueError("Expected a text label")
    return " ".join("".join(" " if unicodedata.category(c) in ("Cc", "Cf") else c
                            for c in value).split())


def _filename(text):
    safe = re.sub(r'[<>:"/\\|?*#%]+', "_", _text(text))
    return safe.encode("utf8")[:210].decode("utf8", "ignore").rstrip(" .") + ".mp4"


def _cell(value):
    if isinstance(value, str):
        value = _text(value)
        if unicodedata.normalize("NFKC", value).startswith(("=", "+", "-", "@")):
            return "'" + value
    return value


def _copy(source, dest):
    digest = hashlib.sha256()
    with source.open("rb") as src, dest.open("xb") as dst:
        while chunk := src.read(1024 * 1024):
            digest.update(chunk)
            dst.write(chunk)
    return digest.hexdigest()


def _deliver(directory, index, after, record, options):
    item, comment, verified = record
    rank = str(item["rank"])
    series = _text(options.get("series") or after["title"])
    title = _text(options.get("titles", {}).get(rank) or item["title"])
    note = _text(options.get("notes", {}).get(rank, ""))
    notices = [note] if note else []
    name = _filename(f"{index:02d}_{series}_{title}")
    files = {}
    for mode, label in _VARIANTS.items():
        source, qa = verified[mode]
        path = Path(label, name)
        if _version(source, source.stat()) != qa["_source_version"]:
            raise ValueError(f"Export changed before copying: {source.name}")
        digest = _copy(source, directory / path)
        if (digest != item["files"][mode].get("sha256", digest)
                or _version(source, source.stat()) != qa["_source_version"]):
            raise ValueError(f"Export changed during copying: {source.name}")
        for code in qa["warnings"]:
            notices.append(f"{label}（{_WARNINGS.get(code, code)}）")
        files[mode] = dict(url=path.as_posix(), sha256=digest, duration_ms=qa["expected_ms"],
                           passed=True, warnings=qa["warnings"],
                           prefix_boundary_ms=qa["prefix_boundary"]["at_ms"] if mode == "prefixed" else None)
    return dict(item, index=index, batch=after["batch"], series=series, original_title=item["title"],
                title=title, comment=comment, warning="；".join(notices), files=files)


def _write_csv(path, records):
    with path.open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["序号", "来源", "剧目", "批内名次", "起始集", "终止集", "版本", "标题", "文件时长毫秒",
                         "排序分", "依赖前情", "标签", "建议复核", "相对路径", "SHA-256", "原标题", "复核评语", "回接点毫秒",
                         "原片文件名", "原片区间毫秒"])
        for row in records:
            pieces = row.get("source_pieces", [])
            originals = " / ".join(p["name"] for p in pieces)
            intervals = " / ".join(f'{p["start_ms"]}–{p["end_ms"]}' for p in pieces)
            for mode, f in row["files"].items():
                values = [row["index"], row["id"], row["series"], row["rank"], row["first_episode"],
                          row["last_episode"], _VARIANTS[mode], row["title"], f["duration_ms"], row["score"],
                          "是" if row["requires_backstory"] else "否", "、".join(row["labels"]), row["warning"],
                          f["url"], f["sha256"], row["original_title"], row["comment"], f["prefix_boundary_ms"],
                          originals, intervals]
                writer.writerow(map(_cell, values))


def package(comparison: Path, out: Path, labels: Path | None = None, *, with_review=False):
    comparison = comparison.resolve(strict=True)
    root = comparison.parent
    if out.exists() or out.is_symlink():
        raise FileExistsError(out)
    out = out.resolve()
    overrides = _read(labels) if labels else {}
    plan, seen = [], set()
    for pair in _read(comparison)["pairs"]:
        group, after = pair["id"], pair["after"]
        if (not re.fullmatch(r"[\w-]+", group) or group.casefold() in seen
                or re.fullmatch(r"CON|PRN|AUX|NUL|COM\d|LPT\d", group, re.I)):
            raise ValueError(f"Invalid or duplicate group: {group}")
        seen.add(group.casefold())
        folder = root / group
        if out.is_relative_to(folder):
            raise ValueError("Output directory must be separate from input groups")
        if after["kind"] != "fresh":
            continue
        if folder.resolve(strict=True) != folder:
            raise ValueError(f"Redirected group directory: {group}")
        for record in _verified(folder, pair):
            plan.append((after, record, overrides.get(group, {})))
    if not plan:
        raise ValueError("No fresh, verified pairs to deliver")
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent) as temp:
        staging = Path(temp, "delivery")
        for name in _VARIANTS.values():
            (staging / name).mkdir(parents=True)
        files = [_deliver(staging, i, *entry) for i, entry in enumerate(plan, 1)]
        manifest = dict(count=len(files), file_count=2*len(files), files=files)
        _write_csv(staging / "清单.csv", files)
        (staging / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf8")
        # Both paths re-read the staged bytes. Build the page before publishing
        # so that even a template or manifest failure leaves no partial package.
        if with_review:
            from scripts.review_page import build
            build(staging)
        else:
            for item in files:
                for entry in item["files"].values():
                    if _hash(_inside(staging, entry["url"])) != entry["sha256"]:
                        raise ValueError(f"Staged file SHA-256 mismatch: {entry['url']}")
        if out.exists() or out.is_symlink():
            raise FileExistsError(out)
        staging.rename(out)
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--comparison", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--labels", type=Path)
    parser.add_argument("--with-review", action="store_true",
                        help="Verify all copied media and publish the offline review page in the same step")
    args = parser.parse_args()
    try:
        result = package(args.comparison, args.out, args.labels, with_review=args.with_review)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        parser.error(str(exc))
    print(json.dumps({"count": result["count"], "file_count": result["file_count"]}))


if __name__ == "__main__":
    main()
