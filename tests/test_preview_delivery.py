"""Integration of local checks, model review, cached decisions and both exports."""
from dataclasses import replace

import pytest

from clipper import batch
from clipper.pacing import Edit
from test_quality_gate import Reviewer, _PrefetchReviewer, pick, pipeline, story, verdict


@pytest.fixture
def guarded(pipeline, monkeypatch):
    monkeypatch.setattr(batch.Batch, "check_previews", property(lambda self: True))
    monkeypatch.setattr(batch, "assess_opening", lambda *a, **kw: {"risks": []})
    monkeypatch.setattr(batch.Batch, "_pace", lambda self, cut, *a, **kw: Edit((cut,)))
    monkeypatch.setattr(batch.Batch, "_finish_edit",
                        lambda self, edit, hold, evidence: replace(edit, attenuation_db=4, tail_fade_ms=100))
    monkeypatch.setattr(batch, "proposed_hold", lambda *a: 24)
    store, job, _ = pipeline(story((1000, 12000), dialogue=[(2000, 4000)]), 1, {"highlight", "prefixed"})
    model = Reviewer([pick(1, 1000, 12000, "W0-D1")], verdict())
    rendered = []

    def render(self, spans, path, variant="highlight", **options):
        rendered.append((variant, spans, options))
        path.write_bytes(str(sorted(options.items())).encode())
        return path

    monkeypatch.setattr(batch.Batch, "render_spans", render)
    return store, job, model, rendered


def check(kind):
    return {"checked": kind != "unavailable", "kind": kind,
            "warnings": ["possible_short_last_shot"] if kind in ("hard_cut", "uncertain") else []}


def test_tail_fix_discards_the_prefetched_review_video(pipeline, monkeypatch):
    monkeypatch.setenv("CLIPPER_REVIEW_PREFETCH", "1")
    monkeypatch.setenv("CLIPPER_REVIEW_MEDIA_PREFETCH", "1")
    monkeypatch.setattr(batch.Batch, "check_previews", property(lambda self: True))
    monkeypatch.setattr(batch.Batch, "_pace", lambda self, cut, *a, **kw: Edit((cut,)))
    monkeypatch.setattr(batch.Batch, "_finish_edit", lambda self, edit, *a: edit)
    monkeypatch.setattr(batch, "assess_opening", lambda *a, **kw: {"risks": []})
    monkeypatch.setattr(batch, "proposed_hold", lambda *a: 24)
    monkeypatch.setattr(batch, "inspect_tail", lambda p: check("hard_cut" if p.name.startswith("next-") else "clean"))
    store, job, _ = pipeline(story((0, 5000), (8000, 16000), dialogue=[(9500, 11000)]), 2)

    def render(self, spans, path, variant="highlight", **options):
        path.write_bytes(b"fixed" if options.get("tail_hold_ms") else b"original")

    monkeypatch.setattr(batch.Batch, "render_spans", render)
    model = _PrefetchReviewer([pick(1, 0, 5000), pick(2, 8000, 16000, "W0-D1")], verdict(), verdict())
    model.prefetch_review_media = lambda path: {"video": path.read_bytes()}
    # This adapter's cache accepts only on_ready. Passing the stale entry would fail the stage.
    batch.run_batch(job, store, model)
    result = store.snapshot(job.batch_id)
    assert result["state"] == "completed"
    assert result["timings"]["prefetch"]["media_prepared"] == 1
    assert result["timings"]["preview_qc"]["fixed"] == 1
    assert model.previews == [b"original", b"fixed"]


