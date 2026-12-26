"""Check paid review identity and backup budgets with local, deterministic checkpoints."""
from dataclasses import replace

import pytest

from clipper import batch, selection
from clipper.media import Span
from clipper.pacing import Edit
from test_quality_gate import Reviewer, pick, pipeline, story, verdict


@pytest.fixture(autouse=True)
def local_screenings(monkeypatch):
    monkeypatch.setenv("CLIPPER_STANDALONE", "1")
    monkeypatch.setenv("CLIPPER_PREVIEW_REFINEMENT", "1")
    monkeypatch.setenv("CLIPPER_PACING", "1")
    monkeypatch.setattr(batch, "extra_reviews", lambda: 0)
    monkeypatch.setattr(batch.Batch, "_pace", lambda self, cut, *args, **kwargs: Edit((cut,)))
    monkeypatch.setattr(batch, "assess_opening", lambda *args, **kwargs: {"risks": []})


def _record():
    return story((1000, 12000), (13000, 20000), (21000, 25000), (26000, 29000),
                 dialogue=[(2000, 3000), (6000, 7500), (15000, 16500)])


FIRST = pick(1, 1000, 12000, "W0-D1")
SECOND = pick(1, 1000, 12000, "W0-D2")
OTHER = pick(2, 13000, 20000)


def test_rejected_same_clip_and_same_prompt_do_not_consume_another_screening(pipeline):
    store, job, renders = pipeline(_record(), 1)
    model = Reviewer([FIRST, SECOND, OTHER], verdict(matches_event=False), verdict())
    batch.run_batch(job, store, model)
    state = store.snapshot(job.batch_id)
    assert state["state"] == "completed"
    assert state["highlights"][0]["event_ids"] == ["W0-S2"]
    assert model.previews == [b"1000-12000", b"13000-20000"]
    assert renders == [Span(1000, 12000), Span(13000, 20000)]
    stats = state["timings"]["screenings"]
    assert (stats["rejected"], stats["accepted"]) == (1, 1)

    # Simulate interruption after the screenings but before a usable decision.
    store.clear_ranked_outputs(job.id)
    batch.run_batch(job, store, model)
    recovered = store.snapshot(job.batch_id)
    assert recovered["state"] == "completed"
    assert recovered["highlights"][0]["event_ids"] == ["W0-S2"]
    assert model.previews == [b"1000-12000", b"13000-20000"]
    assert len(model.prompts) == 1


@pytest.mark.parametrize("change", [
    "same", "same_prompt", "anchor_prompt", "model", "event", "cut", "fade", "instruction",
])
def test_reuse_requires_same_event_render_instruction_and_reviewer(
        pipeline, monkeypatch, tmp_path, change):
    store, job, _ = pipeline(_record(), 1)
    model = Reviewer([], verdict(matches_event=False), verdict())
    model.review_model = "standard"
    worker = batch.Batch(job, store, model)
    evidence = worker.analyze()
    first, second = map(evidence.resolve, [FIRST, SECOND])
    old = new = Edit((first.span,))
    monkeypatch.setattr(worker, "_render_preview",
                        lambda edit, path: path.write_bytes(str(edit.metadata()).encode()))
    if change in ("same_prompt", "anchor_prompt"):
        monkeypatch.setattr(batch, "review_evidence", lambda tl, c, ev, spans:
                            "same anchor" if change == "same_prompt" else "verify " + c.pick.anchor_id)
    initial, _ = worker.inspect(first, old, tmp_path, evidence)
    assert not initial.accepted

    if change == "model":
        model.review_model = "complex"
    elif change == "event":
        second = replace(second, events=[OTHER.event_id], pick=OTHER)
    elif change == "cut":
        new = Edit((Span(1000, 11800),))
    elif change == "fade":
        new = replace(old, tail_fade_ms=100)
    elif change == "instruction":
        new = replace(old, restored_ms=400, restored_reason="question_answer")
    current, _ = worker.inspect(second, new, tmp_path, evidence)
    if change in ("same", "same_prompt"):
        assert current == initial and len(model.previews) == 1
    else:
        assert current.accepted and len(model.previews) == 2


class BackupReviewer(Reviewer):
    def __init__(self):
        super().__init__([])
        self.requests = []

    def ask(self, prompt, media, schema):
        assert schema is selection.Alternates and not media
        self.requests.append(prompt)
        # Deliberately include too many options and already nominated events.
        return schema(event_ids=["W0-S1", "W0-S2", "W0-S3", "W0-S4"])


def _reserves(worker, evidence, picks):
    ranking = selection.Ranking(highlights=picks)
    choices = list(worker.proposals(evidence, ranking))
    assert choices[:len(picks)] == picks
    assert len(choices) <= 3 * worker.job.highlight_count
    return [p.event_id for p in choices[len(picks):]]


