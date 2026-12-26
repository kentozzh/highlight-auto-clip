import json

import pytest

from scripts.audit_windows import audit, summarize, windows


def run():
    return dict(batch="new", resumed=False, reused=[], snapshot=dict(state="partial", timings={}), stages={
        "merge": dict(context=dict(window_ms=240000), data=dict(ends=[600000]), elapsed_seconds=12),
        "narrative/0": dict(state="ready", data=dict(duration_ms=240000), attempts=1, usage=dict(requests=1)),
        "narrative/240000": dict(state="ready", data=dict(duration_ms=240000), attempts=2,
                                usage=dict(requests=3, retries=2, invalid_schema=1, timeouts=1)),
        "narrative/480000": dict(state="failed", attempts=1, usage=dict(requests=3, retries=2, invalid_json=2)),
    })


def test_single_window_recovery_with_two_retries(tmp_path):
    (tmp_path / "after.json").write_text(json.dumps(run()), encoding="utf8")
    result = audit([("one", tmp_path)])
    assert result["totals"] == dict(windows=3, first=1, recovered=1, unresolved=1, gap=0, unknown=0,
                                    retried=2, gap_ms=120000, requests=7, retries=4, invalid_schema=1,
                                    invalid_json=2, timeouts=1)
    assert result["groups"][0]["merge_seconds"] == 12
    with pytest.raises(ValueError, match="distinct"):
        audit([("one", tmp_path), ("two", tmp_path)])


def test_short_ready_and_missing_are_gaps_and_uncounted_is_unknown():
    data = run()
    stage = data["stages"]
    stage["narrative/0"].pop("usage")
    stage["narrative/240000"]["data"]["duration_ms"] = 200000
    del stage["narrative/480000"]
    rows = windows("test", data)
    assert [x["outcome"] for x in rows] == ["unknown", "unresolved", "gap"]
    assert summarize(rows)["gap_ms"] == 160000


@pytest.mark.parametrize("update", [{"resumed": True}, {"reused": ["narrative/0"]}])
def test_exclude_cached_and_resumed_runs(update):
    with pytest.raises(ValueError, match="fresh"):
        windows("test", dict(run(), **update))


def test_stage_retry_and_internal_retry():
    data = run()
    for field in [dict(attempts=2, usage={}), dict(attempts=1, usage=dict(requests=2))]:
        data["stages"]["narrative/0"].update(field)
        assert windows("test", data)[0]["outcome"] == "recovered"
    data["stages"]["narrative/0"]["usage"] = dict(requests=True)
    with pytest.raises(ValueError, match="counter"):
        windows("test", data)
