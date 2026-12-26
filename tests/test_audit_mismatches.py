import json
import sys

import pytest

from clipper.batch import _digest
from scripts.audit_mismatches import audit, compare, main


def sample(batch="run", *, start=30_000, through=False, visual=False):
    def span(a, b):
        return dict(start_ms=a, end_ms=b)

    event, line = "W0-S1", "W0-D2"
    anchor = event if visual else line
    events = [event, "W0-S2"] if through else [event]
    pick = dict(event_id=event, anchor_id=anchor, start_ms=start, end_ms=80_000 if through else 60_000,
                through_event_id=events[-1] if through else "")
    dialogue = [dict(text=text, span=span(a, b), speaker="A") for text, a, b in [
        ("Give me the suitcase!", 1_000, 3_000), ("Keep your hands off it!", 40_000, 43_000),
        ("It is mine.", 48_000, 51_000), ("Now go.", 67_000, 70_000)]]
    scenes = [dict(span=span(0, 70_000), event="Family argument", evidence="She says 'Give me the suitcase'."),
              dict(span=span(65_000, 80_000), event="Reply", evidence="He turns away.")]
    tracks = [dict(number=i, start=a, end=b, origin=0, audio=True, width=720, height=1280)
              for i, a, b in [(1, 0, 50_000), (2, 50_000, 90_000)]]
    stages = {"merge": dict(data=dict(tracks=tracks, ends=[50_000, 90_000], issues=[], subtitles=[])),
              "narrative/0": dict(state="ready", data=dict(duration_ms=90_000, scenes=scenes, shots=[],
                                                           dialogue=dialogue)),
              "candidates": dict(data=dict(highlights=[pick]))}
    for accepted, spans in [(False, [span(start, 49_000), span(52_000, pick["end_ms"])]),
                            (True, [span(0, 80_000)])]:
        edit = dict(start_ms=spans[0]["start_ms"], end_ms=spans[-1]["end_ms"], spans=spans,
                    duration_ms=sum(s["end_ms"] - s["start_ms"] for s in spans))
        key = "review/" + _digest([events, anchor, edit])
        data = dict(title="Argument", matches_event=accepted, missing_payoff=not accepted, misleading=False,
                    broken_speech=False, missing_referent=False, abrupt_audio=False, requires_backstory=False,
                    opening=3, conflict=4, ending=4, comment="test")
        stages[key] = dict(data=data, events=events, state="ready", attempts=2, **edit)
    usage = {k: dict(requests=1) for k in ("analysis", "ranking", "review")}
    return dict(names=["a", "b"], sha256=["a"*64, "b"*64], variants=["highlight"], batch=batch, run_id=batch,
                count=1, stages=stages, snapshot=dict(timings=dict(model_usage=usage)))


def save(tmp_path, run):
    folder = tmp_path / run["batch"]
    folder.mkdir()
    (folder / "after.json").write_text(json.dumps(run), encoding="utf8")
    return folder


def test_first_verdict_only_and_anchor_retention_distinct_from_context():
    run = sample()
    data = audit(run, "show")
    assert data["first"] == data["mismatches"] == data["excluded_repeats"] == 1
    assert data["co_reasons"] == {"missing_payoff": 1}
    assert data["patterns"]["long_scene_excerpt"]["mismatches"] == 1
    row = data["items"][0]
    assert row["anchor_kind"] == "dialogue"
    assert row["anchor"]["status"] == "full"
    assert row["flags"]["quote_not_fully_kept"]
    assert row["flags"]["cross_episode"] and row["episodes"] == [1, 2]
    assert row["uncovered_ms"] == 43_000
    assert row["uncovered_head_ms"] == 30_000 and row["uncovered_tail_ms"] == 10_000
    assert row["uncovered_inside_ms"] == 3_000
    assert row["proposed_uncovered_ms"] == 40_000
    assert [r["status"] for r in row["dialogue"]] == ["absent", "full", "partial", "absent"]
    assert row["dialogue"][2]["retained_ms"] == 1_000
    assert row["dialogue"][0]["quoted"] and not row["dialogue"][1]["quoted"]


