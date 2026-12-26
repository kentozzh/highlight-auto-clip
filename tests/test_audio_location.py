"""Only repair a verified defect. Keep the original gate and paid trial budget."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from clipper import batch
from clipper.media import Span
from clipper.pacing import Edit
from clipper.repair import focus_repair, skip_reason
from test_quality_gate import Reviewer, pick, pipeline, story, verdict

BASE = Edit((Span(5000, 12000),))
BOTH = Span(3200, 14400)
EMPTY = SimpleNamespace(turns=[])


def fault(position="end", source="speech", **extra):
    return verdict(abrupt_audio=True, audio_issue=dict(position=position, source=source,
                                                       evidence="一句话被截掉了"), **extra)


@pytest.mark.parametrize("position,expected", [("end", Span(5000, 14400)), ("start", Span(3200, 12000)),
                                               ("join", BOTH), ("unknown", BOTH)])
def test_location_only_repairs_relevant_edge(position, expected):
    assert focus_repair(fault(position), BASE, BOTH) == expected
    assert focus_repair(fault(position, missing_payoff=True), BASE, BOTH) == BOTH
    assert focus_repair(fault(position), replace(BASE, restored_ms=500), BOTH) == BOTH


@pytest.mark.parametrize("extra", [None, {}, "end", {"source": "audio"},
                                   dict(source="music", position="end", evidence="   ")])
def test_missing_or_invalid_diagnostic_does_not_accept_or_retry(extra):
    result = verdict(abrupt_audio=True, audio_issue=extra)
    assert not result.accepted and result.audio_issue is None
    assert focus_repair(result, BASE, BOTH) == BOTH
    assert skip_reason(result, BASE, Edit((BOTH,)), EMPTY) is None


def test_unchanged_fault_and_unknown_location():
    longer = Edit((Span(5000, 14400),))
    earlier = Edit((Span(3200, 12000),))
    assert skip_reason(fault(), BASE, earlier, EMPTY) == "unchanged_audio_tail"
    assert skip_reason(fault("start"), BASE, longer, EMPTY) == "unchanged_audio_start"
    assert skip_reason(fault("start"), BASE, earlier, EMPTY) is None
    assert skip_reason(fault("start"), BASE, replace(longer, attenuation_db=3), EMPTY) is None
    assert skip_reason(fault("unknown", comment="结尾台词被切断"), BASE, earlier, EMPTY) is None
    assert skip_reason(fault("join"), BASE, longer, EMPTY, ends=[8500]) == "unchanged_audio_join"
    for ends in ([], [6000], [8500, 14000], [13000]):
        assert skip_reason(fault("join"), BASE, longer, EMPTY, ends=ends) is None


@pytest.mark.parametrize("line,voice,prevent", [(Span(13100, 15400), True, True),
                                                (Span(13100, 15400), False, False),
                                                (Span(13100, 14500), True, False),
                                                (Span(13900, 15400), True, False),
                                                (Span(11900, 16400), True, False)])
def test_next_line_requires_timing_and_voice(line, voice, prevent):
    evidence = SimpleNamespace(turns=[(line, "A", "Where did you get it?")])
    def playing(point):
        assert point == 14400
        return voice
    result = skip_reason(fault(), BASE, Edit((BOTH,)), evidence, continues=playing)
    assert result == ("cut_into_next_line" if prevent else None)


def test_repair_screened_once_keeps_opening_and_counts_audio(pipeline, monkeypatch):
    store, job, renders = pipeline(story((5000, 12000)), 1)
    monkeypatch.setattr(batch.Batch, "_pace", lambda self, cut, *args, **kw: Edit((cut,)))
    model = Reviewer([pick(1, 5000, 12000)], fault(), verdict())
    batch.run_batch(job, store, model)
    snapshot = store.snapshot(job.batch_id)
    assert model.previews == [b"5000-12000", b"5000-14400"]
    assert snapshot["timings"]["focused_repairs"] == 1
    assert snapshot["timings"]["audio_faults"] == dict(positions={"end":1}, sources={"speech":1})
    assert snapshot["highlights"][0]["start_ms"] == 5000
    worker = batch.Batch(job, store, model)
    for k in ("review/a", "decision"):
        assert worker.stage_context(k)["audio_review_revision"] == 1
    for k in ("narrative/0", "candidates", "export/1/highlight"):
        assert "audio_review_revision" not in worker.stage_context(k)


def test_changed_gain_can_fix_clipping_even_if_the_out_point_is_unchanged():
    result = verdict(abrupt_audio=True, audio_issue=dict(position="end", source="music",
                                                        evidence="片尾配乐爆音并削波"))
    old = replace(BASE, attenuation_db=2)
    louder_protection = Edit((Span(3200, 12000),), attenuation_db=5)
    assert skip_reason(result, old, louder_protection, EMPTY) is None


def test_head_repair_keeps_tail_trim_history(pipeline, monkeypatch):
    store, job, renders = pipeline(story((5000, 12000)), 1)
    monkeypatch.setattr(batch.Batch, "_pace", lambda self, cut, *args, **kw: Edit((cut,)))
    monkeypatch.setattr(batch.Batch, "_aligned_cut", lambda self, c, repair, ev:
                        (BOTH, BOTH, 0) if repair else (Span(5000, 12200), BASE.spans[0], 0))
    model = Reviewer([pick(1, 5000, 12000)], fault("start"), verdict())
    batch.run_batch(job, store, model)
    row, = store.snapshot(job.batch_id)["highlights"]
    assert model.previews == [b"5000-12000", b"3200-12000"]
    assert row["tail_trim_ms"] == 200


@pytest.mark.parametrize("source,trim,expected", [
    ("music", 0, 13200), ("ambience", 0, 13200), ("speech", 0, 14400), ("music", 160, 14400),
])
def test_bed_repair_respects_visual_cut_and_gets_own_review(pipeline, monkeypatch, source, trim, expected):
    store, job, _ = pipeline(story((5000, 12000)), 1)
    monkeypatch.setattr(batch.Batch, "_pace", lambda self, cut, *args, **kw: Edit((cut,)))
    monkeypatch.setattr(batch.Batch, "_aligned_cut", lambda self, c, repair, ev:
                        (BOTH, BOTH, 0) if repair else (Span(5000, 12000 + trim), BASE.spans[0], 0))
    probes = []
    def quieter(sources, timeline, previous, proposed, evidence):
        probes.append((previous, proposed))
        return 13200
    monkeypatch.setattr(batch.end_audio, "repair_bed_end", quieter)
    model = Reviewer([pick(1, 5000, 12000)], fault(source=source), verdict())
    batch.run_batch(job, store, model)
    snap = store.snapshot(job.batch_id)
    row, = snap["highlights"]
    assert model.previews == [b"5000-12000", f"5000-{expected}".encode()]
    assert row["end_ms"] == expected and row["tail_trim_ms"] == 0
    if expected == 13200:
        assert probes == [(BASE.spans[0], Span(5000, 14400))]
        assert snap["timings"]["bed_repairs"] == [dict(old_ms=12000, proposed_ms=14400, end_ms=13200)]
    else:
        assert not probes and "bed_repairs" not in snap["timings"]
    worker = batch.Batch(job, store, model)
    assert worker.stage_context("decision")["bed_repair_revision"] == 1
    assert "bed_repair_revision" not in worker.stage_context("review/a")
