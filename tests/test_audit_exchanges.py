import json
import sys

import pytest

from clipper.batch import _digest
from scripts.audit_exchanges import audit, main


def span(a, b):
    return dict(start_ms=a, end_ms=b)


def sample(key="show"):
    scenes = [dict(event="conflict", evidence="reply", span=span(a, b))
              for a, b in [(0, 90_000), (90_000, 145_000)]]
    lines = [dict(speaker=str(i % 2), text=f"line {i}", span=span(a, b))
             for i, (a, b) in enumerate([(10000, 13000), (26000, 30000), (42000, 45000),
                                         (94000, 96000), (102000, 104000), (118000, 121000)])]
    track = dict(number=1, start=0, end=145000, origin=0, audio=True, width=64, height=64)
    timeline = dict(tracks=[track], ends=[track["end"]], subtitles=[], issues=[])
    choices = [dict(event_id="W0-S1", setup_id="W0-D1", anchor_id="W0-D2", response_id="W0-D3",
                    start_ms=9200, end_ms=46400),
               dict(event_id="W0-S2", setup_id="W0-D4", anchor_id="W0-D5", response_id="W0-D6",
                    start_ms=90000, end_ms=145000)]
    stages = {"merge": dict(data=timeline),
              "narrative/0": dict(state="ready", data=dict(scenes=scenes, dialogue=lines, shots=[], duration_ms=145000)),
              "candidates": dict(data=dict(highlights=choices))}
    events = ["W0-S1"]
    for start, ok in [(10351, False), (10350, True)]:
        edit = dict(**span(start, 44650), spans=[span(start, 44650)], duration_ms=44650-start)
        decision = dict(title="Answer", comment="replied", opening=3, conflict=5, ending=5, matches_event=ok,
                        broken_speech=False, misleading=False, missing_referent=False, abrupt_audio=False,
                        requires_backstory=False, missing_payoff=not ok)
        stages["review/" + _digest([events, "W0-D2", edit])] = dict(
            state="ready", events=events, data=decision, attempts=2, **edit)
    winner = dict(**edit, event_ids=events, anchor_id="W0-D2", review=decision)
    stages["decision"] = dict(data=dict(highlights=[winner]))
    usage = {k: dict(requests=1) for k in ("analysis", "ranking", "review")}
    return dict(batch=key, run_id=key, names=[key], sha256=[key], stages=stages,
                snapshot=dict(timings=dict(model_usage=usage)))


def test_distinct_attempts_use_production_tolerance_and_do_not_impute_unseen_verdicts():
    result = audit(sample(), "A")
    assert result["all"]["bound"] == 2
    assert result["short"]["unreviewed"] == 1
    assert result["short"]["pass_rate"] is None and not result["items"][1]["attempts"]
    row = result["long"]
    assert row["reviewed"] == row["passed"] == row["selected"] == row["selected_covered"] == 1
    assert row["first"]["reviewed"] == row["repeat"]["reviewed"] == 1
    assert row["first"]["passed"] == row["first"]["covered"] == 0
    assert row["repeat"]["passed"] == row["repeat"]["covered"] == 1
    first, repeat = result["items"][0]["attempts"]
    assert not first["covered"] and repeat["covered"]
    assert first["selected_rank"] is None and repeat["selected_rank"] == 1


def test_jump_cut_removing_anchor_does_not_get_credit_for_outer_span():
    run = sample()
    first = next(s for k, s in run["stages"].items() if k.startswith("review/"))
    first.update(anchor_id="W0-D2", start_ms=10000, spans=[span(10000, 25000), span(31000, 44650)],
                 duration_ms=28650)
    row = audit(run, "A")["long"]
    assert row["first"]["covered"] == 0
    assert row["repeat"]["covered"] == 1


def test_duplicate_candidate_or_unresolvable_anchor_is_unknown():
    run = sample()
    picks = run["stages"]["candidates"]["data"]["highlights"]
    picks.append(dict(picks[0], setup_id="W0-D2"))
    result = audit(run, "A")
    assert result["unknown_reviews"] == 2 and result["unknown_selected"] == 1
    assert result["long"]["unknown"] == 2 and result["long"]["reviewed"] == 0
    assert result["long"]["unreviewed"] == 0 and result["long"]["pass_rate"] is None
    picks.pop()
    picks[0]["anchor_id"] = "W0-D5"
    result = audit(run, "A")
    assert result["long"]["unknown"] == 1 and not result["long"]["selected"]


def test_selection_must_be_same_accepted_clip_and_does_not_erase_real_review():
    run = sample()
    run["stages"]["decision"]["data"]["highlights"][0]["tail_fade_ms"] = 120
    result = audit(run, "A")
    assert result["long"]["passed"] == 1 and not result["long"]["selected"]
    assert result["unknown_selected"] == result["long"]["selection_unknown"] == 1


def test_old_nominations_are_not_retroactively_bound():
    run = sample()
    for pick in run["stages"]["candidates"]["data"]["highlights"]:
        del pick["setup_id"], pick["response_id"]
    result = audit(run, "A")
    assert result["all"]["nominated"] == 2 and result["all"]["bound"] == 0
    assert result["all"]["first"]["coverage_rate"] is None
    assert result["unknown_reviews"] == 0


def test_cli_aggregates_only_distinct_sources_and_never_overwrites(tmp_path, monkeypatch):
    args = ["audit"]
    for label in ("A", "B"):
        folder = tmp_path / label
        folder.mkdir()
        (folder / "after.json").write_text(json.dumps(sample(label)), encoding="utf8")
        args.extend(["--run", label, str(folder)])
    out = tmp_path / "result.json"
    monkeypatch.setattr(sys, "argv", [*args, "--out", str(out)])
    main()
    total = json.loads(out.read_text(encoding="utf8"))["totals"]
    assert total["long"]["selected"] == 2 and total["short"]["unreviewed"] == 2
    with pytest.raises(SystemExit):
        main()
    invalid = tmp_path / "invalid.json"
    monkeypatch.setattr(sys, "argv", [*args, "--run", "C", str(tmp_path / "A"), "--out", str(invalid)])
    with pytest.raises(SystemExit):
        main()
    assert not invalid.exists()
