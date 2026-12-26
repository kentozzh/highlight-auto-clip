import json

import pytest

from scripts.compare_reviews import compare


def _run(folder, prefetch, seconds):
    folder.mkdir()
    data = dict(prefetch=prefetch, count=1, cloud_calls=0, issues=[], wall_seconds=seconds,
                delay_ms=1000, sha256=["src"], calls=[dict(sha256=key, inline_chars=4, proxy_seconds=.3)
                                                      for key in ("candidate", "replacement")],
                stages=dict(decision=dict(data=dict(highlights=[dict(title="title")]))),
                timings={"prefetch": {"scheduled": 1, "used": 1}} if prefetch else {})
    (folder / "edits.json").write_text(json.dumps(data))
    (folder / "qa.json").write_text(json.dumps(dict(summary=dict(passed=1, failed=0))))
    (folder / "1-highlight.mp4").write_bytes(b"verified")
    return folder


def test_compare_uses_ratio_of_means_and_includes_all_previews(tmp_path):
    serial = [_run(tmp_path/"a", False, 20), _run(tmp_path/"d", False, 10)]
    pipeline = [_run(tmp_path/"b", True, 12), _run(tmp_path/"c", True, 12)]
    path = pipeline[1]/"edits.json"
    data = json.loads(path.read_text())
    data["calls"][1]["inline_chars"] = 5
    path.write_text(json.dumps(data))
    result = compare(serial, pipeline)
    assert result["preview_sha256"] == ["candidate", "replacement"]
    assert result["inline_size_ranges_pct"] == [0, 25]
    assert result["saved_seconds"] == 3
    assert result["reduction_pct"] == pytest.approx(20)
    assert result["pairs"][1]["saved_seconds"] == -2


@pytest.mark.parametrize("field", ["delay_ms", "previews", "exports", "decision"])
def test_compare_requires_identical_inputs_and_outputs(tmp_path, field):
    before = _run(tmp_path/"a", False, 20)
    after = _run(tmp_path/"b", True, 12)
    path = after/"edits.json"
    data = json.loads(path.read_text())
    if field == "previews":
        data["calls"].reverse()
    elif field == "delay_ms":
        data["delay_ms"] += 1
    elif field == "decision":
        data["stages"]["decision"]["data"]["highlights"][0]["title"] = "different"
    else:
        (after/"1-highlight.mp4").write_bytes(b"changed")
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="Mismatched " + field):
        compare([before], [after])
