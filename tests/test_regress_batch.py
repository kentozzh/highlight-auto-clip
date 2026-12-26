"""Exercise the regression CLI with real temporary queues and no remote calls."""
import json
import sys
from io import BytesIO
from types import SimpleNamespace

import pytest

from clipper.store import Store
from scripts import regress_batch as regression


def decide(job, store, model):
    if store.checkpoint(job.id, "decision") is None:
        store.record(job.id, "decision", model.ask(job.sources))


def finish(job, store, model):
    decide(job, store, model)
    for variant in job.variants:
        path = job.workdir / f"{variant}.mp4"
        path.write_bytes(b"export")
        store.record(job.id, f"export/1/{variant}", {"state": "ready", "path": str(path)})
    store.record(job.id, "result", {"state": "completed"})


@pytest.fixture
def case(tmp_path, monkeypatch):
    source = Store(tmp_path / "baseline")
    batch = source.create_batch([("a.mp4", BytesIO(b"a")), ("b.mp4", BytesIO(b"b"))], {"highlight"}, 1)
    original = regression.read(source.root, batch)
    dest = tmp_path / "trial"
    calls = []

    class Model:
        model = "offline"
        transfer = SimpleNamespace(snapshot=lambda: {"retries": 0})

        def ask(self, sources):
            calls.append([path.read_bytes() for path in sources])
            return {"state": "ready", "usage": {"total_tokens": 9},
                    "data": {"highlights": [{"title": "test"}]}}

    monkeypatch.setattr(regression, "QwenModel", Model)
    monkeypatch.setattr(regression, "run_batch", finish)

    def invoke(*args):
        monkeypatch.setattr(sys, "argv", ["regress_batch.py", "--live", "--baseline", str(source.root),
                                         "--batch", batch, "--output", str(dest), *args])
        regression.main()
        return json.loads((dest / "after.json").read_text(encoding="utf-8"))

    yield invoke, dest, calls
    assert regression.read(source.root, batch) == original
    assert source.snapshot(batch)["state"] == "queued"


def test_resume_never_claims_an_unrelated_batch(case):
    invoke, dest, calls = case
    invoke()
    other = Store(dest / "jobs")
    extra = other.create_batch([("extra.mp4", BytesIO(b"extra"))], {"highlight"}, 1)
    with pytest.raises(SystemExit) as refused:
        invoke("--resume")
    assert refused.value.code == 2 and len(calls) == 1
    assert other.snapshot(extra)["state"] == "queued"


@pytest.mark.parametrize("variants", [[], ["prefixed"], ["highlight", "prefixed"]])
def test_fresh_run_copies_media_and_respects_variants(case, variants):
    invoke, dest, calls = case
    result = invoke("--variants", *variants) if variants else invoke()
    before = json.loads((dest / "before.json").read_text(encoding="utf-8"))
    assert before["variants"] == ["highlight"] and before["batch"] != result["batch"]
    assert before["sha256"] == result["sha256"]
    assert calls == [[b"a", b"b"]]
    assert result["variants"] == (variants or ["highlight"])
    assert result["snapshot"]["ready_count"] == len(result["variants"])
    assert result["snapshot"]["state"] == "completed" and not result["resumed"]
    events = [json.loads(line) for line in (dest / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {event["run_id"] for event in events} == {result["run_id"]}
    assert events[0]["checkpoint_usage"] == {"total_tokens": 9}


def test_running_trial_blocks_resume_then_recovers_interruption(case, monkeypatch):
    invoke, dest, calls = case

    def interrupted(job, store, model):
        decide(job, store, model)
        monkeypatch.setattr(regression, "run_batch", finish)
        with pytest.raises(RuntimeError, match="任务目录"):
            invoke("--resume")
        assert store.snapshot(job.batch_id)["state"] == "running"
        raise KeyboardInterrupt

    monkeypatch.setattr(regression, "run_batch", interrupted)
    with pytest.raises(KeyboardInterrupt):
        invoke("--variants", "prefixed")
    prior = json.loads((dest / "after.json").read_text(encoding="utf-8"))
    assert prior["snapshot"]["state"] == "running"
    with pytest.raises(SystemExit) as invalid:
        invoke("--resume", "--variants", "highlight")
    assert invalid.value.code == 2
    result = invoke("--resume")
    assert result["resumed"] and result["snapshot"]["state"] == "completed"
    assert result["batch"] == prior["batch"] and result["job"] == prior["job"]
    assert result["variants"] == ["prefixed"]
    assert result["previous_wall_seconds"] == [prior["wall_seconds"]]
    assert result["run_id"] != prior["run_id"]
    assert calls == [[b"a", b"b"]]


def test_event_write_failure_preserves_paid_checkpoint_on_retry(case, monkeypatch, capsys):
    invoke, dest, calls = case

    def fail_export(job, store, model):
        (dest / "events.jsonl").mkdir()  # Real OSError on append, SQLite remains writable.
        decide(job, store, model)
        raise RuntimeError("export interrupted")

    monkeypatch.setattr(regression, "run_batch", fail_export)
    with pytest.raises(RuntimeError, match="export interrupted"):
        invoke()
    assert "Failed to log decision" in capsys.readouterr().err
    failed = json.loads((dest / "after.json").read_text(encoding="utf-8"))
    assert failed["snapshot"]["state"] == "failed" and failed["snapshot"]["retryable"]
    monkeypatch.setattr(regression, "run_batch", finish)
    result = invoke("--resume")
    assert result["snapshot"]["state"] == "completed"
    assert result["stages"]["decision"] == failed["stages"]["decision"]
    assert calls == [[b"a", b"b"]]
