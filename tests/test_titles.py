import json

import pytest

from clipper.titles import assess_title


def test_accusation_becomes_observable_actions_only_with_direct_evidence():
    original = "顾客故意假摔索赔"
    report = assess_title(original, "A customer falls and protests about the service.")
    assert report["original"] == original
    assert report["title"] == "顾客倒地后抗议"
    assert report["changed"] and not report["needs_review"]
    assert report["risk_codes"] == ["intent"] and report["reasons"]
    assert json.loads(json.dumps(report)) == report
    escort = assess_title("店里顾客碰瓷", "顾客倒地后抗议，随后三人被带离。")
    assert escort["title"] == "顾客倒地抗议，三人被带离"


@pytest.mark.parametrize("evidence", [
    "A customer falls, then another customer approaches.",
    "A customer protests while an employee falls.",
    "A customer protests but does not fall.",
    "有人声称顾客倒地抗议，但并未证实。",
    "A bystander claims a customer fell and protested.",
    "",
])
def test_uncertain_or_partial_evidence_never_authorizes_a_rewrite(evidence):
    report = assess_title("顾客碰瓷", evidence, dialogue=["顾客倒地后抗议"])
    assert report["title"] == report["original"] == "顾客碰瓷"
    assert report["needs_review"] and not report["changed"]


def test_multiple_risks_are_not_erased_by_one_safe_action():
    report = assess_title("顾客装病讹诈老板500美元", "A customer falls and protests about the service.")
    assert set(report["risk_codes"]) == {"intent", "role", "amount"}
    assert report["needs_review"] and not report["changed"]


def test_accusations_are_not_silently_promoted_to_facts():
    evidence = "店主指责顾客碰瓷，顾客当场否认。"
    assert assess_title("顾客碰瓷", evidence)["needs_review"]
    assert assess_title("顾客被指碰瓷", "顾客只是摔倒。")["needs_review"]
    assert not assess_title("顾客被指碰瓷", evidence)["needs_review"]


def test_disease_is_not_inferred_from_discomfort():
    report = assess_title("办公室争吵中突发心梗",
                          "During an argument in the office, a man clutches his chest.")
    assert report["changed"] and report["title"] == "办公室对峙中，有人捂住胸口"
    report = assess_title("突发心脏病", "A man clutches his chest.")
    assert not report["changed"] and report["needs_review"]
    assert "diagnosis" in report["risk_codes"]


@pytest.mark.parametrize(("title", "event", "code"), [
    ("职位变动的真相", "A promotion is announced.", "spoiler"),
    ("她竟是继承人", "The heir enters.", "spoiler"),
    ("高管被调离", "Two people talk inside the executive office.", "role"),
    ("丈夫当众道歉", "Her ex-husband apologizes.", "role"),
    ("老板收回汽车", "Someone takes back the car keys.", "role"),
    ("老板指责顾客", "He is not the boss.", "role"),
    ("Joan突然出现", "Joanna appears.", "name"),
    ("她被追讨花销", "The company will recover the expenses.", "outcome"),
])
def test_uncorroborated_specifics_retain_original_for_review(title, event, code):
    report = assess_title(title, event)
    assert report["risk_codes"] == [code]
    assert report["needs_review"] and not report["changed"]
    assert report["title"] == report["original"] == title


def test_legal_documents_and_spoken_references_do_not_establish_the_setting():
    title = "法庭上出示专利权属文件"
    event = "A man presents legal documents and a court order to the panel."
    report = assess_title(title, event, dialogue=["We will meet in the courtroom."])
    assert report["needs_review"] and report["risk_codes"] == ["location"]
    assert not assess_title(title, event, legacy=True)["needs_review"]
    assert not assess_title("男子出示专利权属文件", event)["needs_review"]


@pytest.mark.parametrize("scene", ["法庭内出示文件", "In the courtroom, a man shows a file.",
                                   "Un hombre presenta un documento en la sala de audiencias."])
def test_supported_courtroom_location(scene):
    assert not assess_title("庭审现场出示文件", scene)["needs_review"]


