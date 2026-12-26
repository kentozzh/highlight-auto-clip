"""A failed screening can be skipped only when the ending defect is identifiable."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from clipper.media import Span
from clipper.pacing import Edit, Removal
from clipper.repair import skip_reason
from clipper.selection import Screening


def verdict(comment="开头直接呈现冲突，结尾在走廊被拦下时音频突然切断。", **changes):
    data = dict(broken_speech=False, misleading=False, missing_referent=False,
                abrupt_audio=True, requires_backstory=False, opening=3, conflict=4,
                ending=4, comment=comment, title="她在走廊被拦下", matches_event=True,
                missing_payoff=False)
    return Screening(**{**data, **changes})


OLD = Edit((Span(4500, 28000),))
HEAD = Edit((Span(1000, 28000),))
LONG = Edit((Span(4500, 31056),))
EMPTY = SimpleNamespace(turns=[])
QUOTE = '开头展示学校成绩。结尾以她停止寄送成绩收束，但音频在最后一句“Next year”处突然截断。'
LINE = "Next year, I collapsed outside the building with severe pain."


def evidence(text=LINE, start=28032, end=33032):
    return SimpleNamespace(turns=[(Span(start, end), "narrator", text)])


def test_opening_only_change_does_not_address_reported_audio_cutoff():
    rejected = verdict()
    assert skip_reason(rejected, OLD, HEAD, EMPTY) == "unchanged_audio_tail"
    assert skip_reason(rejected, HEAD, OLD, EMPTY) == "unchanged_audio_tail"
    assert not rejected.accepted and rejected.rejection_reasons == ["abrupt_audio"]


def test_restoring_a_lead_and_adjusting_constant_gain_does_not_repair_the_tail():
    old = replace(OLD, removals=(Removal(1000, 4500, "lead"),), attenuation_db=2, tail_fade_ms=101)
    new = replace(HEAD, attenuation_db=4, tail_fade_ms=101)
    rejected = verdict("开场她下达命令。结尾处男子看手机时画面突然切断，音频也戛然而止。")
    assert skip_reason(rejected, old, new, EMPTY) == "unchanged_audio_tail"


@pytest.mark.parametrize("changed", [
    replace(HEAD, tail_fade_ms=128), replace(HEAD, tail_hold_ms=67),
    replace(OLD, tail_fade_ms=144), Edit((Span(1000, 28001),)),
    Edit((Span(1000, 12000), Span(13000, 28000))), Edit((Span(26000, 28000),)),
])
def test_preserve_audio_repairs_new_cutpoints_or_internal_join_changes(changed):
    assert skip_reason(verdict(), OLD, changed, EMPTY) is None
    assert skip_reason(verdict(), changed, OLD, EMPTY) is None


@pytest.mark.parametrize("comment", [
    "", "音频突然截断。", "开头音频突然截断，结尾完整。", "结尾说完一句话，冲突清晰。",
    "结尾完整，但开头音频突然截断。", "结尾音频没有突然切断。", "结尾音乐存在爆音，声音突然中断。",
    "开场音频突然切断。结尾画面戛然而止。", "结尾音频未被截断。",
    "结尾处音乐平滑，但画面突然截断。", "结尾在旁白中画面突然切断。",
])
def test_ambiguous_or_opening_complaint_keeps_retry(comment):
    assert skip_reason(verdict(comment), OLD, HEAD, EMPTY) is None


@pytest.mark.parametrize("change", [
    {"abrupt_audio": False}, {"broken_speech": True}, {"misleading": True},
    {"missing_referent": True}, {"missing_payoff": True}, {"matches_event": False},
])
def test_other_review_issues_may_be_improved_by_new_opening(change):
    assert skip_reason(verdict(**change), OLD, HEAD, EMPTY) is None
    assert skip_reason(verdict(QUOTE, **change), OLD, LONG, evidence()) is None


def test_extension_into_the_middle_of_the_same_quoted_sentence():
    assert skip_reason(verdict(QUOTE), OLD, LONG, evidence()) == "incomplete_last_line"
    assert skip_reason(verdict('音频在最后一句"Next year"被截断。'), OLD, LONG,
                       evidence(start=27950)) == "incomplete_last_line"


@pytest.mark.parametrize("ev", [
    EMPTY, evidence(text="It happened next year, after I moved."),
    evidence(text="Next year."), evidence(text="Next year, I left. Then I called her."),
    evidence(end=31400), evidence(start=28700), evidence(end=30990),
    SimpleNamespace(turns=evidence().turns + evidence("Another speaker.").turns),
])
def test_keep_extension_if_quote_or_sentence_clock_is_uncertain(ev):
    assert skip_reason(verdict(QUOTE), OLD, LONG, ev) is None


def test_keep_real_tail_changes_or_unquoted_speech():
    assert skip_reason(verdict(QUOTE), OLD, replace(LONG, tail_fade_ms=144), evidence()) is None
    assert skip_reason(verdict(), OLD, LONG, evidence()) is None
    assert skip_reason(verdict(QUOTE.replace("Next year", "Next")), OLD, LONG, evidence()) is None
