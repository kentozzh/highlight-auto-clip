"""Audio flags and recut outcomes must refer to the same screening and anchor."""
import json
import sys

import pytest

from clipper.batch import _digest
from scripts.audit_audio import audit, compare, main


def sample(name="run", source="a"):
    usage = {key: {"requests": 1} for key in ("analysis", "ranking", "review")}
    stages = {"merge": dict(data=dict(ends=[100000])),
              "candidates": dict(data=dict(highlights=[dict(anchor_id="D1"), dict(anchor_id="D2")]))}
    return dict(batch=name, run_id=name, names=["episode"], sha256=[source*64], count=1,
                variants=["highlight"], stages=stages, snapshot=dict(timings=dict(model_usage=usage)))


def add(run, *, anchor="D1", event="S1", audio=False, mismatch=False, fade=0, issue=None, comment=""):
    stages = run["stages"]
    end = 20000 + len(stages) * 100
    edit = dict(start_ms=0, end_ms=end, duration_ms=end, tail_fade_ms=fade)
    data = dict(title="Offer", opening=3, conflict=4, ending=4, comment=comment, broken_speech=False,
                misleading=False, missing_referent=False, abrupt_audio=audio, requires_backstory=False,
                matches_event=not mismatch, missing_payoff=False)
    if issue is not None:
        data["audio_issue"] = issue
    key = "review/" + _digest([[event], anchor, edit])
    stages[key] = dict(data=data, state="ready", events=[event], usage={"requests": 2}, elapsed_seconds=3, **edit)
    return stages[key]


def save(tmp_path, run):
    folder = tmp_path / run["batch"]
    folder.mkdir()
    (folder / "after.json").write_text(json.dumps(run), encoding="utf8")
    return folder


def test_recovery_tracks_event_anchor_not_network_retries_or_unrelated_rejections():
    run = sample()
    add(run, audio=True, fade=130, comment="结尾配乐突然切断。")
    add(run, anchor="D2", mismatch=True, fade=120, comment="片尾音频被切断。")
    add(run, anchor="D2", audio=True, mismatch=True)
    add(run, event="S2", audio=True, mismatch=True)
    add(run, event="S3", audio=True)
    add(run, event="S3", mismatch=True)
    add(run, fade=100)
    add(run, event="S4", audio=True)
    add(run, event="S4", audio=True, fade=90)
    add(run, event="S5", audio=True)["state"] = "failed"
    stats = audit(run, "show")
    assert stats["all"]["reviewed"] == 9
    assert stats["all"]["abrupt_audio"] == 6
    assert stats["all"]["audio_only"] == 4
    assert stats["all"]["co_rejected"] == 2
    assert stats["all"]["co_reasons"] == {"event_mismatch": 2}
    assert stats["first"]["abrupt_audio"] == 4
    assert stats["repeat"]["abrupt_audio"] == 2
    assert stats["all"]["faded"] == stats["all"]["audio_only_faded"] == 2
    diag = stats["all"]["diagnosis"]
    assert diag["positions"] == diag["sources"] == {"unknown": 6}
    assert diag["comment_tail_hints"] == 1
    recovery = stats["recovery"]
    assert recovery["first_audio"] == 4 and recovery["not_recut"] == 1
    assert recovery["recut"] == 3 and recovery["passed"] == 1 and recovery["pass_rate"] == 0.333333
    assert recovery["other_rejection"] == recovery["still_abrupt"] == 1
    assert recovery["sum_stage_seconds"] == 9 and recovery["requests"] == 6
    assert stats["audio_only_recovery"]["first_audio"] == 3


