import json

import pytest

from clipper import event_similarity
from clipper.event_similarity import duplicate_event, overlap_notice
from clipper.media import Span
from clipper.selection import Evidence


_FIRST = "No puedo entregarte la llave. La caja sigue cerrada."
_SECOND = "Entonces lee la carta que estaba debajo del reloj."
_THIRD = "No es tu firma. Alguien ha cambiado los documentos."
_SCENE = "A visitor opens the brass safe and discovers a child's red shoe instead of the contracts."
_DETAIL = "She turns the key twice, lifts the tiny shoe into the light and drops the envelope on the floor."


def evidence(*groups, details=()):
    records = []
    for i, lines in enumerate(groups):
        duration = max(1, len(lines)) * 2000
        records.append(dict(
            offset_ms=i * 30000, shots=[],
            scenes=[dict(span=dict(start_ms=0, end_ms=duration), event=_SCENE,
                         evidence=details[i] if details else _DETAIL)],
            dialogue=[dict(span=dict(start_ms=j*2000, end_ms=(j+1)*2000),
                           speaker=f"C{i+j}", text=text) for j, text in enumerate(lines)]))
    return Evidence(records, [Span(0, len(groups)*30000)])


def compare(records):
    first, second = records.order
    return duplicate_event(records, [second], (records.events[second],), [
        dict(event_ids=[first], title="同一标题", **vars(records.events[first]))])


def test_independent_windows_replay_with_changed_punctuation_and_split_turns():
    records = evidence([_FIRST, _SECOND, _THIRD], [
        "¡NO PUEDO entregarte la llave!", "La caja sigue cerrada.",
        _SECOND.replace("estaba", "está"), _THIRD,
    ])
    match = compare(records)
    assert match["event_ids"] == ["W30000-S1"] and match["duplicate_of"] == ["W0-S1"]
    assert match["matched_lines"] == 3 and .9 < match["score"] <= 1
    assert 0 < match["coverage"] <= 1 and "对白" in match["reason"]
    assert json.loads(json.dumps(match)) == match


def test_two_distinct_chinese_lines_can_confirm_a_replay():
    lines = ["你把离婚协议藏在了哪只箱子里面？", "打开保险柜就知道谁才是真正的继承人了。"]
    assert compare(evidence(lines, lines))["matched_lines"] == 2


@pytest.mark.parametrize("left,right", [
    ([_FIRST], [_FIRST]),
    ([_FIRST, _FIRST], [_FIRST, _FIRST]),
    (["No hace falta.", "¡Jaime!", "Gracias."], ["No hace falta.", "¡Jaime!", "Gracias."]),
    ([_FIRST, _SECOND], [_SECOND, _FIRST]),
    ([_FIRST, _SECOND], [_FIRST, _THIRD]),
    ([_FIRST, _SECOND], [_FIRST, _SECOND, _THIRD,
                         "La policía acaba de encontrar el contrato perdido en el jardín."]),
    (["Jorge, ¿por qué me quitaste la tarjeta?", "Tu empresa ya no puede pagar el auto."],
     ["Jorge, ¿por qué lo has traído a la empresa?", "La tarjeta y el auto eran para otra persona."]),
])
def test_one_line_shared_topic_different_outcomes_or_larger_story_are_not_replays(left, right):
    # Generic scene descriptions are identical even for the negative cases.
    assert compare(evidence(left, right)) is None


def test_compare_only_the_retained_intervals_of_both_edits():
    records = evidence([_FIRST, _SECOND, _THIRD], [_FIRST, _SECOND, _THIRD])
    prior = dict(event_ids=["W0-S1"], start_ms=0, end_ms=6000, spans=[
        dict(start_ms=0, end_ms=2000), dict(start_ms=4000, end_ms=6000)])
    assert duplicate_event(records, ["W30000-S1"], [Span(30000, 34000)], [prior]) is None
    retained = [Span(30000, 32000), Span(34000, 36000)]
    assert duplicate_event(records, ["W30000-S1"], retained, [prior])["matched_lines"] == 2
    # Retaining 200 ms of a two-second line does not retain what was said.
    assert duplicate_event(records, ["W30000-S1"], [Span(30000, 34200)], [prior]) is None


def test_silent_action_needs_both_a_detailed_event_and_the_same_evidence():
    assert compare(evidence([], [], details=[_DETAIL, _DETAIL.replace("shoe", "key")])) is None
    assert compare(evidence([], [], details=["same office", "same office"])) is None
    assert compare(evidence([], []))["matched_lines"] == 0


def test_identical_event_reference_is_explicit_even_without_lines():
    records = evidence([])
    chosen = [dict(event_ids=["W0-S1"], start_ms=0, end_ms=2000)]
    result = duplicate_event(records, ["W0-S1"], (Span(0, 2000),), chosen)
    assert result["score"] == 1 and "同一组" in result["reason"]


_SHARED = [_FIRST, _SECOND, _THIRD]
_LATER = ["La policía acaba de encontrar el contrato perdido en el jardín.",
          "Hay dos testigos esperando para hablar con la jueza."]


@pytest.mark.parametrize("reverse", [False, True])
def test_containment_with_new_dialogue_is_only_a_notice_and_scored_once(reverse, monkeypatch):
    records = evidence(_SHARED, _SHARED + _LATER)
    a, b = reversed(records.order) if reverse else records.order
    args = records, [b], [records.events[b]], [dict(event_ids=[a], **vars(records.events[a]))]
    calls = []
    original = event_similarity.SequenceMatcher

    def matcher(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(event_similarity, "SequenceMatcher", matcher)
    assert duplicate_event(*args) is None
    result = overlap_notice(*args)
    assert result["event_ids"] == [b] and result["duplicate_of"] == [a]
    assert result["coverage"] == 1 and result["matched_lines"] == 3
    assert "后续" in result["reason"] and len(calls) == 1
    # The same IDs with a shorter retained cut must not reuse the longer profile.
    trimmed = (records, ["W30000-S1"], [Span(30000, 36000)],
               [dict(event_ids=["W0-S1"], start_ms=0, end_ms=6000)])
    assert duplicate_event(*trimmed)
    assert overlap_notice(*trimmed) is None and len(calls) == 2


@pytest.mark.parametrize("left,right", [
    (_SHARED, _SHARED),
    (_SHARED, _LATER + _SHARED),
    (_SHARED, _SHARED + _SHARED),
    (_SHARED[:2], _SHARED[:2] + _LATER),
    (_SHARED, _SHARED[:2] + _LATER + _LATER),
    ([], []),
])
def test_no_advisory_without_three_shared_lines_and_new_continuation(left, right):
    records = evidence(left, right)
    prior = dict(event_ids=["W0-S1"], **vars(records.events["W0-S1"]))
    assert overlap_notice(records, ["W30000-S1"], [records.events["W30000-S1"]], [prior]) is None


def test_unrelated_dialogue_needs_no_sequence_alignment(monkeypatch):
    records = evidence(_SHARED, [
        "Voy a llegar a Lisboa esta misma tarde.",
        "Me encontrarás en la estación junto a la plaza.",
        "El tren acaba de salir de Madrid con retraso.",
    ])
    monkeypatch.setattr(event_similarity, "SequenceMatcher",
                        lambda *a, **kw: pytest.fail("unrelated texts should skip alignment"))
    assert compare(records) is None
