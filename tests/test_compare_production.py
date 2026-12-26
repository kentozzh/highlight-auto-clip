import hashlib
import json
import os
import sys

import pytest

from clipper.batch import _digest
from clipper.store import published_file
from scripts.compare_production import combined_delivery, compare, main, reviews, screening


def sample(root, label, *, show="Show", selected=1, target=1):
    folder = root / label
    folder.mkdir()
    source = folder / "source.mp4"
    source.write_bytes(show.encode())
    path = folder / "clip.mp4"
    decision = dict(highlights=[], shortage_reason="no accepted clips" if not selected else "")
    stages = {"merge": dict(source=str(source), data={"ends": [1000]}), "decision": dict(data=decision),
              "candidates": dict(data={"highlights": [{"anchor_id": "a"}, {"anchor_id": "b"}]})}
    for anchor, start, accepted in [("a", 0, False), ("a", 100, bool(selected)), ("b", 150, False)]:
        edit = dict(start_ms=start, end_ms=500, duration_ms=500-start)
        events = ["scene"]
        key = "review/" + _digest([events, anchor, edit])
        review = dict(title="Answer", matches_event=True, missing_payoff=not accepted, broken_speech=False,
                      misleading=False, missing_referent=False, abrupt_audio=not accepted, requires_backstory=accepted,
                      opening=3, conflict=4, ending=5, comment="")
        stages[key] = dict(state="ready", events=events, data=review, **edit, attempts=2,
                           usage=dict(requests=2, metered_requests=2, prompt_tokens=20, total_tokens=20))
        if accepted:
            decision["highlights"].append(dict(**edit, review=review, first_episode=1, last_episode=1,
                                               labels=[], quality_score=74))
    outputs = []
    if selected:
        path.write_bytes(b"mp4")
        stages["export/1/highlight"] = dict(state="ready", source=str(source), path=str(path))
        outputs.append(dict(rank=1, variant="highlight", path=str(path), start_ms=100, end_ms=500,
                            warnings=[], expected_ms=400, decoded=True, passed=True, decoded_frames=7,
                            source_samples=[dict(frame=n, luma_mae=0.1) for n in (0, 3, 6)]))
    qa = dict(batch=label, outputs=outputs, summary=dict(requested=target, selected=selected, planned_exports=selected,
              decoded=selected, passed=selected, warnings=0, failed=0))
    state = "failed" if selected == 0 else "completed" if selected == target else "partial"
    phases = {k: dict(requests=n, total_tokens=n*10) for k, n in (("analysis", 1), ("ranking", 1), ("review", 6))}
    costs = dict(estimated_cny=0.00008, cny_per_million=dict(input=1, cached=1, output=2))
    run = dict(batch=label, names=[f"{show} - E001.mp4"], count=target, variants=["highlight"], stages=stages,
               run_id=label, wall_seconds=14.5, resumed=False, reused=[],
               sha256=[hashlib.sha256(source.read_bytes()).hexdigest()],
               snapshot=dict(state=state, ready_count=selected, timings=dict(model_usage=phases, model_cost=costs)))
    return folder, run, qa


def save(data):
    path, run, qa = data
    (path / "after.json").write_text(json.dumps(run), encoding="utf8")
    (path / "qa.json").write_text(json.dumps(qa), encoding="utf8")
    return path


def test_window_reserves_retain_origin_and_cost_accounting(tmp_path):
    from clipper.usage import BatchUsage
    _, run, _ = sample(tmp_path, "windows")
    stages = run["stages"]
    stages["window_reserves"] = stages.pop("candidates")
    assert [r["origin"] for r in reviews("run", stages, {})] == ["window_reserves"] * 3
    usage = BatchUsage()
    usage.record("window_reserves", {"requests": 1, "total_tokens": 37})
    assert usage.snapshot()["ranking"]["total_tokens"] == 37


