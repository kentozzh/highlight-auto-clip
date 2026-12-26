"""Package tiny local checkpoints only. No original footage or external services."""
import csv
import hashlib
import json
import os
from pathlib import Path
import sys

import pytest

from scripts import package_production as package
from scripts.compare_production import clips
from clipper.store import published_file


def save(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf8")
    return path


def group(root, key="样本", count=1):
    folder = root / key
    folder.mkdir()
    src = folder / "source.mp4"
    src.write_bytes(b"source")
    digest = hashlib.sha256(src.read_bytes()).hexdigest()
    picked, outputs = [], []
    stages = {"merge": {"source": str(src), "data": {"ends": [30000]}},
              "decision": {"data": {"highlights": picked}}}
    for rank in range(1, count + 1):
        start, length = rank * 3000, 1800
        item = dict(title=f"标题 {rank}", first_episode=1, last_episode=1, start_ms=start,
                    end_ms=start+length, duration_ms=length, labels=["建议对照"], quality_score=84,
                    event_ids=[f"S{rank}"], anchor_id="a", review=dict(comment="现场反应", requires_backstory=False))
        picked.append(item)
        for mode in ("highlight", "prefixed"):
            path = folder / f"{rank}-{mode}.mp4"
            path.write_bytes(f"{key} {rank} {mode}".encode())
            metadata = path.stat()
            stages[f"export/{rank}/{mode}"] = dict(state="ready", source=str(src), path=str(path),
                file_fingerprint=[0, 0, metadata.st_size, metadata.st_mtime_ns, 0])
            output = dict(rank=rank, variant=mode, path=str(path), decoded=True, passed=True, errors=[],
                          warnings=[], expected_ms=length, start_ms=start, end_ms=start+length, decoded_frames=7,
                          source_samples=[dict(frame=n, luma_mae=.1) for n in (0, 1, 2, 3, 6)])
            if mode == "prefixed":
                output["prefix_boundary"] = dict(at_ms=length, before_frame=1, after_frame=2)
                output["expected_ms"] += 30000
            elif rank == 1:
                output["warnings"] = ["possible_short_last_shot"]
            outputs.append(output)
    usage = {name: {"requests": 1} for name in ("analysis", "ranking", "review")}
    snapshot = dict(id=key, state="completed", ready_count=2*count, timings={"model_usage": usage},
                    highlights=[dict(h, rank=i) for i, h in enumerate(picked, 1)])
    run = dict(batch=key, run_id=key, count=count, stages=stages, names=["剧集.mp4"], sha256=[digest],
               variants=["highlight", "prefixed"], snapshot=snapshot)
    summary = dict(requested=count, selected=count, planned_exports=2*count, decoded=2*count,
                   passed=2*count, failed=0, warnings=1)
    qa = dict(batch=key, outputs=outputs, summary=summary)
    save(folder / "after.json", run)
    save(folder / "qa.json", qa)
    after = dict(id=key, kind="fresh", title="剧目", batch=key, variants=run["variants"], selected=count,
                 files=2*count, qa=dict(summary, verified=True), quality=dict(items=clips(key, picked, qa)[::-1]))
    return dict(id=key, before={"kind": "fresh"}, after=after, names=run["names"], sha256=[digest])


def test_package_uses_verified_source_names_and_episode_offsets(tmp_path):
    pair = group(tmp_path, "后半部")
    path = tmp_path / "后半部" / "after.json"
    run = json.loads(path.read_text(encoding="utf8"))
    run["names"] = pair["names"] = ["电视剧 - E11.mp4"]
    save(path, run)
    # A stale or edited summary must not overwrite the actual source identity.
    pair["after"]["quality"]["items"][0]["source_names"] = ["电视剧 - E01.mp4"]
    comparison = save(tmp_path / "production.json", {"pairs": [pair]})
    dest = tmp_path / "delivery"
    row, = package.package(comparison, dest)["files"]
    assert row["source_names"] == ["电视剧 - E11.mp4"]
    assert row["source_pieces"] == [
        {"episode": 1, "name": "电视剧 - E11.mp4", "start_ms": 3000, "end_ms": 4800}]
    with (dest / "清单.csv").open(encoding="utf-8-sig", newline="") as stream:
        a, b = csv.DictReader(stream)
    assert a["原片文件名"] == b["原片文件名"] == "电视剧 - E11.mp4"
    assert a["原片区间毫秒"] == b["原片区间毫秒"] == "3000–4800"


def test_source_pieces_preserve_omissions_and_episode_boundaries():
    clip = dict(first_episode=1, last_episode=3, start_ms=200, end_ms=4600,
                spans=[dict(start_ms=200, end_ms=1100), dict(start_ms=4100, end_ms=4600)])
    parts = package._source_pieces(clip, [1000, 3800, 6000],
                                    [r"C:\素材\E11.mp4", "E12.mp4", "show/E13.mp4"])
    assert parts == [
        dict(episode=1, name="E11.mp4", start_ms=200, end_ms=1000),
        dict(episode=2, name="E12.mp4", start_ms=0, end_ms=100),
        dict(episode=3, name="E13.mp4", start_ms=300, end_ms=800)]


def test_atomic_delivery_includes_page_and_fails_closed(tmp_path, monkeypatch):
    from scripts import review_page

    comparison = save(tmp_path / "production.json", {"pairs": [group(tmp_path)]})
    dest = tmp_path / "review"
    build = review_page.build

    def interrupted(staging):
        assert not dest.exists()
        (staging / "manifest.json").write_text("{}", encoding="utf8")
        build(staging)

    with monkeypatch.context() as patch:
        patch.setattr(review_page, "build", interrupted)
        with pytest.raises(KeyError):
            package.package(comparison, dest, with_review=True)
    assert not dest.exists()
    manifest = package.package(comparison, dest, with_review=True)
    page = (dest / "review.html").read_text(encoding="utf8")
    assert "__PAYLOAD__" not in page
    assert manifest["files"][0]["files"]["highlight"]["sha256"] in page


def test_package_only_fresh_pairs_in_report_and_rank_order(tmp_path, monkeypatch):
    pairs = [group(tmp_path, "乙", 2), {"id": "旧版", "after": {"kind": "supplement"}}, group(tmp_path, "甲")]
    comparison = save(tmp_path / "comparison.json", {"pairs": pairs})
    labels = save(tmp_path / "labels.json", {"乙": {"series": "家庭悬疑", "titles": {"1": "男孩, 回家"},
                                                      "notes": {"1": "复看片尾"}}})
    out = tmp_path / "delivery"
    monkeypatch.setattr(sys, "argv", ["package_production", "--comparison", str(comparison),
                                      "--labels", str(labels), "--out", str(out)])
    package.main()
    assert {p.name for p in out.iterdir()} == {"清单.csv", "manifest.json", "独立版", "前置版"}
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf8"))
    assert manifest["count"] == 3 and manifest["file_count"] == 6
    assert [(r["id"], r["rank"]) for r in manifest["files"]] == [("乙", 1), ("乙", 2), ("甲", 1)]
    first = manifest["files"][0]
    assert first["series"] == "家庭悬疑" and first["title"] == "男孩, 回家"
    assert first["original_title"] == "标题 1" and first["comment"] == "现场反应"
    assert first["labels"] == ["建议对照"] and first["event_ids"] == ["S1"] and first["score"] == 84
    assert "复看片尾" in first["warning"] and "短镜头" in first["warning"]
    for row in manifest["files"]:
        for mode, file in row["files"].items():
            raw = tmp_path / row["id"] / f"{row['rank']}-{mode}.mp4"
            copy = out / file["url"]
            assert not Path(file["url"]).is_absolute() and "\\" not in file["url"]
            assert raw.read_bytes() == copy.read_bytes() and not raw.samefile(copy)
            assert file["sha256"] == hashlib.sha256(raw.read_bytes()).hexdigest()
            assert file["prefix_boundary_ms"] == (1800 if mode == "prefixed" else None)
            assert file["duration_ms"] == (31800 if mode == "prefixed" else 1800)
    with (out / "清单.csv").open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 6 and rows[0]["标题"] == first["title"]
    assert rows[1]["相对路径"] == first["files"]["prefixed"]["url"]
    with pytest.raises(FileExistsError):
        package.package(comparison, out)
    assert (out / "清单.csv").is_file()


@pytest.mark.parametrize("key", ["../wrong", ".", "..", "汉/字", r"..\escape", "C:bad", "CON", "folder."])
def test_reject_unsafe_group_before_reading(tmp_path, key):
    pair = {"id": key, "after": {"kind": "fresh"}}
    with pytest.raises(ValueError):
        package.package(save(tmp_path / "comparison.json", dict(pairs=[pair])), tmp_path / "new")
    assert not (tmp_path / "new").exists()


@pytest.mark.parametrize("fault", ["identity", "audit", "verdict", "decode", "resume", "source", "media",
                                   "path", "external", "wrong_cut", "boundary", "title", "duplicate_rank"])
def test_inconsistent_or_unsafe_records_leave_no_delivery(tmp_path, fault):
    pair = group(tmp_path)
    folder = tmp_path / pair["id"]
    run = json.loads((folder / "after.json").read_text(encoding="utf8"))
    qa = json.loads((folder / "qa.json").read_text(encoding="utf8"))
    item = pair["after"]["quality"]["items"][0]
    if fault == "identity":
        pair["after"]["batch"] = "other"
    elif fault == "audit":
        qa["batch"] = "other"
    elif fault == "verdict":
        item["files"]["prefixed"]["passed"] = False
    elif fault == "decode":
        qa["outputs"][1]["decoded"] = False
    elif fault == "resume":
        run["resumed"] = True
    elif fault == "source":
        (folder / "source.mp4").write_bytes(b"modified")
    elif fault == "media":
        (folder / "1-highlight.mp4").write_bytes(b"modified")
    elif fault == "path":
        item["files"]["highlight"]["path"] = str(folder / "1-prefixed.mp4")
    elif fault == "external":
        outside = tmp_path / "different.mp4"
        outside.write_bytes(b"elsewhere")
        stage = run["stages"]["export/1/highlight"]
        stage.pop("file_fingerprint")
        stage["path"] = item["files"]["highlight"]["path"] = qa["outputs"][0]["path"] = str(outside)
    elif fault == "wrong_cut":
        qa["outputs"][0]["start_ms"] += 10
    elif fault == "boundary":
        qa["outputs"][1]["prefix_boundary"]["at_ms"] += 1
    elif fault == "title":
        item["title"] = "错配的标题"
    elif fault == "duplicate_rank":
        pair["after"]["quality"]["items"].append(item)
    save(folder / "after.json", run)
    save(folder / "qa.json", qa)
    with pytest.raises(ValueError):
        package.package(save(tmp_path / "comparison.json", dict(pairs=[pair])), tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_csv_formula_and_windows_filename_safety(tmp_path):
    cmp = save(tmp_path / "comparison.json", dict(pairs=[group(tmp_path)]))
    opts = {"series": "\t+1/2", "titles": {"1": "\n=cmd?../a\\b:*<>\"#%" + "长"*150},
            "notes": {"1": "@danger\nline"}}
    out = tmp_path / "result"
    item, = package.package(cmp, out, save(tmp_path / "labels.json", {"样本": opts}))["files"]
    path = out / item["files"]["highlight"]["url"]
    assert path.is_file() and path.parent == out / "独立版"
    assert not set('<>:"/\\|?*#%').intersection(path.name)
    with (out / "清单.csv").open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 2
    assert all(rows[0][k].startswith("'") for k in ["标题", "剧目", "建议复核"])


def test_no_partial_directory_after_copy_error_or_writing_among_sources(tmp_path, monkeypatch):
    cmp = save(tmp_path / "comparison.json", dict(pairs=[group(tmp_path)]))
    with pytest.raises(ValueError):
        package.package(cmp, tmp_path / "样本" / "inside")
    real = package._copy

    def fail_second(source, dest):
        if dest.parent.name == "前置版":
            raise OSError("unavailable")
        return real(source, dest)

    monkeypatch.setattr(package, "_copy", fail_second)
    before = set(tmp_path.iterdir())
    with pytest.raises(OSError):
        package.package(cmp, tmp_path / "out")
    assert set(tmp_path.iterdir()) == before


def hashed_group(root):
    pair = group(root)
    path = root / pair["id"] / "after.json"
    run = json.loads(path.read_text(encoding="utf8"))
    for key, stage in run["stages"].items():
        if key.startswith("export/"):
            stage.update(published_file(Path(stage["path"])))
    save(path, run)
    return pair


def test_package_checks_stage_hash_even_with_older_summary(tmp_path):
    pair = hashed_group(tmp_path)
    cmp = save(tmp_path / "comparison.json", dict(pairs=[pair]))
    result = package.package(cmp, tmp_path / "out")
    details = result["files"][0]["files"]["highlight"]
    assert details["sha256"] == hashlib.sha256((tmp_path / "out" / details["url"]).read_bytes()).hexdigest()
    assert set(details) == {"url", "sha256", "duration_ms", "passed", "warnings", "prefix_boundary_ms"}


@pytest.mark.parametrize("fault", ["before", "summary", "source", "after_read", "stream", "destination"])
def test_digest_or_identity_change_prevents_publication(tmp_path, monkeypatch, fault):
    pair = hashed_group(tmp_path)
    item = pair["after"]["quality"]["items"][0]
    for details in item["files"].values():
        details["sha256"] = hashlib.sha256(Path(details["path"]).read_bytes()).hexdigest()
    source = Path(item["files"]["highlight"]["path"])
    if fault == "before":
        stat = source.stat()
        source.write_bytes(b"x" * stat.st_size)
        os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    elif fault == "summary":
        item["files"]["highlight"]["sha256"] = "0" * 64
    orig = package._copy
    copied = []

    def substitute(src, dest):
        if src == source and fault == "source":
            src.write_bytes(b"x" * src.stat().st_size)
        digest = orig(src, dest)
        copied.append(dest)
        if src == source and fault == "after_read":
            replacement = src.with_suffix(".tmp")
            replacement.write_bytes(src.read_bytes())
            replacement.replace(src)
        if src == source and fault == "stream":
            return "0" * 64
        if len(copied) == 2 and fault == "destination":
            copied[0].write_bytes(b"x" * copied[0].stat().st_size)
        return digest

    monkeypatch.setattr(package, "_copy", substitute)
    cmp = save(tmp_path / "comparison.json", dict(pairs=[pair]))
    before = set(tmp_path.iterdir())
    with pytest.raises(ValueError):
        package.package(cmp, tmp_path / "out")
    assert set(tmp_path.iterdir()) == before
    if fault in {"before", "summary"}:
        assert not copied