def test_evidence_required_for_classification_and_no_inference_from_text_or_fade():
    run = sample()
    add(run, audio=True, issue=dict(position="start", source="speech", evidence="起点切掉半句"))
    add(run, audio=True, event="S2", issue=dict(position="join", source="unknown", evidence="回接突断"))
    add(run, audio=True, event="S3", issue=dict(position="end", source="music", evidence="  "))
    add(run, audio=True, event="S4", mismatch=True, issue=dict(position="unknown", source="effect", evidence="爆破声"))
    add(run, event="S5", fade=120, issue=dict(position="end", source="music", evidence="音乐自然结束"))
    stats = audit(run, "show")["all"]
    assert stats["diagnosis"]["positions"] == {"start": 1, "join": 1, "unknown": 2}
    assert stats["diagnosis"]["sources"] == {"speech": 1, "effect": 1, "unknown": 2}
    assert stats["diagnosis"]["with_evidence"] == 3
    assert stats["diagnosis"]["classified"] == 1
    assert stats["diagnosis"]["located"] == stats["diagnosis"]["identified"] == 2
    assert stats["audio_only_diagnosis"]["sources"] == {"speech": 1, "unknown": 2}
    assert stats["faded"] == 0


def test_invalid_optional_diagnosis_keeps_audio_flag_and_checks_logged_counts():
    run = sample()
    add(run, audio=True, issue=dict(position="start", source="wrong", evidence="start"))
    counts = dict(positions={"unknown": 1}, sources={"unknown": 1})
    run["snapshot"]["timings"]["audio_faults"] = counts
    stats = audit(run, "show")["all"]
    assert stats["audio_only"] == 1 and stats["diagnosis"]["with_evidence"] == 0
    counts["positions"] = {"start": 1}
    with pytest.raises(ValueError, match="audio fault counts"):
        audit(run, "show")


def test_several_recuts_count_once_per_candidate():
    run = sample()
    add(run, audio=True)
    add(run, audio=True)
    add(run)
    summary = audit(run, "show")
    assert summary["repeat"]["reviewed"] == 2
    assert summary["recovery"]["passed"] == summary["recovery"]["recut"] == 1
    assert summary["recovery"]["requests"] == 4


def test_run_cli_preserves_show_boundaries_and_refuses_overwrite(tmp_path, monkeypatch):
    a, b = sample("one"), sample("two", "b")
    add(a, audio=True)
    add(b, mismatch=True)
    add(b)
    left, right = save(tmp_path, a), save(tmp_path, b)
    out = tmp_path / "audit.json"
    monkeypatch.setattr(sys, "argv", ["audit", "--run", "A", str(left), "--run", "B", str(right), "--out", str(out)])
    main()
    result = json.loads(out.read_text(encoding="utf8"))["totals"]
    assert result["before"] is result["delta"] is None
    assert result["after"]["recovery"]["recut"] == 0
    assert result["after"]["recovery"]["pass_rate"] is None
    assert result["after"]["first"]["audio_rate"] == 0.5
    with pytest.raises(SystemExit):
        main()
    with pytest.raises(ValueError):
        compare([("A", None, left), ("B", None, left)])


def test_pair_requires_matching_source_and_independent_batches(tmp_path, monkeypatch):
    a, b, c = sample("old"), sample("new"), sample("different", "z")
    add(a, audio=True)
    add(a, audio=True)
    add(b)
    add(c)
    old, new, other = map(lambda r: save(tmp_path, r), (a, b, c))
    out = tmp_path / "pair.json"
    monkeypatch.setattr(sys, "argv", ["audit", "--pair", "A", str(old), str(new / "after.json"), "--out", str(out)])
    main()
    result = json.loads(out.read_text(encoding="utf8"))["totals"]
    assert result["delta"]["first"]["abrupt_audio"] == -1
    assert result["delta"]["all"]["abrupt_audio"] == -2
    assert result["delta"]["repeat"]["audio_rate"] is None
    assert result["delta"]["recovery"]["pass_rate"] is None
    for path in (old, other):
        with pytest.raises(ValueError):
            compare([("A", old, path)])


@pytest.mark.parametrize("change", ["synthetic", "resumed", "unknown_anchor", "screenings"])
def test_invalid_or_unaccounted_screenings_are_rejected(change):
    run = sample()
    add(run, audio=True)
    if change == "unknown_anchor":
        del run["stages"]["candidates"]
    elif change == "screenings":
        run["snapshot"]["timings"]["screenings"] = {"accepted": 1}
    else:
        run[change] = True
    with pytest.raises(ValueError):
        audit(run, "test")