def test_backups_depend_on_available_options_and_remaining_limit(pipeline):
    store, job, _ = pipeline(_record(), 1)
    model = BackupReviewer()
    worker = batch.Batch(job, store, model)
    evidence = worker.analyze()
    assert _reserves(worker, evidence, [FIRST]) == ["W0-S2", "W0-S3"]
    # New worker, same prompt and budget. Reuse the paid backup shortlist.
    worker = batch.Batch(job, store, model)
    evidence = worker.analyze()
    assert _reserves(worker, evidence, [FIRST]) == ["W0-S2", "W0-S3"]
    assert len(model.requests) == 1
    # Same available events but the main shortlist now fills two slots.
    assert _reserves(worker, evidence, [FIRST, SECOND]) == ["W0-S2"]
    assert len(model.requests) == 2
    # Same remaining slot, different eligible events.
    assert _reserves(worker, evidence, [OTHER, pick(2, 13000, 20000, "W0-D3")]) == ["W0-S1"]
    assert len(model.requests) == 3
    assert _reserves(worker, evidence, [FIRST, SECOND, OTHER]) == []
    assert len(model.requests) == 3


def test_oversized_cached_backups_cannot_exceed_the_remaining_slot(pipeline):
    store, job, _ = pipeline(_record(), 1)
    worker = batch.Batch(job, store, BackupReviewer())
    evidence = worker.analyze()
    assert _reserves(worker, evidence, [FIRST, SECOND]) == ["W0-S2"]
    cached = store.checkpoint(job.id, "reserves")
    cached["data"]["highlights"].append(pick(3, 21000, 25000).model_dump())
    store.record(job.id, "reserves", cached)
    assert _reserves(worker, evidence, [FIRST, SECOND]) == ["W0-S2"]


@pytest.mark.parametrize("initial", [[], [FIRST]])
def test_shortage_cannot_veto_screening_unused_scenes(pipeline, initial):
    store, job, _ = pipeline(_record(), 2)

    class Cloud(Reviewer):
        def ask(self, prompt, media, schema):
            if schema is selection.Shortlist:
                return schema(highlights=initial, shortage_reason="no more events")
            if schema is selection.Alternates:
                return schema(event_ids=["bad", "W0-S2", "W0-S2", "W0-S3"])
            return super().ask(prompt, media, schema)

    model = Cloud([], verdict(title="one"), verdict(title="two"))
    batch.run_batch(job, store, model)
    result = store.snapshot(job.batch_id)
    assert result["state"] == "completed"
    assert len(model.previews) == 2
    assert result["highlights"][0]["event_ids"] == (["W0-S1"] if initial else ["W0-S2"])


def test_unrepresented_windows_are_reconsidered_first_within_budget_and_cached(pipeline):
    store, job, _ = pipeline(_record(), 1)

    class Scout(BackupReviewer):
        def ask(self, prompt, media, schema):
            self.requests.append(prompt)
            return schema(event_ids=["W0-S2", "W30000-S2", "W30000-S1", "W60000-S1"])

    model = Scout()
    worker = batch.Batch(job, store, model)
    worker.analyze()
    records = [dict(offset_ms=t, **_record().model_dump()) for t in (0, 30000, 60000)]
    evidence = selection.Evidence(records, [Span(0, 90000)])
    for _ in range(2):
        assert _reserves(worker, evidence, [FIRST]) == ["W30000-S2", "W60000-S1"]
    assert len(model.requests) == 1
    assert "W0-S2" not in model.requests[0] and "action2" in model.requests[0]


def test_window_search_does_not_repeat_proposals_or_bill_after_fill(pipeline):
    store, job, _ = pipeline(_record(), 1)

    class Scout(BackupReviewer):
        def ask(self, prompt, media, schema):
            self.requests.append(prompt)
            return schema(event_ids=["W30000-S1", "W0-S2", "W0-S3"])

    model = Scout()
    worker = batch.Batch(job, store, model)
    worker.analyze()
    records = [dict(offset_ms=t, **_record().model_dump()) for t in (0, 30000)]
    evidence = selection.Evidence(records, [Span(0, 60000)])
    slate = selection.Ranking(highlights=[FIRST], shortage_reason="exhausted")
    proposals = worker.proposals(evidence, slate)
    assert next(proposals) == FIRST
    assert not model.requests
    assert next(proposals).event_id == "W30000-S1"
    assert len(model.requests) == 1
    assert [p.event_id for p in proposals] == ["W0-S2"]
    assert len(model.requests) == 2
    assert "W30000-S1" not in model.requests[-1]