def test_zero_delivery_and_partial_remain_in_denominator(tmp_path):
    old = sample(tmp_path, "old", selected=0, target=2)
    new = sample(tmp_path, "new", target=2)
    result = compare([("a", save(old), save(new))])
    pair = result["pairs"][0]
    assert pair["before"]["state"] == "failed"
    assert pair["before"]["shortage_reason"] == "no accepted clips"
    assert not pair["before"]["qa"]["verified"]
    assert pair["before"]["usage"]["per_selected_cny"] is None
    assert pair["before"]["quality"]["score_mean"] is None
    assert pair["after"]["state"] == "partial"
    assert pair["after"]["quality"]["backstory_rate"] == 1
    assert pair["after"]["quality"]["score_mean"] == 74
    assert pair["after"]["qa"]["verified"]
    assert pair["delta"]["quality"]["score_mean"] is None
    assert pair["delta"]["fill_rate"] == .5
    assert result["totals"]["after"]["files"] == 1
    assert result["totals"]["delta"]["usage"]["estimated_cny"] == 0


def test_actual_anchor_and_cut_define_attempt_not_retries(tmp_path):
    _, run, _ = sample(tmp_path, "source")
    timings = run["snapshot"]["timings"]
    stats = screening(reviews("episode", run["stages"], timings))
    assert stats["first"]["reviewed"] == 2
    assert stats["repeat"]["reviewed"] == stats["repeat"]["passed"] == 1
    assert stats["repeat"]["estimated_cny"] == 0.00002
    assert stats["all"]["requests"] == 6
    assert stats["candidate_pass_rate"] == .5
    assert stats["first"]["reasons"] == dict(missing_payoff=2, abrupt_audio=2)
    timings["screenings"] = {"accepted": 0, "rejected": 3, "reasons": {}}
    with pytest.raises(ValueError, match="counts differ"):
        reviews("episode", run["stages"], timings)
    del run["stages"]["candidates"]
    with pytest.raises(ValueError, match="cannot identify candidate"):
        reviews("episode", run["stages"], timings)


@pytest.mark.parametrize("fault", ["same_size", "size_field", "digest", "empty_digest"])
def test_summary_checks_published_bytes_and_preserves_legacy_shape(tmp_path, fault):
    old = save(sample(tmp_path, "old"))
    new = sample(tmp_path, "new")
    path = new[0] / "clip.mp4"
    stage = new[1]["stages"]["export/1/highlight"]
    stage.update(published_file(path))
    stage["file_fingerprint"] = [0, 0, stage["size_bytes"], stage["mtime_ns"], 0]
    pair = compare([("episode", old, save(new))])["pairs"][0]
    assert "sha256" not in pair["before"]["quality"]["items"][0]["files"]["highlight"]
    assert pair["after"]["quality"]["items"][0]["files"]["highlight"]["sha256"] == stage["sha256"]
    if fault == "same_size":
        path.write_bytes(b"bad")
        os.utime(path, ns=(path.stat().st_atime_ns, stage["mtime_ns"]))
    elif fault == "size_field":
        stage["size_bytes"] += 1
    else:
        stage["sha256"] = None if fault == "empty_digest" else "0" * 64
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        compare([("episode", old, save(new))])


@pytest.mark.parametrize("change", ["names", "sha256", "variants", "count", "timeline", "source", "audit",
                                    "sample", "decoded", "empty", "snapshot", "batch", "incomplete"])
def test_reject_mismatched_or_unverified_pair(tmp_path, change):
    old = sample(tmp_path, "old")
    new = sample(tmp_path, "new", selected=int(change != "empty"))
    folder, run, qa = new
    if change in ("names", "sha256", "variants", "count"):
        run[change] = 2 if change == "count" else ["unexpected"]
    elif change == "timeline":
        run["stages"]["merge"]["data"]["ends"] = [1100]
    elif change == "source":
        (folder / "source.mp4").write_bytes(b"changed")
    elif change == "audit":
        qa["batch"] = "other"
    elif change == "sample":
        qa["outputs"][0]["source_samples"].pop()
    elif change == "decoded":
        qa["outputs"][0]["decoded"] = False
    elif change == "empty":
        run["snapshot"]["state"] = "completed"
    elif change == "snapshot":
        run["snapshot"]["ready_count"] = 0
    elif change == "batch":
        run["batch"] = qa["batch"] = "old"
    elif change == "incomplete":
        qa["summary"]["passed"] = 0
    with pytest.raises(ValueError):
        compare([("a", save(old), save(new))])


@pytest.mark.parametrize("mode,kind", [({"reused": ["narrative/0"]}, "reused_windows"),
                                       ({"resumed": True}, "resumed"), ({"cloud_calls": 0}, "offline"),
                                       ({"mode": "supplement"}, "supplement")])
