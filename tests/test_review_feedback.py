import json

import pytest

from scripts.review_feedback import report


def manifest():
    return dict(count=2, files=[
        dict(index=i, id="new", rank=i, files={"highlight": {"sha256": str(i)*64}})
        for i in [1, 2]
    ])


def answer(i=1, choice="clear", session="a"):
    return dict(session=session, id="new", rank=i, sha256=str(i)*64, choice=choice,
                saw_context=False, watched=True)


def test_separate_playback_hint_and_nonresponse_by_question():
    row = answer()
    row["opening"] = dict(value="unsure", saw_context=False, watched=True)
    row["ending"] = dict(value="complete", saw_context=True, watched=True)
    row["audio"] = dict(value="abrupt", saw_context=False, watched=False)
    again = answer(1, "context", "b")
    again["audio"] = dict(value="abrupt", saw_context=False, watched=True)
    partial = dict(answer(2, None, "b"), saw_context=None, watched=None,
                   audio=dict(value="smooth", saw_context=False, watched=True))
    result = report(manifest(), [[row], [again, partial]])
    assert result["exports"] == 2 and result["complete_first_clips"] == 0
    fields = result["questions"]
    assert fields["choice"]["first"] == {"clear": 1, "context": 1, "unsure": 0}
    assert fields["choice"]["clear_rate"] == .5
    assert fields["choice"]["unanswered"] == 2
    assert fields["opening"]["first"]["unsure"] == 1
    assert fields["opening"]["hooked_rate"] == 0
    assert fields["ending"]["after_context"] == 1
    assert fields["ending"]["complete_rate"] is None
    assert fields["audio"]["abrupt_rate"] == .5
    assert fields["audio"]["incomplete_playback"] == 1
    assert result["clips"][0]["first"]["audio"] == {"abrupt": 1}


def test_zero_exports_and_old_rows_do_not_supply_verified_first_views():
    result = report(manifest(), [])
    assert result["exports"] == 0 and result["complete_first_clips"] == 0
    assert result["questions"]["audio"]["abrupt_rate"] is None
    old = answer()
    del old["session"], old["watched"]
    result = report(manifest(), [[old]])
    assert result["questions"]["choice"]["unknown_playback"] == 1
    assert result["questions"]["choice"]["clear_rate"] is None
    with pytest.raises(ValueError):
        report(manifest(), [[old], [old]])


def test_full_submission_counts_each_clip_once():
    record = answer()
    for name, value in [("opening", "hooked"), ("ending", "complete"), ("audio", "smooth")]:
        record[name] = dict(value=value, saw_context=False, watched=True)
    result = report(manifest(), [[record], [dict(record, session="b")]])
    assert result["complete_first_clips"] == 1
    assert result["questions"]["audio"]["first_count"] == 2
    assert result["questions"]["audio"]["abrupt_rate"] == 0


@pytest.mark.parametrize("change", [
    dict(rank=True), dict(id="other"), dict(sha256="0"*64), dict(choice="guess"),
    dict(saw_context=0), dict(watched="false"), dict(session=""), dict(audio={}),
    dict(ending=dict(value="hooked", saw_context=False, watched=True)), dict(session=None),
    dict(ending=dict(value="complete", watched=True)), dict(choice=None),
])
def test_reject_unmatched_or_malformed_answers(change):
    with pytest.raises(ValueError):
        report(manifest(), [[dict(answer(), **change)]])


def test_reject_duplicate_session_clip_or_mixed_session():
    for submissions in [[[]], [[answer(), answer()]], [[answer()], [answer(2)]],
                        [[answer(), answer(2, session="b")]]]:
        with pytest.raises(ValueError):
            report(manifest(), submissions)


def test_review_cli_reads_json_and_preserves_an_existing_output(tmp_path, monkeypatch):
    from scripts.review_feedback import main

    (tmp_path / "manifest.json").write_text(json.dumps(manifest()), encoding="utf8")
    data = tmp_path / "审片.json"
    data.write_text(json.dumps([answer()]), encoding="utf-8-sig")
    out = tmp_path / "report.json"
    monkeypatch.setattr("sys.argv", ["review_feedback", str(tmp_path), str(data), "--out", str(out)])
    main()
    assert json.loads(out.read_text(encoding="utf8"))["questions"]["choice"]["first_count"] == 1
    with pytest.raises(SystemExit):
        main()