def test_distinguish_refusing_a_request_from_not_answering_the_phone():
    scene = "He dismisses her while talking on his cell phone."
    report = assess_title("男子拒接电话后司机送医", scene)
    assert report["risk_codes"] == ["phone_action"] and report["needs_review"]
    assert not assess_title("男子拒绝请求后司机送医", scene)["needs_review"]
    assert not assess_title("男子拒接电话", "He declines the incoming call.")["needs_review"]


@pytest.mark.parametrize(("title", "words", "review"), [
    ("索赔100美元", "I paid $1,000.", True),
    ("索赔１０００美元", "I paid $1,000.00.", False),
    ("偿还300元", "He returned 300 dollars.", True),
    ("索赔三万", "没有提到具体金额。", True),
    ("索赔5000", "她拿出了5000张照片。", True),
    ("被骗一百万元", "被骗一万元", True),
    ("偿还5000元", "她已偿还人民币5000元。", False),
    ("总裁要求赔偿5000美元", "The CEO demanded 5000 dollars.", False),
])
def test_amounts_preserve_numeric_boundaries_and_currency(title, words, review):
    report = assess_title(title, "A discussion about money.", dialogue=[words])
    assert report["needs_review"] == review
    assert ("amount" in report["risk_codes"]) == review


def test_neutral_title_uses_retained_dialogue_and_leaves_no_flags():
    report = assess_title("Jaime向老板道歉", "A man apologizes.", dialogue=["Jaime, dile al jefe."])
    assert report["risk_codes"] == report["reasons"] == []
    assert report["title"] == report["original"]
    assert not report["needs_review"] and not report["changed"]


def observed(conflict, ending):
    return dict(conflict_evidence=conflict, ending_evidence=ending)


_PLAN = ("追讨花销", "She presents payment records and says she will recover the costs.",
         ["The company will recover the money."], observed("一人出示票据，说明将按程序追偿。", "另一人请她等一下。"))
_POST = ("任命的真相", "He hands her a personnel document.", ["Who was appointed?"],
         observed("他递出文件，指出新任人选。", "她看着照片。"))
_CARD = ("她索要公司卡遭拒，威胁对方明天别来", "She asks for a corporate card. He refuses, then hands her the corporate card.",
         ["If you disagree, don't come tomorrow."],
         observed("职员交出卡片。", "她拿到卡后回身，撂下如果不接受就明天别来的话。"))


@pytest.mark.parametrize(("case", "expected", "risk"), [
    (_PLAN, "出示付款凭证，说明后续追偿计划", "outcome"),
    (_POST, "谁来接任？有人递出人事文件", "spoiler"),
    (_CARD, "拿到公司卡后，她警告对方不接受就明天别来", "outcome"),
])
def test_title_rewrite_requires_event_dialogue_and_observed_action(case, expected, risk):
    title, event, lines, beats = case
    report = assess_title(title, event, dialogue=iter(lines), beats=beats)
    assert report["original"] == title and report["title"] == expected
    assert report["changed"] and not report["needs_review"]
    assert report["risk_codes"] == [risk]
    assert report["rewrite_reason"]
    # Older checkpoints can still be replayed without the new evidence.
    old = assess_title(title, event, dialogue=lines, beats=beats, legacy=True)
    assert not old["changed"] and old["needs_review"] == (case != _CARD)
    assert "rewrite_reason" not in old
    for data in ({}, {"open_question": str(beats)}, {**beats, "conflict_evidence": ""}):
        assert not assess_title(title, event, dialogue=lines, beats=data)["changed"]


