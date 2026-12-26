import hashlib
import json
import sys

import pytest

from scripts.check_catalog import catalog, main


def saved(root, key, name="Show - E001.mp4", *, payload=None):
    source = root / f"{key}.mp4"
    source.write_bytes(payload or key.encode())
    clip = dict(start_ms=100, end_ms=300, first_episode=1, last_episode=1, duration_ms=200,
                quality_score=77, review=dict(requires_backstory=True))
    stages = {"merge": dict(source=str(source), data={"ends": [1000]}),
              "decision": dict(data={"highlights": [clip]})}
    usage = {phase: dict(requests=1, total_tokens=10) for phase in ("analysis", "ranking", "review")}
    run = dict(batch=key, names=[name], sha256=[hashlib.sha256(source.read_bytes()).hexdigest()],
               count=1, variants=["highlight", "prefixed"], stages=stages,
               wall_seconds=14.5, snapshot=dict(state="completed", timings=dict(model_usage=usage)))
    qa = dict(batch=key, outputs=[])
    for variant in run["variants"]:
        path = root / f"{key}-{variant}.mp4"
        path.write_bytes(b"output")
        stages[f"export/1/{variant}"] = dict(state="ready", source=str(source), path=str(path))
        row = dict(rank=1, variant=variant, path=str(path), start_ms=100, end_ms=300,
                   warnings=[], expected_ms=200 if variant == "highlight" else 1200,
                   decoded=True, passed=True, decoded_frames=7,
                   source_samples=[dict(frame=n, luma_mae=0.2) for n in (0, 1, 2, 3, 6)])
        if variant == "prefixed":
            row["prefix_boundary"] = dict(at_ms=200, before_frame=1, after_frame=2)
        qa["outputs"].append(row)
    return run, qa


def test_catalog_keeps_legacy_replays_and_retries_separate(tmp_path):
    a, qa = saved(tmp_path, "a")
    b, qb = saved(tmp_path, "b", "Other show - E002.mp4")
    c, qc = saved(tmp_path, "c", "Other show - E008.mp4")
    b.update(mode="legacy_single", provenance=dict(old_usage=dict(total_tokens=99)))
    b["snapshot"].pop("timings")
    c["resumed"] = True
    qb["outputs"][0]["warnings"] = ["black_frames_at_edge"]
    summary = catalog([("A", a, qa), ("B", b, qb), ("B", c, qc), ("B", {**c, "cloud_calls": 0}, qc)])
    assert summary["series_count"] == 2
    assert summary["unique_sources"] == 3
    assert summary["episodes_by_series"] == {"A": 1, "B": 2}
    assert summary["fresh_verified_series"] == ["A"]
    assert not summary["cross_series_fresh_verified"]
    fresh, old, resumed, offline = summary["runs"]
    assert fresh["kind"] == "fresh" and fresh["verified_files"] == 2
    assert fresh["requests"] == 3 and fresh["reported_tokens"] == 30 and fresh["wall_seconds"] == 14.5
    assert fresh["needs_backstory"] == 1 and fresh["mean_recorded_score"] == 77
    assert fresh["cuts"][0]["duration_ms"] == 200
    assert old["kind"] == "legacy_single" and old["warned_files"] == 1
    assert old["legacy_tokens"] == 99 and old["reported_tokens"] is None
    assert resumed["kind"] == "resumed_or_cached"
    assert offline["kind"] == "offline" and offline["new_sources"] == 0
    assert offline["requests"] == offline["reported_tokens"] == 0


def test_fresh_coverage_requires_every_file_and_reported_count(tmp_path):
    a, qa = saved(tmp_path, "a")
    b, qb = saved(tmp_path, "b", "Other - E002.mp4")
    runs = [("A", a, qa), ("B", b, qb)]
    assert catalog(runs)["cross_series_fresh_verified"]
    b["count"] = 2
    assert not catalog(runs)["cross_series_fresh_verified"]
    b["count"] = 1
    qb["outputs"][0]["source_samples"][0]["luma_mae"] = 5.01
    assert not catalog(runs)["cross_series_fresh_verified"]
    qb["outputs"][1].pop("prefix_boundary")
    assert catalog(runs)["runs"][1]["verified_files"] == 0


@pytest.mark.parametrize("same_content", [False, True])
def test_aliases_cannot_inflate_show_count(tmp_path, same_content):
    a = saved(tmp_path, "a")
    b = (saved(tmp_path, "b", "Renamed - E001.mp4", payload=b"a") if same_content
         else saved(tmp_path, "b", "Show - E009.mp4"))
    with pytest.raises(ValueError, match="different series"):
        catalog([("first", *a), ("second", *b)])


@pytest.mark.parametrize("fault", ["synthetic", "input", "batch", "missing", "duplicate", "path", "cut", "duration",
                                   "output", "hold"])
def test_bad_artifacts_are_rejected(tmp_path, fault):
    run, qa = saved(tmp_path, "run")
    if fault == "synthetic":
        run["mode"] = "synthetic"
    elif fault == "input":
        (tmp_path / "run.mp4").write_bytes(b"changed")
    elif fault == "batch":
        qa["batch"] = "other"
    elif fault == "missing":
        qa["outputs"].pop()
    elif fault == "duplicate":
        qa["outputs"][1] = qa["outputs"][0]
    elif fault == "path":
        qa["outputs"][0]["path"] = "missing"
    elif fault == "cut":
        qa["outputs"][0]["start_ms"] = 99
    elif fault == "output":
        run["stages"]["export/1/highlight"]["file_fingerprint"] = [1, 1, 500, 5, 5]
    elif fault == "hold":
        qa["outputs"][0]["tail_hold_ms"] = 20
    else:
        qa["outputs"][1]["expected_ms"] = 200
    with pytest.raises(ValueError):
        catalog([("show", run, qa)])


def test_cli_does_not_export_paths_or_overwrite_runs(tmp_path, monkeypatch):
    run, qa = saved(tmp_path, "source")
    report, audit, dest = [tmp_path / f"{key}.json" for key in ("report", "qa", "catalog")]
    report.write_text(json.dumps(run), encoding="utf8")
    audit.write_text(json.dumps(qa), encoding="utf8")
    monkeypatch.setattr(sys, "argv", ["check_catalog", "--run", "A", str(report), str(audit),
                                     "--out", str(dest)])
    main()
    text = dest.read_text(encoding="utf8")
    assert "source.mp4" not in text and "Show - E001" not in text
    assert json.loads(text)["episodes_by_series"] == {"A": 1}
    with pytest.raises(FileExistsError):
        main()