def test_missing_anchor_and_partial_anchor_are_not_counted_as_intact():
    assert audit(sample(start=41_000), "show")["items"][0]["anchor"]["status"] == "partial"
    assert audit(sample(start=43_000), "show")["items"][0]["anchor"]["status"] == "absent"


def test_overlapping_scenes_union_and_visual_anchor():
    row = audit(sample(through=True, visual=True), "show")["items"][0]
    assert row["anchor_kind"] == "visual"
    assert row["flags"]["multi_scene"]
    assert row["scene_ms"] == 80_000 and row["uncovered_ms"] == 33_000
    assert row["pattern"] == "other_crop"
    assert len(row["dialogue"]) == 4


def test_duplicate_dialogue_does_not_prove_which_quote_was_dropped():
    run = sample()
    lines = run["stages"]["narrative/0"]["data"]["dialogue"]
    lines[2]["text"] = lines[0]["text"].upper()
    assert not audit(run, "show")["items"][0]["flags"]["quote_not_fully_kept"]


def test_shortened_catalog_line_does_not_count_as_whole_quote():
    run = sample()
    narrative = run["stages"]["narrative/0"]["data"]
    line = "A" * 550
    narrative["dialogue"][0]["text"] = line + "B" * 800
    narrative["scenes"][0]["evidence"] = line
    assert not audit(run, "show")["items"][0]["flags"]["quoted_dialogue"]


@pytest.mark.parametrize("start,pattern", [(250, "near_full_scene"), (251, "long_scene_excerpt")])
def test_tolerance_does_not_hide_raw_durations(start, pattern):
    run = sample()
    check = next(v for k, v in run["stages"].items() if k.startswith("review/"))
    check.update(anchor_id="W0-D2", start_ms=start, end_ms=70_000, duration_ms=70_000-start,
                 spans=[dict(start_ms=start, end_ms=70_000)])
    row = audit(run, "show")["items"][0]
    assert row["pattern"] == pattern
    assert row["uncovered_ms"] == start


@pytest.mark.parametrize("key", ["resumed", "synthetic", "cloud_calls", "dialogue_repairs", "spans"])
def test_reject_unreliable_evidence(key):
    run = sample()
    if key == "dialogue_repairs":
        run["snapshot"]["timings"][key] = [{"factor": 10}]
    elif key == "spans":
        check = next(v for k, v in run["stages"].items() if k.startswith("review/"))
        check["anchor_id"] = "W0-D2"
        check["spans"][0]["end_ms"] = 53_000
    else:
        run[key] = 0 if key == "cloud_calls" else True
    with pytest.raises(ValueError):
        audit(run, "show")


def test_paired_report_shows_all_attempts_as_rate_denominator(tmp_path, monkeypatch):
    old = save(tmp_path, sample("before"))
    new = sample("after")
    check = next(v for k, v in new["stages"].items() if k.startswith("review/"))
    check["data"].update(matches_event=True, missing_payoff=False)
    folder = save(tmp_path, new)
    out = tmp_path / "summary.json"
    monkeypatch.setattr(sys, "argv", ["audit", "--pair", "v1", str(old), str(folder / "after.json"),
                                     "--out", str(out)])
    main()
    summary = json.loads(out.read_text(encoding="utf8"))["totals"]
    assert summary["delta"]["mismatches"] == -1
    assert summary["delta"]["mismatch_rate"] == -1
    assert summary["after"]["passed"] == 1 and summary["after"]["share_of_rejections"] is None
    with pytest.raises(SystemExit):
        main()


def test_single_round_does_not_fabricate_delta(tmp_path):
    only = save(tmp_path, sample("only"))
    stats = compare([("a", None, only)])["totals"]
    assert stats["before"] is stats["delta"] is None
    assert stats["after"]["first"] == 1
    with pytest.raises(ValueError, match="repeated media"):
        compare([("a", None, only), ("b", None, only)])


@pytest.mark.parametrize("key", ["sha256", "names", "count", "variants"])
def test_comparison_requires_same_media_order_and_task(tmp_path, key):
    old = save(tmp_path, sample("old"))
    new = sample("new")
    if key in {"names", "sha256"}:
        new[key].reverse()
    else:
        new[key] = 2 if key == "count" else ["prefixed"]
    with pytest.raises(ValueError, match="matching sources"):
        compare([("show", old, save(tmp_path, new))])