def test_no_cold_start_delta_for_reuse_replay_or_supplement(tmp_path, mode, kind):
    old = sample(tmp_path, "old")
    new = sample(tmp_path, "new")
    new[1].update(mode)
    pair = compare([("series", save(old), save(new))])["pairs"][0]
    assert pair["after"]["kind"] == kind
    assert pair["delta"]["delivery"]["wall_seconds"] is None
    assert pair["delta"]["usage"]["estimated_cny"] is None
    assert pair["delta"]["live_comparable"] == (kind == "reused_windows")
    if kind != "reused_windows":
        assert pair["after"]["screening"]["all"]["reviewed"] == 0
    if kind == "offline":
        assert pair["after"]["usage"]["requests"] == 0


def test_parallel_intervals_count_idle_and_triple_overlap_once():
    pairs = [(1, 10), (4, 10), (5, 9), (11, 12)]
    intervals = [(a + 1_700_000_000, b + 1_700_000_000) for a, b in pairs]
    runs = [dict(delivery=dict(wall_seconds=b-a, highlight_seconds=1, exports={},
                                analysis_wall_seconds=1, selection_wall_seconds=2, publish_wall_seconds=3))
            for a, b in intervals]
    stats = combined_delivery(intervals, runs)
    assert stats["wall_seconds"] == 11
    assert stats["sum_wall_seconds"] == 20
    assert stats["active_seconds"] == 10
    assert stats["idle_seconds"] == 1
    assert stats["overlap_seconds"] == 6
    assert stats["peak_concurrent"] == 3
    assert combined_delivery([None] * 4, runs)["wall_seconds"] is None


def test_zero_delivery_without_decision_requires_failed_state_and_error(tmp_path):
    old = save(sample(tmp_path, "old"))
    new = sample(tmp_path, "new", selected=0)
    del new[1]["stages"]["decision"]
    with pytest.raises(ValueError, match="Missing decision"):
        compare([("episode", old, save(new))])
    new[1]["snapshot"]["error"] = "Ranking interrupted"
    pair = compare([("episode", old, save(new))])["pairs"][0]
    assert pair["after"]["error"] == "Ranking interrupted"
    assert pair["after"]["selected"] == 0


def test_log_must_belong_to_audited_batch(tmp_path):
    old = save(sample(tmp_path, "old"))
    new = save(sample(tmp_path, "new"))
    path = new / "events.jsonl"
    path.write_text(json.dumps(dict(run_id="other", seconds=1, state="completed", stage="result")), encoding="utf8")
    with pytest.raises(ValueError, match="mixed or incomplete event"):
        compare([("episode", old, new)])


def test_totals_do_not_mix_fresh_jobs_and_cached_windows(tmp_path):
    a = [save(sample(tmp_path, t)) for t in ("a1", "a2")]
    b1, b2 = (sample(tmp_path, t, show="Other") for t in ("b1", "b2"))
    b2[1]["snapshot"]["timings"]["cached_windows"] = 1
    stats = compare([("A", *a), ("B", save(b1), save(b2))])["totals"]
    assert stats["delta"] is None
    fresh, cached = stats["cohorts"]
    assert fresh["series"] == ["A"]
    assert fresh["after"]["delivery"]["wall_seconds"] == 14.5
    assert cached["series"] == ["B"]
    assert not cached["delta"]["fresh_comparable"]


def test_cli_multi_show_avoids_double_count_and_refuses_overwrite(tmp_path, monkeypatch):
    result = tmp_path / "comparison.json"
    a = [str(save(sample(tmp_path, t))) for t in ("a1", "a2")]
    b = [str(save(sample(tmp_path, t, show="Other"))) for t in ("b1", "b2")]
    monkeypatch.setattr(sys, "argv", ["compare", "--pair", "A", *a, "--pair", "B", *b, "--out", str(result)])
    main()
    report = json.loads(result.read_text(encoding="utf8"))
    assert report["totals"]["before"]["screening"]["first"]["reviewed"] == 4
    assert report["totals"]["before"]["delivery"]["sum_wall_seconds"] == 29
    assert report["totals"]["after"]["delivery"]["wall_seconds"] is None
    assert report["totals"]["after"]["usage"]["estimated_cny"] == .00016
    with pytest.raises(SystemExit):
        main()
    with pytest.raises(ValueError, match="source repeated"):
        compare([("A", *a), ("B", *a)])
