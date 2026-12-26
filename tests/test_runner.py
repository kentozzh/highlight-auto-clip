from collections import Counter
from io import BytesIO

import httpx
import pytest
from pydantic import BaseModel

from clipper import runner
from clipper.editor import Decision
from clipper.media import Span
from clipper.narrative import Narrative
from clipper.store import Store


class Reply(BaseModel):
    answer: str


@pytest.fixture
def case(tmp_path, monkeypatch):
    store = Store(tmp_path)
    batch = store.create_batch([("episode.mp4", BytesIO(b"source"))], {"highlight", "prefixed"})
    job = store.claim_next()
    calls = Counter()
    remaining = {"model": 1, "prefixed": 1}

    class FakeModel:
        model = "test-model"

        def __init__(self):
            self.usage = {"total_tokens": 100}

        def ask(self, prompt, media, schema):
            self.usage["total_tokens"] += 10
            if remaining["model"]:
                remaining["model"] -= 1
                return schema.model_validate({})
            return schema(answer="ok")

    def analyze(source, model):
        calls["narrative"] += 1
        return Narrative(
            characters=[], dialogue=[], shots=[Span(0, 1000)], duration_ms=1000,
            scenes=[{"id": "S1", "span": Span(0, 1000), "event": "Choice", "evidence": "Reaction"}],
        )

    def select(source, narrative, model, workdir):
        calls["decision"] += 1
        model.ask("screen", [], Reply)
        return Decision(spans=[Span(0, 1000)], labels=["建议复看"], candidates=[], reason="Backstory")

    def export(source, spans, variant, output):
        calls[variant] += 1
        if variant == "prefixed":
            assert store.ready_output(job.id, "highlight").read_bytes() == b"highlight"
        if remaining.get(variant, 0):
            remaining[variant] -= 1
            raise TimeoutError("Slow export")
        output.write_bytes(variant.encode())
        return output

    monkeypatch.setattr(runner, "analyze", analyze)
    monkeypatch.setattr(runner, "select_highlight", select)
    monkeypatch.setattr(runner, "export", export)
    return job, store, FakeModel(), calls, remaining


def test_second_export_reuses_decision(case):
    job, store, model, calls, _ = case
    runner.run_episode(job, store, model)
    assert calls == {"narrative": 1, "decision": 1, "highlight": 1, "prefixed": 2}
    row = store.snapshot(job.batch_id)["episodes"][0]
    assert row["state"] == "completed"
    assert row["labels"] == ["建议复看"]
    decision = store.checkpoint(job.id, "decision")
    assert decision["usage"] == {"total_tokens": 20}
    assert decision["model"] == "test-model"


def test_exhaustion_and_resume_rebuild_only_missing_exports(case):
    job, store, model, calls, remaining = case
    remaining["prefixed"] = 3
    runner.run_episode(job, store, model)
    assert store.snapshot(job.batch_id)["episodes"][0]["state"] == "partial"
    assert calls["prefixed"] == 3
    runner.run_episode(job, store, model)
    assert store.snapshot(job.batch_id)["episodes"][0]["state"] == "completed"
    assert calls == {"narrative": 1, "decision": 1, "highlight": 1, "prefixed": 4}
    store.ready_output(job.id, "prefixed").write_bytes(b"corrupt")
    runner.run_episode(job, store, model)
    assert calls["prefixed"] == 5
    assert calls["highlight"] == 1


def test_failed_first_variant_still_attempts_second(case, monkeypatch):
    job, store, model, calls, _ = case

    def export(source, spans, variant, output):
        calls[variant] += 1
        if variant == "highlight":
            raise ValueError("Invalid encoder configuration")
        output.write_bytes(b"prefixed")
        return output

    monkeypatch.setattr(runner, "export", export)
    runner.run_episode(job, store, model)
    assert calls["highlight"] == calls["prefixed"] == 1
    assert store.ready_output(job.id, "prefixed")
    assert store.snapshot(job.batch_id)["episodes"][0]["state"] == "partial"