@pytest.mark.parametrize("second", ["clean", "uncertain", "unavailable", "failure"])
@pytest.mark.parametrize("flash", [False, True])
def test_only_send_and_publish_the_verified_version(guarded, monkeypatch, second, flash):
    store, job, model, rendered = guarded
    initial = dict(check("uncertain"), white_rise=True) if flash else check("hard_cut")
    hold = 181 if flash else 24
    monkeypatch.setattr(batch, "proposed_hold", lambda *a: hold)

    def inspect(path):
        if b"tail_hold_ms" not in path.read_bytes():
            return initial
        if second == "failure":
            raise OSError("second probe failed")
        return check(second)

    monkeypatch.setattr(batch, "inspect_tail", inspect)
    batch.run_batch(job, store, model)
    s = store.snapshot(job.batch_id)
    assert s["state"] == "completed"
    row, = store.checkpoint(job.id, "decision")["data"]["highlights"]
    fixed = second == "clean"
    assert row.get("tail_hold_ms", 0) == (hold if fixed else 0)
    assert ("片尾需复看" in row["labels"]) != fixed
    assert row["tail_check"]["kind"] == ("clean" if fixed else initial["kind"])
    assert s["timings"]["preview_qc"]["fixed"] == int(fixed)
    assert s["timings"]["preview_qc"]["failed_fixes"] == int(not fixed)
    assert s["timings"]["prefetch"]["used"] == 0
    assert len(rendered) == 3
    assert len(set(spans for _, spans, _ in rendered)) == 1
    assert rendered[-1][2] == rendered[int(fixed)][2]
    assert all(o["attenuation_db"] == 4 and o["tail_fade_ms"] == 100 for _, _, o in rendered)
    assert (b"tail_hold_ms" in model.previews[0]) == fixed
    for variant in job.variants:
        assert [store.ready_output(job.id, variant, 1).read_bytes()] == model.previews
    store.clear_ranked_outputs(job.id)
    batch.run_batch(job, store, model)
    again = store.snapshot(job.batch_id)
    assert again["state"] == "completed"
    assert len(model.previews) == 1 and again["timings"]["review_cache_hits"] == 1
    assert store.checkpoint(job.id, "decision")["data"]["highlights"] == [row]


def test_fallback_keeps_headroom_after_a_picture_filter_failure(guarded, monkeypatch):
    store, job, model, rendered = guarded
    real = batch.Batch._render_preview

    def render(self, edit, path):
        if edit.tail_fade_ms:
            raise ValueError("optional filter failed")
        real(self, edit, path)

    monkeypatch.setattr(batch.Batch, "_render_preview", render)
    monkeypatch.setattr(batch, "inspect_tail", lambda path: check("hard_cut"))
    batch.run_batch(job, store, model)
    row, = store.checkpoint(job.id, "decision")["data"]["highlights"]
    assert row["pacing_fallback"] and "片尾需复看" in row["labels"]
    assert len(rendered) == 2 and all(o == {"attenuation_db": 4} for _, _, o in rendered)
    assert len(model.previews) == 1


def test_preserve_short_reaction_when_image_is_the_anchor(guarded, monkeypatch):
    store, job, model, rendered = guarded
    model.picks = [pick(1, 1000, 12000)]
    monkeypatch.setattr(batch, "inspect_tail", lambda path: check("hard_cut"))
    batch.run_batch(job, store, model)
    row, = store.checkpoint(job.id, "decision")["data"]["highlights"]
    assert "片尾需复看" in row["labels"]
    assert len(rendered) == 2 and not any("tail_hold_ms" in o for _, _, o in rendered)


def test_legacy_verdict_without_a_tail_probe_is_flagged_without_rebilling(guarded, monkeypatch):
    store, job, model, _ = guarded
    monkeypatch.setattr(batch, "inspect_tail", lambda path: check("clean"))
    batch.run_batch(job, store, model)
    row, = store.checkpoint(job.id, "decision")["data"]["highlights"]
    worker = batch.Batch(job, store, model)
    evidence = worker.analyze()
    edit = Edit((batch.Span(row["start_ms"], row["end_ms"]),), attenuation_db=4, tail_fade_ms=100)
    name = "review/" + batch._review_key(evidence.resolve(model.picks[0]), edit)
    saved = store.checkpoint(job.id, name)
    saved.pop("tail_check")
    store.record(job.id, name, saved)
    store.clear_ranked_outputs(job.id)
    batch.run_batch(job, store, model)
    assert len(model.previews) == 1
    row, = store.checkpoint(job.id, "decision")["data"]["highlights"]
    assert "片尾需复看" in row["labels"]