@pytest.mark.parametrize(("case", "event", "lines"), [
    (_PLAN, "A receipt lies on the desk. They will recover the costs.", _PLAN[2]),
    (_PLAN, "A bystander claims she presents payment records. They will recover costs.", _PLAN[2]),
    (_PLAN, "她没有出示付款凭证，但将追回花销。", ["将追回花销。"]),
    (_PLAN, "她出示了付款凭证吗？他将会追偿。", ["他将会追偿。"]),
    (_PLAN, "她准备向他出示付款凭证。将追回花销。", ["将追回花销。"]),
    (_PLAN, _PLAN[1], ["We discussed yesterday."]),
    (_PLAN, _PLAN[1], ["She will recover from her accident."]),
    (_PLAN, _PLAN[1], ["I never said he will recover the money."]),
    (_POST, _POST[1], ["Will the meeting happen tomorrow?"]),
    (_POST, _POST[1], ["他没问谁接任。"]),
    (_POST, "He hands her a document.", _POST[2]),
    (_POST, "He never hands over the personnel file.", _POST[2]),
    (_CARD, "A corporate card lies on the desk. He refuses to hand it over.", _CARD[2]),
    (_CARD, _CARD[1], ["Don't come tomorrow."]),
])
def test_incomplete_or_negated_support_preserves_flag(case, event, lines):
    title, _, _, beats = case
    check = assess_title(title, event, dialogue=lines, beats=beats)
    assert check["needs_review"] and not check["changed"] and check["title"] == title


def test_other_risk_blocks_new_rewrite():
    title, event, lines, beats = _POST
    result = assess_title("老板" + title, event, dialogue=lines, beats=beats)
    assert set(result["risk_codes"]) == {"role", "spoiler"}
    assert result["needs_review"] and not result["changed"]


def test_access_dispute_does_not_cancel_a_separate_handoff():
    title, event, lines, beats = _POST

    def check(request):
        evidence = dict(beats, conflict_evidence=request + "，对方递出文件说明新任人选。")
        return assess_title(title, event, dialogue=lines, beats=evidence)

    assert check("她要求取消一名客人的访问权限")["changed"]
    assert check("她要求取消这项任命")["needs_review"]
    assert check("她取消了任命和访问权限")["needs_review"]


def test_partial_dialogue_does_not_confirm_an_exact_title():
    from types import SimpleNamespace
    from clipper.media import Span
    from clipper.selection import editorial_checks

    title, event, lines, beats = _POST
    candidate = SimpleNamespace(events=["a"], evidence=event)
    evidence = SimpleNamespace(events={"a": Span(0, 5000)},
                               turns=[(Span(4600, 5000), "b", lines[0])])
    result = editorial_checks(title, evidence, candidate, [Span(0, 4800)], [], [], beats=beats)
    assert result["title_check"]["needs_review"] and result["title"] == title
    full = editorial_checks(title, evidence, candidate, [Span(0, 5000)], [], [], beats=beats)
    assert full["title_check"]["changed"]


def test_observed_action_uses_the_same_item_speaker_condition_and_warning():
    title = "他索要钥匙被拒，当场警告对方报警"
    event = "一名女子递给他一把钥匙。"
    ending = "他接过钥匙后发出警告，如果不离开就报警。"
    beats = observed("女子交出钥匙。", ending)
    result = assess_title(title, event, beats=beats, dialogue=["如果不离开就报警。"])
    assert result["title"] == "拿到钥匙后，他警告对方不离开就报警"
    for altered, speech, note in [
        ("她" + title[1:], "不离开就报警", beats),
        (title, "不离开就报警", observed("女子交出手机。", ending)),
        (title, "不离开就叫保安", beats),
        (title, "不交钱就报警", beats),
    ]:
        report = assess_title(altered, event, dialogue=speech, beats=note)
        assert report["needs_review"] and not report["changed"]


def test_prior_refusal_then_receipt_reported_in_title_is_not_a_contradiction():
    title, event, lines, beats = _CARD
    explicit = title.replace("，", "，拿到卡后")
    assert not assess_title(explicit, event, beats=beats, dialogue=lines)["risk_codes"]
    assert not assess_title(title, event, beats=observed("索要公司卡。", "她没拿到卡。"))["risk_codes"]


@pytest.mark.parametrize(("title", "source"), [
    ("丈夫出现", "He is not her husband."),
    ("妻子道歉", "No es su esposa."),
    ("老板发话", "他自称是老板。"),
    ("妻子提出抗议", "他称她并不是自己的妻子。"),
    ("前妻现身", "She claims to be his ex-wife."),
])
def test_denied_or_unconfirmed_relationship_is_not_positive_support(title, source):
    report = assess_title(title, source)
    assert report["risk_codes"] == ["role"] and report["needs_review"]
