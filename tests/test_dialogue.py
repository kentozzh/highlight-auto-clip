from copy import deepcopy

import pytest

from clipper.dialogue import calibrate_dialogue
from clipper.media import Span
from clipper.selection import Evidence


def compressed():
    starts = [1500, 2200, 2900, 3750, 4350, 5300, 6100, 7350, 8500]
    lines = [dict(text=f"A distinctive phrase number {i}.", speaker="A",
                  span={"start_ms": t, "end_ms": t+300}) for i, t in enumerate(starts)]
    scenes = [dict(span={"start_ms": a, "end_ms": b}, event="The action",
                   evidence=" ".join(l["text"].upper() for l in lines if a <= l["span"]["start_ms"]*10 < b))
              for a, b in [(0, 12000), (12000, 36000), (36000, 59000), (59000, 90000)]]
    return dict(offset_ms=90000, duration_ms=90000, shots=[], scenes=scenes, dialogue=lines)


def test_seconds_past_window_end_recover_with_independent_scene_quotes():
    record = compressed()
    for line, start in zip(record["dialogue"], [16, 23, 30, 40, 46, 55, 64, 78, 91], strict=True):
        line["span"] = dict(start_ms=start, end_ms=start+4)
    original = deepcopy(record)
    windows, stats = calibrate_dialogue([record])
    last = windows[0]["dialogue"][-1]["span"]
    assert 85000 < last["start_ms"] < last["end_ms"] == 90000
    assert stats[0]["matches_after"] == 9
    assert record == original
    assert calibrate_dialogue(windows) == (windows, [])
    # A slight boundary discrepancy is tolerable. A contradictory late quote is not.
    record["dialogue"][2]["span"] = dict(start_ms=37, end_ms=40)
    _, repairs = calibrate_dialogue([record])
    assert repairs[0]["unmatched_quotes"] == 1
    record["dialogue"][0]["span"] = dict(start_ms=0, end_ms=2)
    assert calibrate_dialogue([record]) == ([record], [])
    record = original
    record["scenes"][1]["evidence"] = "Unknown"
    record["scenes"][2]["evidence"] = "Unknown"
    assert calibrate_dialogue([record]) == ([record], [])


def test_runaway_scene_quotes_cannot_rescale_dialogue_or_hide_ambiguity():
    normal = compressed()
    runaway = compressed()
    runaway["offset_ms"] = 0
    for scene in runaway["scenes"][1:]:
        scene["evidence"] = "unrelated " * 2000 + scene["evidence"]
    windows, stats = calibrate_dialogue([runaway, normal])
    assert windows[0] == runaway
    assert windows[1]["dialogue"][0]["span"]["start_ms"] == 15000
    assert len(stats) == 1


def test_dialogue_clock_uses_scene_quotes_preserves_source_and_ids():
    original = compressed()
    copy = deepcopy(original)
    windows, stats = calibrate_dialogue([original])
    assert original == copy
    assert stats[0]["lines"] == stats[0]["matches_after"] == 9
    assert stats[0]["matches_before"] == 0 and stats[0]["quoted_scenes"] == 3
    assert windows[0]["scenes"] == original["scenes"]
    evidence = Evidence(windows, [Span(90000, 180000)])
    assert evidence.lines["W90000-D9"] == Span(175000, 178000)
    assert calibrate_dialogue(windows) == (windows, [])


@pytest.mark.parametrize("fault", ["silence", "ambiguous", "mixed", "invalid", "overrun",
                                   "few", "unordered", "late", "natural", "unrelated"])
def test_insufficient_or_contradictory_evidence_is_not_rescaled(fault):
    record = compressed()
    lines = record["dialogue"]
    scenes = record["scenes"]
    if fault == "silence":
        scenes[0]["evidence"] = " ".join(l["text"] for l in lines)
        for s in scenes[1:]:
            s["evidence"] = "silent"
    elif fault == "ambiguous":
        scenes[0]["evidence"] = " ".join(l["text"] for l in lines)
    elif fault == "mixed":
        lines[0]["span"] = {"start_ms": 300, "end_ms": 600}
    elif fault == "invalid":
        lines[0]["span"]["start_ms"] = -1
    elif fault == "overrun":
        lines[-1]["span"]["end_ms"] = 9001
    elif fault == "few":
        del lines[1:5]
    elif fault == "unordered":
        lines.reverse()
    elif fault == "late":
        record["duration_ms"] = 130000
    elif fault == "natural":
        for line in lines:
            line["span"]["end_ms"] = min(9000, line["span"]["start_ms"] + 600)
    elif fault == "unrelated":
        for s in scenes:
            s["evidence"] = "Unrelated action"
    assert calibrate_dialogue([record]) == ([record], [])