def test_corrupt_source_fails_without_retry(case, monkeypatch):
    job, store, model, calls, _ = case

    def analyze(source, model):
        calls["narrative"] += 1
        raise ValueError("ffprobe: Invalid data found when processing input")

    monkeypatch.setattr(runner, "analyze", analyze)
    runner.run_episode(job, store, model)
    assert calls == {"narrative": 1}
    assert store.snapshot(job.batch_id)["episodes"][0]["state"] == "failed"


def test_model_retry_exhaustion_retains_usage_across_resume(case):
    job, store, model, calls, remaining = case
    remaining["model"] = 3
    runner.run_episode(job, store, model)
    first = store.checkpoint(job.id, "decision")
    assert first["state"] == "failed"
    assert first["usage"] == {"total_tokens": 30}
    assert first["attempts"] == 1
    assert calls == {"narrative": 1, "decision": 1}
    runner.run_episode(job, store, model)
    second = store.checkpoint(job.id, "decision")
    assert second["state"] == "ready"
    assert second["usage"] == {"total_tokens": 40}
    assert second["elapsed_seconds"] >= first["elapsed_seconds"]
    assert calls["narrative"] == 1
    assert store.snapshot(job.batch_id)["episodes"][0]["state"] == "completed"


@pytest.mark.parametrize("breakage", ["source", "missing-source", "model", "decision"])
def test_failed_recomputation_retracts_stale_downloads(case, monkeypatch, breakage):
    job, store, model, _, _ = case
    runner.run_episode(job, store, model)

    assert all(store.ready_output(job.id, variant) for variant in job.variants)

    def check_downloads():
        outputs = store.snapshot(job.batch_id)["episodes"][0]["outputs"]
        for variant in job.variants:
            assert store.ready_output(job.id, variant) is None
            assert outputs[variant]["download_path"] is None

    def fail(*args):
        check_downloads()
        raise ValueError("Unable to recompute")

    if breakage == "source":
        job.source.write_bytes(b"new source")
    elif breakage == "missing-source":
        job.source.unlink()
    elif breakage == "model":
        model.model = "changed-model"
    else:
        decision = store.checkpoint(job.id, "decision")
        store.record(job.id, "decision", {**decision, "data": {}})
        monkeypatch.setattr(runner, "select_highlight", fail)
    if breakage != "decision":
        monkeypatch.setattr(runner, "analyze", fail)
    runner.run_episode(job, store, model)
    check_downloads()
    row = store.snapshot(job.batch_id)["episodes"][0]
    assert row["state"] == "failed"
    if breakage != "missing-source":
        assert row["error"] == "Unable to recompute"

def test_content_rejection_isolated_without_retry(case, monkeypatch):
    job, store, model, calls, _ = case
    ask = model.ask

    def reject(*args):
        calls["inspection"] += 1
        httpx.Response(400, request=httpx.Request("POST", "https://model.invalid"),
                       json={"error": {"code": "data_inspection_failed", "message": "private"}}).raise_for_status()

    monkeypatch.setattr(model, "ask", reject)
    runner.run_episode(job, store, model)
    episode = store.snapshot(job.batch_id)["episodes"][0]
    assert episode["state"] == "failed"
    assert episode["error"] == "模型服务的内容审核拒绝了该输入视频（data_inspection_failed）"
    assert calls["inspection"] == 1
    store.create_batch([("other.mp4", BytesIO(b"other"))], {"highlight"})
    sibling = store.claim_next()
    monkeypatch.setattr(model, "ask", ask)
    runner.run_episode(sibling, store, model)
    assert store.snapshot(sibling.batch_id)["episodes"][0]["state"] == "completed"


def test_invalid_story_evidence_has_bounded_stage_retries(case, monkeypatch):
    job, store, model, calls, _ = case

    def inconsistent(source, model):
        calls["narrative"] += 1
        raise runner.InvalidStoryEvidence("Duplicate character or scene reference")

    monkeypatch.setattr(runner, "analyze", inconsistent)
    runner.run_episode(job, store, model)
    assert calls == {"narrative": 3}
    assert store.snapshot(job.batch_id)["episodes"][0]["state"] == "failed"
