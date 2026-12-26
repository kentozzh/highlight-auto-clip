from array import array
import json

import pytest

from scripts import compare_joins


def test_measured_db_difference_and_context_bounds():
    audio = array("f", [.2]) * 48000 + array("f", [.02]) * 48000
    levels = compare_joins._levels(audio, 1000)
    assert levels["gap_40ms_db"] == levels["gap_100ms_db"] == 20
    with pytest.raises(ValueError, match="500 ms"):
        compare_joins._levels(audio, 350)


def test_comparison_pairs_original_ranks_and_requires_same_source_intervals(tmp_path, monkeypatch):
    left, right = tmp_path/"before", tmp_path/"after"
    spans = [dict(start_ms=0, end_ms=1000), dict(start_ms=2300, end_ms=3300)]
    rows = [dict(original_rank=i, event_ids=[str(i)], anchor_id=str(i), spans=spans) for i in (6, 9)]

    def write(path, entries):
        report = dict(sha256=["original"], stages={"decision": {"data": {"highlights": entries}}})
        (path/"edits.json").write_text(json.dumps(report), encoding="utf8")

    for folder, clips in ((left, rows), (right, rows[::-1])):
        folder.mkdir()
        write(folder, clips)
        for i, clip in enumerate(clips, 1):
            (folder/f"{i:02}-highlight.mp4").write_text(clip["anchor_id"])
    monkeypatch.setattr(compare_joins, "_decode", lambda _: ("same", array("f", [.1])*96000))
    result = compare_joins.compare(left, right)
    assert [c["previous_rank"] for c in result["clips"]] == [2, 1]
    assert all(c["identical_file"] and c["joins"][0]["at_ms"] == 1000 for c in result["clips"])
    spans[0]["end_ms"] = 990
    write(right, rows)
    with pytest.raises(ValueError, match="Different cut"):
        compare_joins.compare(left, right)
