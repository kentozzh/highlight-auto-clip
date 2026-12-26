"""Exercise the ranked path with real checkpoints, deterministic evidence and a fake renderer."""
from contextlib import contextmanager
from io import BytesIO

import pytest
from pydantic import ValidationError

from clipper import batch, selection
from clipper.media import Span
from clipper.narrative import InvalidStoryEvidence, Narrative
from clipper.pacing import Edit, Removal
from clipper.selection import Evidence, Pick, Shortlist, Screening
from clipper.store import Store
from clipper.timeline import Timeline, Track


def story(*scenes, dialogue=(), duration=30000):
    return Narrative(
        duration_ms=duration, shots=[Span(0, duration)], characters=[dict(id="A", description="witness")],
        scenes=[dict(id=f"S{i}", span=Span(a, b), event=f"event{i}", evidence=f"action{i}")
                for i, (a, b) in enumerate(scenes, 1)],
        dialogue=[dict(span=Span(a, b), speaker="A", text=f"line{i}")
                  for i, (a, b) in enumerate(dialogue, 1)],
    )


def pick(number, start, end, anchor=None, offset=0, through=""):
    key = f"W{offset}-S{number}"
    return Pick(event_id=key, anchor_id=anchor or key, start_ms=start, end_ms=end,
                through_event_id=through)


def verdict(**changes):
    data = dict(title="当庭对质", matches_event=True, missing_payoff=False, broken_speech=False,
                misleading=False, missing_referent=False, abrupt_audio=False, requires_backstory=False,
                opening=4, conflict=5, ending=3, comment="The witness answers and the crowd reacts.")
    return Screening(**{**data, **changes})


class Reviewer:
    def __init__(self, picks, *reviews):
        self.picks = picks
        self.reviews = iter(reviews)
        self.prompts = []
        self.previews = []

    def ask(self, prompt, media, schema):
        if schema is selection.Alternates:
            return schema(event_ids=[])
        if schema is Shortlist:
            assert not media
            self.prompts.append(prompt)
            return Shortlist(highlights=self.picks)
        assert schema is Screening
        self.previews.append(media[0].read_bytes())
        return next(self.reviews)


def track(number, start, end, audio=False):
    return Track(number=number, start=start, end=end, audio=audio, width=64, height=48, origin=0)


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    store = Store(tmp_path / "jobs")
    renders = []

    def render(sources, timeline, span, path, **kwargs):
        renders.append(span)
        path.write_bytes(f"{span.start_ms}-{span.end_ms}".encode())
        return path

    def create(narrative, count, variants=None):
        store.create_batch([("episode.mp4", BytesIO(b"source"))], variants or {"highlight"}, count)
        end = narrative.duration_ms
        layout = Timeline(tracks=[track(1, 0, end)], ends=[end], issues=[], subtitles=[])
        monkeypatch.setattr(batch, "index_sources", lambda _: layout)
        monkeypatch.setattr(batch.Batch, "read_window", lambda self, window: narrative)
        monkeypatch.setattr(batch, "render", render)
        monkeypatch.setattr(batch, "refine_tail", lambda sources, timeline, cut, core, **kw: cut)
        return store, store.claim_next(), renders

    return create


def test_highlights_ready_before_prefix_encoding_and_retry_only_missing_file(pipeline, monkeypatch):
    from threading import Barrier

    monkeypatch.delenv("CLIPPER_EXPORT_WORKERS", raising=False)
    concurrent = Barrier(2)
    store, job, renders = pipeline(story((2000, 8000), (12000, 22000)), 2, {"highlight", "prefixed"})
    model = Reviewer([pick(1, 2000, 8000), pick(2, 12000, 22000)],
                     verdict(title="first"), verdict(title="second"))
    render = batch.render
    attempts = []

    def encode(*args, variant):
        if variant == "prefixed":
            attempts.append(args[3].name)
            assert all(store.ready_output(job.id, "highlight", i) for i in (1, 2))
            if len(attempts) <= 2:
                concurrent.wait(timeout=5)
            if args[3].name == "1-prefixed.mp4" and attempts.count(args[3].name) == 1:
                raise ValueError("first prefix failed")
        return render(*args, variant=variant)

    monkeypatch.setattr(batch, "render", encode)
    batch.run_batch(job, store, model)
    snap = store.snapshot(job.batch_id)
    assert snap["state"] == "partial" and snap["ready_count"] == 3
    exports = snap["timings"]["exports"]
    assert exports["highlight"]["ready"] == 2
    assert exports["prefixed"]["ready"] == exports["prefixed"]["failed"] == 1
    assert exports["highlight"]["finished_after_publish_start"] <= exports["prefixed"]["finished_after_publish_start"]
    store.retry(job.batch_id)
    batch.run_batch(store.claim_next(), store, model)
    snap = store.snapshot(job.batch_id)
    assert snap["state"] == "completed" and snap["ready_count"] == 4
    assert snap["timings"]["exports"]["highlight"]["reused"] == 2
    assert snap["timings"]["exports"]["prefixed"]["reused"] == 1
    assert sorted(attempts[:2]) == ["1-prefixed.mp4", "2-prefixed.mp4"]
    assert attempts[2:] == ["1-prefixed.mp4"]
    assert exports["prefixed"]["workers"] == 2
    assert len(model.previews) == 2 and len(model.prompts) == 1


@pytest.mark.parametrize("setting", ["1", "0", "3", "invalid"])
def test_prefix_serial_setting_and_safe_fallback(pipeline, monkeypatch, setting):
    from threading import get_ident

    monkeypatch.setenv("CLIPPER_EXPORT_WORKERS", setting)
    store, job, _ = pipeline(story((2000, 8000), (12000, 22000)), 2, {"prefixed"})
    model = Reviewer([pick(1, 2000, 8000), pick(2, 12000, 22000)], verdict(), verdict())
    render = batch.render
    threads = []

    def encode(*args, variant):
        if variant == "prefixed":
            threads.append(get_ident())
        return render(*args, variant=variant)

    monkeypatch.setattr(batch, "render", encode)
    batch.run_batch(job, store, model)
    assert store.snapshot(job.batch_id)["state"] == "completed"
    assert threads == [get_ident()] * 2


def test_global_ids_and_dialogue_anchor_include_overlapping_speakers():
    record = story((0, 5000), (5000, 9000), dialogue=[(800, 2000), (1500, 3100), (6000, 7000)])
    evidence = Evidence([dict(offset_ms=t, **record.model_dump()) for t in (0, 30000)],
                        [Span(0, 60000)])
    result = evidence.resolve(pick(1, 31800, 32200, "W30000-D2", offset=30000))
    assert result.events == ["W30000-S1"]
    assert result.core == Span(31500, 33100)
    assert result.span == Span(30800, 33100)
    assert evidence.resolve(pick(1, 1800, 2200)).span == Span(0, 5000)
    assert not evidence.resolve(pick(1, 1800, 2200, "W30000-D2"))
    assert not evidence.resolve(pick(1, 1800, 2200, "W0-D3"))
    assert not evidence.resolve(pick(1, 3200, 4000, "W0-D2"))
    assert not evidence.resolve(pick(1, 4900, 22000))
    with pytest.raises(InvalidStoryEvidence):
        evidence.plan(1, [60000], Reviewer([pick(99, 1800, 2200)]))


def test_corrected_cut_is_screened_and_published_after_reordering(pipeline, monkeypatch):
    store, job, renders = pipeline(story((2000, 8000), (12000, 22000)), 2)
    model = Reviewer([pick(1, 2000, 8000), pick(2, 12000, 22000)],
                     verdict(opening=1, title="slow"), verdict(opening=5, title="fast"))
    monkeypatch.setattr(batch, "refine_tail", lambda sources, timeline, cut, core, **kw:
                        Span(cut.start_ms, cut.end_ms - 80) if kw["visual_anchor"] else cut)
    batch.run_batch(job, store, model)
    state = store.snapshot(job.batch_id)
    assert state["state"] == "completed"
    fast, slow = state["highlights"]
    assert fast["title"] == "fast" and fast["quality_score"] > slow["quality_score"]
    assert fast["tail_trim_ms"] == slow["tail_trim_ms"] == 80
    assert renders == [Span(2000, 7920), Span(12000, 21920)]
    assert model.previews == [b"2000-7920", b"12000-21920"]
    assert store.ready_output(job.id, "highlight", 1).read_bytes() == model.previews[1]
    assert state["timings"]["wall_seconds"] >= state["timings"]["window_wall_seconds"]


@pytest.mark.parametrize("failure", ["rejected", "render", "both"])
def test_optional_jump_can_only_fall_back_to_a_freshly_screened_continuous_cut(pipeline, monkeypatch, failure):
    store, job, renders = pipeline(story((0, 22000)), 1)
    edit = Edit((Span(0, 8000), Span(10500, 22000)), (Removal(8000, 10500, "hold"),))
    monkeypatch.setattr(batch, "tighten", lambda *a: edit)

    def jump(sources, timeline, spans, path, **kwargs):
        if failure == "render":
            raise ValueError("bad transition")
        path.write_bytes(b"jump")
        return path

    monkeypatch.setattr(batch, "render_edit", jump)
    rejected = verdict(matches_event=False, missing_payoff=True, title="do not publish")
    reviews = [] if failure == "render" else [rejected]
    reviews.append(rejected if failure == "both" else verdict(title="continuous"))
    model = Reviewer([pick(1, 0, 22000)], *reviews)
    batch.run_batch(job, store, model)
    snap = store.snapshot(job.batch_id)
    assert renders == [Span(0, 22000)]
    assert model.previews == ([b"jump"] if failure != "render" else []) + [b"0-22000"]
    rejected_count = {"both": 2, "rejected": 1, "render": 0}[failure]
    assert snap["timings"]["screenings"] == {
        "accepted": int(failure != "both"), "rejected": rejected_count,
        "reasons": {"event_mismatch": rejected_count, "missing_payoff": rejected_count} if rejected_count else {},
    }
    if failure == "both":
        assert snap["ready_count"] == 0 and not snap["highlights"]
        return
    item = snap["highlights"][0]
    assert item["title"] == "continuous" and item["pacing_fallback"]
    assert item["duration_ms"] == 22000 and not item["omissions"]
    assert store.ready_output(job.id, "highlight", 1).read_bytes() == b"0-22000"


def test_jump_cut_restored_exactly_without_extra_model_calls(pipeline, monkeypatch):
    store, job, renders = pipeline(story((0, 26000)), 1)
    edit = Edit((Span(0, 9000), Span(11000, 26000)), (Removal(9000, 11000, "hold"),))
    monkeypatch.setattr(batch, "tighten", lambda *a: edit)
    monkeypatch.setenv("CLIPPER_AUDIO_JOINS", "adaptive")
    modes = []

    def jump(sources, timeline, spans, path, **kwargs):
        assert tuple(spans) == edit.spans
        modes.append(kwargs["audio_joins"])
        path.write_bytes(b"kept sections")
        return path

    monkeypatch.setattr(batch, "render_edit", jump)
    model = Reviewer([pick(1, 0, 26000)], verdict())
    batch.run_batch(job, store, model)
    item = store.snapshot(job.batch_id)["highlights"][0]
    assert item["duration_ms"] == 24000 and item["pacing_removed_ms"] == 2000
    assert item["spans"] == edit.metadata()["spans"]
    assert store.checkpoint(job.id, "export/1/highlight")["context"]["spans"] == item["spans"]
    store.ready_output(job.id, "highlight", 1).unlink()
    assert store.retry(job.batch_id)
    monkeypatch.setenv("CLIPPER_PACING", "0")
    monkeypatch.setenv("CLIPPER_AUDIO_JOINS", "legacy")
    batch.run_batch(store.claim_next(), store, model)
    assert modes == ["adaptive", "adaptive"]
    assert len(model.previews) == len(model.prompts) == 1 and not renders
    assert store.ready_output(job.id, "highlight", 1).read_bytes() == b"kept sections"


def test_legacy_audio_and_opening_check_survive_missing_file_recovery(pipeline, monkeypatch):
    store, job, _ = pipeline(story((0, 26000)), 1)
    edit = Edit((Span(0, 9000), Span(11000, 26000)), (Removal(9000, 11000, "hold"),))
    monkeypatch.setattr(batch, "tighten", lambda *a: edit)
    actual = []

    def jump(sources, timeline, spans, path, **kwargs):
        actual.append(kwargs["audio_joins"])
        path.write_bytes(b"recorded")
        return path

    def observe(spans, evidence, *, preview):
        assert preview.read_bytes() == b"recorded"
        return {"speech_source": "vad", "speech_wait_ms": 800, "risks": []}

    monkeypatch.setattr(batch, "render_edit", jump)
    monkeypatch.setattr(batch, "assess_opening", observe)
    monkeypatch.setenv("CLIPPER_AUDIO_JOINS", "legacy")
    reviewer = Reviewer([pick(1, 0, 26000)], verdict())
    batch.run_batch(job, store, reviewer)
    assert store.snapshot(job.batch_id)["highlights"][0]["opening_check"]["speech_wait_ms"] == 800
    store.ready_output(job.id, "highlight", 1).unlink()
    assert store.retry(job.batch_id)
    monkeypatch.setenv("CLIPPER_AUDIO_JOINS", "adaptive")
    batch.run_batch(store.claim_next(), store, reviewer)
    assert actual == ["legacy", "legacy"]
    assert len(reviewer.previews) == 1


def test_disable_pacing_skips_all_optional_probes(pipeline, monkeypatch):
    store, job, renders = pipeline(story((0, 26000)), 1)
    monkeypatch.setenv("CLIPPER_PACING", "0")
    monkeypatch.setattr(batch, "tighten", lambda *a: pytest.fail("unexpected probe"))
    batch.run_batch(job, store, Reviewer([pick(1, 0, 26000)], verdict()))
    assert renders == [Span(0, 26000)]
    assert "opening_revision" not in store.checkpoint(job.id, "decision")["context"]


@pytest.mark.parametrize("reason", ["lead", "setup", "previous_scene"])
def test_opening_omission_must_precede_first_span_and_all_internal_gaps(reason):
    edit = Edit((Span(2000, 9000), Span(10000, 22000)),
                (Removal(0, 2000, reason), Removal(9000, 10000, "hold")))
    row = dict(title="test", event_ids=["W0-S1"], anchor_id="W0-D1", labels=[],
               review=verdict(), first_episode=1, last_episode=1, **edit.metadata())
    assert batch.Selected.model_validate(row).pacing_removed_ms == 3000
    first, gap = row["omissions"]
    for bad in ([gap, first], [dict(first, start_ms=100, end_ms=2100), gap],
                [first, dict(gap, reason=reason)]):
        with pytest.raises(ValidationError, match="Inconsistent removed intervals"):
            batch.Selected.model_validate({**row, "omissions": bad})


@pytest.mark.parametrize("reason", ["setup", "previous_scene"])
def test_opening_revision_preserves_missing_files_and_rechecks_only_changed_media(pipeline, monkeypatch, reason):
    store, job, renders = pipeline(story((0, 22000)), 1)
    monkeypatch.setenv("CLIPPER_PACING", "1")
    monkeypatch.setattr(batch, "assess_opening", lambda *a, **kw: {"risks": []})
    model = Reviewer([pick(1, 0, 22000)], verdict(title="原剪点"), verdict(title="新剪点"))
    old = Edit((Span(1000, 22000),), (Removal(0, 1000, "lead"),))
    new = Edit((Span(2000, 22000),), (Removal(0, 2000, reason),))
    monkeypatch.setattr(batch, "tighten", lambda *a: old)
    batch.run_batch(job, store, model)
    decision = store.checkpoint(job.id, "decision")
    assert decision["context"].pop("opening_revision") == 1
    store.record(job.id, "decision", decision)
    store.ready_output(job.id, "highlight", 1).unlink()
    assert store.retry(job.batch_id)
    monkeypatch.setattr(batch, "tighten", lambda *a: pytest.fail("replanned a missing file"))
    batch.run_batch(store.claim_next(), store, model)
    assert store.ready_output(job.id, "highlight", 1).read_bytes() == b"1000-22000"
    assert store.checkpoint(job.id, "decision") == decision

    # A fresh run can now upgrade the intact decision and reuse the old shortlist.
    monkeypatch.setattr(batch, "tighten", lambda *a: new)
    batch.run_batch(job, store, model)
    state = store.snapshot(job.batch_id)
    assert state["state"] == "completed" and state["highlights"][0]["title"] == "新剪点"
    assert state["timings"][reason + "_trims"] == 1
    assert renders == [old.spans[0], old.spans[0], new.spans[0]]
    assert store.ready_output(job.id, "highlight", 1).read_bytes() == b"2000-22000"
    assert store.checkpoint(job.id, "decision")["context"]["opening_revision"] == 1
    review = "review/" + batch._digest([["W0-S1"], "W0-S1", new.metadata()])
    for name in ("merge", "narrative/0", "candidates", review, "export/1/highlight"):
        assert "opening_revision" not in store.checkpoint(job.id, name)["context"]
    assert len(model.prompts) == 1 and model.previews == [b"1000-22000", b"2000-22000"]


def test_review_model_change_preserves_story_and_shortlist_but_requires_new_screen(pipeline):
    store, job, renders = pipeline(story((1000, 5000)), 1)
    model = Reviewer([pick(1, 1000, 5000)], verdict(title="old"), verdict(title="new"))
    batch.run_batch(job, store, model)
    model.review_model = "new-reviewer"
    batch.run_batch(job, store, model)
    snapshot = store.snapshot(job.batch_id)
    assert snapshot["highlights"][0]["title"] == "new"
    assert len(model.prompts) == 1 and len(model.previews) == 2
    assert snapshot["timings"]["cached_windows"] == 1


def test_complex_edit_review_routing_uses_one_model_per_attempt(pipeline):
    store, job, _ = pipeline(story((2000, 5000), (8000, 12000), (12000, 18000)), 2)
    routes = []

    class Routed(Reviewer):
        @contextmanager
        def review_context(self, complex_edit):
            routes.append(complex_edit)
            yield

    model = Routed([pick(1, 2000, 5000), pick(2, 8000, 18000, through="W0-S3")],
                   verdict(broken_speech=True), verdict(), verdict())
    batch.run_batch(job, store, model)
    assert store.snapshot(job.batch_id)["state"] == "completed"
    assert routes == [False, True, True]
    assert len(model.previews) == 3


def test_upgrade_still_republishes_missing_v3_output_without_reranking(pipeline):
    store, job, _ = pipeline(story((1000, 5000)), 1)
    model = Reviewer([pick(1, 1000, 5000)], verdict())
    batch.run_batch(job, store, model)
    for name in ("decision", "export/1/highlight"):
        check = store.checkpoint(job.id, name)
        check["context"].update(editor=3)
        check["context"].pop("review_model")
        if name == "decision":
            check["data"]["highlights"][0].pop("quality_score")
            check["data"]["highlights"][0].pop("tail_trim_ms")
        store.record(job.id, name, check)
    store.ready_output(job.id, "highlight", 1).unlink()
    assert store.retry(job.batch_id)
    batch.run_batch(store.claim_next(), store, model)
    assert store.snapshot(job.batch_id)["state"] == "completed"
    assert len(model.previews) == len(model.prompts) == 1
    assert store.ready_output(job.id, "highlight", 1).read_bytes() == b"1000-5000"


def test_missing_episode_prevents_even_adjacent_ranges_from_joining():
    timeline = Timeline(tracks=[track(1, 0, 10000), track(3, 10000, 20000)],
                        ends=[10000, 10000, 20000], issues=["second input unreadable"], subtitles=[])
    left = story((6000, 10000), duration=10000)
    right = story((0, 3000), duration=10000)
    records = [dict(offset_ms=0, **left.model_dump()), dict(offset_ms=10000, **right.model_dump())]
    joint = pick(1, 6000, 13000, through="W10000-S1")
    assert Evidence(records, [Span(0, 20000)]).resolve(joint)
    assert not Evidence(records, timeline.runs()).resolve(joint)
    with pytest.raises(ValueError):
        timeline.pieces(Span(9999, 10001))


def test_cross_episode_adjustments_use_local_clocks_and_preserve_required_action(monkeypatch):
    timeline = Timeline(tracks=[track(1, 0, 10000, True), track(2, 10000, 20000, True)],
                        ends=[10000, 20000], issues=[], subtitles=[])
    record = story((8000, 12000), duration=20000)
    evidence = Evidence([dict(offset_ms=0, **record.model_dump())], [Span(5000, 15000)])
    candidate = evidence.resolve(pick(1, 8000, 12000))
    calls = []

    def refine(source, span, bounds):
        calls.append((source, span, bounds))
        return Span(bounds.start_ms, bounds.end_ms)

    monkeypatch.setattr(selection, "refine_edges", refine)
    assert selection.align(candidate, timeline, ["a", "b"]) == Span(5000, 15000)
    assert calls == [("a", Span(8000, 10000), Span(5000, 10000)),
                     ("b", Span(0, 2000), Span(0, 5000))]
    monkeypatch.setattr(selection, "refine_edges", lambda _, part, bounds: Span(part.start_ms + 900, part.end_ms))
    assert selection.align(candidate, timeline, ["a", "b"]) == candidate.span


@pytest.mark.parametrize("change", [
    {"title": "  "}, {"matches_event": False}, {"missing_payoff": True}, {"abrupt_audio": True},
    {"misleading": True}, {"missing_referent": True}, {"broken_speech": True},
])
def test_screening_rejects_incomplete_or_misleading_edits(change):
    assert not verdict(**change).accepted


def test_failed_preview_repaired_once_then_title_and_file_come_from_accepted_preview(pipeline):
    store, job, renders = pipeline(story((5000, 12000)), 1)
    model = Reviewer([pick(1, 5000, 12000)], verdict(missing_payoff=True, title="错误标题"),
                     verdict(title="  证人出庭  ", requires_backstory=True))
    batch.run_batch(job, store, model)
    state = store.snapshot(job.batch_id)
    assert state["state"] == "completed"
    item, = state["highlights"]
    assert item["title"] == "证人出庭" and item["labels"] == ["建议复看"]
    assert len(renders) == 2
    assert renders[1].start_ms < renders[0].start_ms and renders[1].end_ms > renders[0].end_ms
    assert Span(item["start_ms"], item["end_ms"]) == renders[1]
    assert store.ready_output(job.id, "highlight", 1).read_bytes() == model.previews[1]


@pytest.mark.parametrize("passed", [True, False])
def test_audio_only_repair_spends_one_review_on_same_pictures(pipeline, monkeypatch, passed):
    monkeypatch.setenv("CLIPPER_STANDALONE", "0")
    store, job, renders = pipeline(story((5000, 12000)), 1)
    model = Reviewer([pick(1, 5000, 12000)], verdict(abrupt_audio=True), verdict(abrupt_audio=not passed))
    monkeypatch.setattr(batch.end_audio, "repair_fade_ms", lambda *a: 144)

    def encode(sources, timeline, spans, path, *, variant, audio_joins, tail_fade_ms):
        assert spans == renders and tail_fade_ms == 144
        path.write_bytes(b"repaired")
        return path

    monkeypatch.setattr(batch, "render_edit", encode)
    batch.run_batch(job, store, model)
    state = store.snapshot(job.batch_id)
    assert model.previews == [b"5000-12000", b"repaired"]
    assert len(state["highlights"]) == int(passed)
    if passed:
        assert state["highlights"][0]["tail_fade_ms"] == 144
        assert store.ready_output(job.id, "highlight", 1).read_bytes() == b"repaired"


@pytest.mark.parametrize("mode", ["disabled", "mixed", "speech"])
def test_audio_repair_never_masks_other_failures(pipeline, monkeypatch, mode):
    store, job, _ = pipeline(story((5000, 12000)), 1)
    if mode == "disabled":
        monkeypatch.setenv("CLIPPER_PREVIEW_REFINEMENT", "0")
    monkeypatch.setattr(batch.end_audio, "repair_fade_ms",
                        lambda *args: 0 if mode == "speech" else pytest.fail("Unexpected music repair"))
    model = Reviewer([pick(1, 5000, 12000)], verdict(abrupt_audio=True, broken_speech=mode == "mixed"), verdict())
    batch.run_batch(job, store, model)
    row, = store.snapshot(job.batch_id)["highlights"]
    assert row["end_ms"] > 12000 and not row.get("tail_fade_ms")


@pytest.mark.parametrize("use_new_checks", [True, False])
def test_same_tail_repair_keeps_rejection_and_proceeds_to_next_nomination(pipeline, monkeypatch, use_new_checks):
    store, job, renders = pipeline(story((5000, 12000), (18000, 25000)), 1)
    monkeypatch.setenv("CLIPPER_STANDALONE", str(int(use_new_checks)))
    monkeypatch.setattr(batch.Batch, "_align", lambda self, c, repair:
                        Span(c.span.start_ms - (1200 if repair else 0), c.span.end_ms))
    model = Reviewer([pick(1, 5000, 12000), pick(2, 18000, 25000)],
                     verdict(abrupt_audio=True, comment="结尾处音乐突然切断。"), verdict())
    batch.run_batch(job, store, model)
    state = store.snapshot(job.batch_id)
    row, = state["highlights"]
    assert row["start_ms"] == (18000 if use_new_checks else 3800)
    assert len(renders) == 2
    assert state["timings"].get("skipped_repairs") == ({"unchanged_audio_tail": 1} if use_new_checks else None)


@pytest.mark.parametrize("accepted", [True, False, None])
def test_restore_exchange_only_after_unfilled_shortlist(pipeline, monkeypatch, accepted):
    monkeypatch.delenv("CLIPPER_EXCHANGE_REPAIR", raising=False)
    if accepted is not None:
        monkeypatch.setenv("CLIPPER_EXCHANGE_REPAIR", "1")
    doc = story((5000, 75000), dialogue=[(7000, 11000), (13000, 17000), (51000, 56000)], duration=80000)
    for i, turn in enumerate(doc.dialogue):
        turn.text = f"Complete dialogue {i}"
    store, job, renders = pipeline(doc, 1)
    monkeypatch.setattr(batch, "tighten", lambda src, tl, cut, *a, **kw: Edit((cut,)))
    routes = []

    class Routed(Reviewer):
        @contextmanager
        def review_context(self, complex_edit):
            routes.append(complex_edit)
            yield

    model = Routed([pick(1, 5000, 75000, "W0-D3")],
                   verdict(matches_event=False, missing_referent=True), verdict(missing_payoff=not accepted))
    batch.run_batch(job, store, model)
    assert routes == ([False] if accepted is None else [False, True])
    state = store.snapshot(job.batch_id)
    if accepted is None:
        assert renders == [Span(29000, 74000)]
        assert "exchange_repair" not in state["timings"] and not state["highlights"]
        return
    assert renders == [Span(29000, 74000), Span(5000, 75000)]
    assert state["timings"]["exchange_repair"]["accepted"] == accepted
    assert len(state["highlights"]) == int(accepted)
    if accepted:
        assert store.ready_output(job.id, "highlight", 1).read_bytes() == model.previews[1]


def test_rejected_event_replaced_by_backup_without_publishing_rejected_cut(pipeline):
    store, job, renders = pipeline(story((4000, 7000), (14000, 18000)), 1)
    model = Reviewer([pick(1, 4000, 7000), pick(2, 14000, 18000)],
                     verdict(broken_speech=True), verdict(broken_speech=True), verdict())
    batch.run_batch(job, store, model)
    state = store.snapshot(job.batch_id)
    assert state["state"] == "completed" and len(renders) == 3
    assert state["highlights"][0]["event_ids"] == ["W0-S2"]
    assert store.ready_output(job.id, "highlight", 1).read_bytes() == b"14000-18000"


def test_duplicate_proposals_do_not_displace_an_independent_event(pipeline):
    store, job, renders = pipeline(story((0, 7000), (14000, 18000)), 2)
    first = pick(1, 0, 7000)
    model = Reviewer([first, first, pick(2, 14000, 18000)], verdict(), verdict())
    batch.run_batch(job, store, model)
    state = store.snapshot(job.batch_id)
    assert state["state"] == "completed"
    assert [h["event_ids"] for h in state["highlights"]] == [["W0-S1"], ["W0-S2"]]
    assert len(renders) == 2


def test_replayed_dialogue_skips_render_and_review_and_allows_next_pick(pipeline):
    intervals = [(0, 7000), (8000, 15000), (16000, 23000)]
    record = story(*intervals, dialogue=[(start + a, start + b) for start, _ in intervals
                                         for a, b in ((200, 3000), (3500, 6400))])
    for i, line in enumerate(record.dialogue[:4]):
        line.text = ("Confirm the payment before you leave today.",
                     "The bank refused the very same card twice.")[i % 2]
    store, job, renders = pipeline(record, 2)
    model = Reviewer([pick(i, *span) for i, span in enumerate(intervals, 1)], verdict(), verdict())
    batch.run_batch(job, store, model)
    state = store.snapshot(job.batch_id)
    assert state["state"] == "completed"
    assert [r["event_ids"] for r in state["highlights"]] == [["W0-S1"], ["W0-S3"]]
    assert len(renders) == len(model.previews) == 2
    assert state["timings"]["duplicate_events_skipped"] == 1
    duplicate, = store.checkpoint(job.id, "decision")["data"]["duplicate_events"]
    assert duplicate["event_ids"] == ["W0-S2"] and duplicate["duplicate_of"] == ["W0-S1"]


def test_live_beats_title_audit_and_legacy_file_recovery(pipeline):
    record = story((0, 9000), (10000, 19000))
    record.scenes[0].evidence = "The customer falls and protests. The trio are escorted out."
    store, job, _ = pipeline(record, 2)
    original = "女顾客碰瓷"
    beats = dict(conflict="escalation", conflict_evidence="店员请保安带离顾客。",
                 ending="cliffhanger", ending_evidence="顾客离店前要求店员说明理由。",
                 open_question="店员会不会回应？")
    model = Reviewer([pick(1, 0, 9000), pick(2, 10000, 19000)],
                     verdict(title=original, beats=beats), verdict(title="高管离职", conflict=1))
    batch.run_batch(job, store, model)
    state = store.snapshot(job.batch_id)
    first, second = state["highlights"]
    assert first["title"] == first["title_check"]["title"] != original
    assert first["review"]["title"] == first["title_check"]["original"] == original
    assert first["review"]["ending"] == 3 and first["ranking_detail"]["ending"] == 4
    assert second["title_check"]["needs_review"] and "标题待核对" in second["labels"]
    assert state["timings"]["titles_adjusted"] == state["timings"]["titles_flagged"] == 1
    for name in ("decision", "export/1/highlight", "export/2/highlight"):
        saved = store.checkpoint(job.id, name)
        saved["context"].pop("editorial")
        if name == "decision":
            for h in saved["data"]["highlights"]:
                h["title"] = h["review"]["title"]
                h.pop("title_check")
                h.pop("ranking_detail", None)
                h["review"].pop("beats")
        store.record(job.id, name, saved)
    store.ready_output(job.id, "highlight", 1).unlink()
    assert store.retry(job.batch_id)
    batch.run_batch(store.claim_next(), store, model)
    assert store.snapshot(job.batch_id)["highlights"][0]["title"] == original
    assert len(model.prompts) == 1 and len(model.previews) == 2


def test_nonoverlapping_parts_of_same_event_do_not_fill_a_quota(pipeline):
    record = story((1000, 16000), (19000, 25000), dialogue=[(2000, 5000), (10000, 13000)])
    store, job, renders = pipeline(record, 2)
    model = Reviewer([pick(1, 2000, 5000, "W0-D1"), pick(1, 10000, 13000, "W0-D2")], verdict())
    batch.run_batch(job, store, model)
    state = store.snapshot(job.batch_id)
    assert state["state"] == "partial" and not state["retryable"]
    assert state["ready_count"] == 1 and state["error"]
    assert renders == [Span(1000, 16000)]


def test_retry_of_unrelated_nomination_keeps_all_healthy_variants(pipeline, monkeypatch):
    store, job, _ = pipeline(story((1000, 8000), (12000, 20000)), 1, {"highlight", "prefixed"})
    model = Reviewer([pick(1, 1000, 8000), pick(2, 12000, 20000)],
                     verdict(), verdict(matches_event=False))
    render = batch.render

    def fail_first(sources, timeline, span, path, **kwargs):
        if span.start_ms == 1000:
            raise ValueError("transient preview failure")
        return render(sources, timeline, span, path, **kwargs)

    monkeypatch.setattr(batch, "render", fail_first)
    batch.run_batch(job, store, model)
    assert store.snapshot(job.batch_id)["state"] == "partial"
    stamp = {v: store.ready_output(job.id, v, 1).stat().st_mtime_ns for v in job.variants}
    monkeypatch.setattr(batch, "render", render)
    assert store.retry(job.batch_id)
    batch.run_batch(store.claim_next(), store, model)
    snap = store.snapshot(job.batch_id)
    assert snap["state"] == "completed"
    assert all(snap["timings"]["exports"][v]["reused"] == 1 for v in job.variants)
    assert {v: store.ready_output(job.id, v, 1).stat().st_mtime_ns for v in job.variants} == stamp


def test_declined_jump_reapplies_audio_protection_and_reuses_same_options_on_recovery(pipeline, monkeypatch):
    store, job, _ = pipeline(story((0, 22000)), 1, {"highlight", "prefixed"})
    model = Reviewer([pick(1, 0, 22000)], verdict(matches_event=False), verdict())
    jump = Edit((Span(0, 8000), Span(10500, 22000)), (Removal(8000, 10500, "hold"),))
    monkeypatch.setattr(batch, "tighten", lambda *a: jump)
    monkeypatch.setattr(batch.end_audio, "tail_fade_ms", lambda src, tl, spans: 112 if len(spans) == 1 else 136)
    monkeypatch.setattr(batch.end_audio, "headroom_db", lambda *a, prefixed: 2 if prefixed else 0)
    rendered = []

    def encode(sources, timeline, spans, path, *, variant, audio_joins, tail_fade_ms, attenuation_db):
        rendered.append((variant, len(spans), tail_fade_ms, attenuation_db))
        path.write_bytes(str(rendered[-1]).encode())
        return path

    monkeypatch.setattr(batch, "render_edit", encode)
    batch.run_batch(job, store, model)
    assert rendered == [("highlight", 2, 136, 2), ("highlight", 1, 112, 2), ("prefixed", 1, 112, 2)]
    assert store.ready_output(job.id, "highlight", 1).read_bytes() == model.previews[1]
    store.ready_output(job.id, "prefixed", 1).unlink()
    assert store.retry(job.batch_id)
    monkeypatch.setattr(batch.end_audio, "tail_fade_ms", lambda *args: 0)
    monkeypatch.setenv("CLIPPER_PREVIEW_REFINEMENT", "0")
    batch.run_batch(store.claim_next(), store, model)
    assert len(rendered) == 4 and rendered[-1] == rendered[-2] and len(model.previews) == 2


def test_failed_filter_is_not_reapplied_to_original_start(pipeline, monkeypatch):
    store, job, _ = pipeline(story((6000, 23000)), 1)
    model = Reviewer([pick(1, 6000, 23000)], verdict())
    monkeypatch.setattr(batch, "restore_lead", lambda *a: Edit((Span(4800, 23000),), (), 1200, "same_turn"))
    monkeypatch.setattr(batch.end_audio, "tail_fade_ms", lambda *a: 112)
    failed = []

    def encode(*args, **kwargs):
        failed.append(kwargs["tail_fade_ms"])
        raise ValueError("filter unavailable")

    monkeypatch.setattr(batch, "render_edit", encode)
    batch.run_batch(job, store, model)
    assert failed == [112]
    assert store.snapshot(job.batch_id)["state"] == "completed"
    assert model.previews == [b"6000-23000"]


def test_missing_accepted_file_restored_before_retrying_a_failed_nomination(pipeline, monkeypatch):
    store, job, renders = pipeline(story((1000, 8000), (12000, 20000)), 1)
    model = Reviewer([pick(1, 1000, 8000), pick(2, 12000, 20000)], verdict(), verdict())
    render = batch.render

    def fail_first(sources, timeline, span, path, **kwargs):
        if span.start_ms == 1000:
            raise ValueError("source error")
        return render(sources, timeline, span, path, **kwargs)

    monkeypatch.setattr(batch, "render", fail_first)
    batch.run_batch(job, store, model)
    assert store.snapshot(job.batch_id)["state"] == "partial"
    store.ready_output(job.id, "highlight", 1).unlink()
    monkeypatch.setattr(batch, "render", render)
    assert store.retry(job.batch_id)
    batch.run_batch(store.claim_next(), store, model)
    assert renders == [Span(12000, 20000)] * 2
    assert len(model.previews) == 1
    assert store.ready_output(job.id, "highlight", 1).read_bytes() == b"12000-20000"
    assert "source error" in store.snapshot(job.batch_id)["error"]
    assert store.retry(job.batch_id)
    batch.run_batch(store.claim_next(), store, model)
    assert len(model.previews) == 2
    assert store.snapshot(job.batch_id)["state"] == "completed"
    assert store.ready_output(job.id, "highlight", 1).read_bytes() == b"1000-8000"


def test_failed_window_is_a_gap_and_retry_only_rereads_that_window(pipeline, monkeypatch):
    store, job, renders = pipeline(story(), 1)
    monkeypatch.setattr(batch, "_WINDOW_MS", 10000)
    reads = []

    def read(self, window):
        reads.append(window.start_ms)
        if window.start_ms == 10000 and reads.count(10000) == 1:
            raise ValueError("unreadable window")
        return story((0, 10000), duration=10000)

    monkeypatch.setattr(batch.Batch, "read_window", read)
    model = Reviewer([pick(1, 0, 30000, through="W20000-S1"), pick(1, 20000, 30000, offset=20000)],
                     verdict(), verdict())
    batch.run_batch(job, store, model)
    state = store.snapshot(job.batch_id)
    assert state["state"] == "partial" and state["retryable"]
    assert "unreadable window" in state["error"] and "W10000-S1" not in model.prompts[0]
    assert renders == [Span(20000, 30000)]
    assert store.retry(job.batch_id)
    batch.run_batch(store.claim_next(), store, model)
    assert reads == [0, 10000, 20000, 10000]
    assert len(model.prompts) == 2 and "W10000-S1" in model.prompts[1]
    assert store.snapshot(job.batch_id)["state"] == "completed"
    assert store.ready_output(job.id, "highlight", 1).read_bytes() == b"0-30000"


def test_restart_resumes_interrupted_window_without_reanalyzing_the_first(pipeline, monkeypatch):
    class WorkerExit(BaseException):
        pass

    store, job, _ = pipeline(story(), 1)
    monkeypatch.setattr(batch, "_WINDOW_MS", 10000)
    reads = []

    def read(self, window):
        reads.append(window.start_ms)
        if len(reads) == 2:
            raise WorkerExit()
        return story((1000, 5000), duration=10000)

    monkeypatch.setattr(batch.Batch, "read_window", read)
    model = Reviewer([pick(1, 11000, 15000, offset=10000)], verdict())
    with pytest.raises(WorkerExit):
        batch.run_batch(job, store, model)
    assert store.checkpoint(job.id, "narrative/0")["state"] == "ready"
    assert store.checkpoint(job.id, "narrative/10000")["state"] == "running"
    reopened = Store(store.root)
    assert reopened.requeue_interrupted() == 1
    batch.run_batch(reopened.claim_next(), reopened, model)
    assert reads == [0, 10000, 10000, 20000]
    assert reopened.snapshot(job.batch_id)["state"] == "completed"


def test_wrong_event_is_never_published_or_repaired_into_an_unrelated_scene(pipeline):
    store, job, renders = pipeline(story((4000, 9000)), 1)
    model = Reviewer([pick(1, 4000, 9000)], verdict(matches_event=False))
    batch.run_batch(job, store, model)
    state = store.snapshot(job.batch_id)
    assert state["state"] == "failed" and not state["retryable"]
    assert renders == [Span(4000, 9000)]
    assert not state["highlights"]
    assert store.ready_output(job.id, "highlight", 1) is None


def test_id_only_ranking_ignores_model_time_math():
    e = Evidence([dict(offset_ms=720000, **story((3100, 14500)).model_dump())],
                 [Span(720000, 750000)])

    class Cloud:
        def ask(self, prompt, media, schema):
            assert schema is Shortlist
            assert "start_ms" not in str(schema.model_json_schema())
            return schema.model_validate({"highlights": [
                {"event_id": "W720000-S1", "start_ms": 1, "end_ms": 8}]})

    result = e.plan(1, [750000], Cloud())
    assert e.resolve(result.highlights[0]).span == Span(723100, 734500)


def test_runaway_evidence_does_not_reach_ranking_or_screening():
    record = story((5000, 16000)).model_dump()
    record["scenes"][0]["evidence"] = "The door opens. " * 8 + "loop " * 8000
    evidence = Evidence([dict(offset_ms=0, **record)], [Span(0, 30000)])
    reviewer = Reviewer([pick(1, 5000, 16000)])
    plan = evidence.plan(1, [30000], reviewer)
    assert "loop" not in reviewer.prompts[0]
    assert "loop" not in evidence.resolve(plan.highlights[0]).evidence
    assert "The door opens" in reviewer.prompts[0]
    assert len(record["scenes"][0]["evidence"]) > 39000


def test_automatic_reserves_are_limited_to_unused_events(pipeline):
    store, job, renders = pipeline(story((1000, 5000), (12000, 21000)), 1)

    class Cloud(Reviewer):
        def ask(self, prompt, media, schema):
            if schema is selection.Alternates:
                assert "W0-S1" not in prompt
                return schema(event_ids=["bogus", "W0-S1", "W0-S2", "W0-S2"])
            return super().ask(prompt, media, schema)

    cloud = Cloud([pick(1, 1000, 5000)], verdict(matches_event=False), verdict())
    batch.run_batch(job, store, cloud)
    state = store.snapshot(job.batch_id)
    assert state["state"] == "completed"
    assert state["highlights"][0]["event_ids"] == ["W0-S2"]
    assert renders == [Span(1000, 5000), Span(12000, 21000)]


def test_align_removes_episode_flashes_unless_they_contain_a_required_beat():
    timeline = Timeline(tracks=[track(1, 0, 10000), track(2, 10000, 20000), track(3, 20000, 30000)],
                        ends=[10000, 20000, 30000], subtitles=[], issues=[])
    record = story((9940, 20140), dialogue=[(11000, 18000), (9940, 11000)])
    evidence = Evidence([dict(offset_ms=0, **record.model_dump())], timeline.runs())
    c = evidence.resolve(pick(1, 9940, 20140, "W0-D1"))
    assert selection.align(c, timeline, []) == Span(10000, 20000)
    assert selection.align(c, timeline, [], repair=True) == Span(10000, 20000)
    line = evidence.resolve(pick(1, 9940, 20140, "W0-D2"))
    assert selection.align(line, timeline, []) == Span(9940, 20000)
    visual = evidence.resolve(pick(1, 9940, 20140))
    assert selection.align(visual, timeline, []) == Span(9940, 20140)


def test_trimming_an_unrelated_episode_preserves_required_dialogue():
    layout = Timeline(tracks=[track(1, 0, 12000), track(2, 12000, 30000)],
                      ends=[12000, 30000], subtitles=[], issues=[])
    e = Evidence([dict(offset_ms=0, **story((10000, 27000), dialogue=[(10500, 11600)]).model_dump())],
                 layout.runs())
    visual = e.resolve(pick(1, 10000, 27000))
    trimmed = selection.trim_episode_leak(visual, layout)
    assert trimmed.span == Span(12000, 27000)
    dialogue = e.resolve(pick(1, 10000, 27000, "W0-D1"))
    assert selection.trim_episode_leak(dialogue, layout) is None


def test_invalid_window_checkpoint_is_recomputed(pipeline):
    n = story((0, 5000))
    store, job, _ = pipeline(n, 1)
    model = Reviewer([pick(1, 0, 5000)], verdict())
    batch.run_batch(job, store, model)
    check = store.checkpoint(job.id, "narrative/0")
    store.record(job.id, "narrative/0", {**check, "data": {"malformed": True}})
    batch.run_batch(job, store, model)
    assert store.checkpoint(job.id, "narrative/0")["data"] == n.model_dump()
    assert len(model.previews) == 1


def _strong_contender(**changes):
    beats = dict(conflict="escalation", conflict_evidence="对方拒绝签字后，证人当场出示原件。",
                 ending="payoff", ending_evidence="对方拿起笔签字。")
    return verdict(**{"title": "出示原件后签字", "opening": 5, "ending": 5, "beats": beats, **changes})


def _weak_contender():
    # Raw grades would score 77 in second place. One-sided news and a silent
    # reaction lower the effective grades enough to justify a comparison.
    beats = dict(conflict="announcement", conflict_evidence="负责人宣布任命。",
                 ending="reaction", ending_evidence="旁人低头。")
    return verdict(title="宣布任命", ending=5, requires_backstory=True, beats=beats)


@pytest.fixture
def contender_batch(pipeline, monkeypatch):
    monkeypatch.delenv("CLIPPER_EXTRA_REVIEWS", raising=False)
    monkeypatch.setattr(batch, "assess_opening", lambda *a, **kw: {"risks": []})

    class Cloud(Reviewer):
        def ask(self, prompt, media, schema):
            if schema is selection.Alternates:
                pytest.fail("a full batch must not request a backup shortlist")
            answer = super().ask(prompt, media, schema)
            if isinstance(answer, Exception):
                raise answer
            return answer

    def create(second, *extras, nominations=6):
        intervals = [(i * 16000, i * 16000 + 14000) for i in range(6)]
        record = story(*intervals, duration=96000, dialogue=[
            (start + offset, start + offset + 3500) for start, _ in intervals
            for offset in (200, 4500, 9000)])
        record.characters.append(record.characters[0].model_copy(update={"id": "B"}))
        for i, turn in enumerate(record.dialogue[1::3], 1):
            if i != 3:  # Third nomination is a monologue, unlike the other exchanges.
                turn.speaker = "B"
        store, job, _ = pipeline(record, 2)
        picks = [pick(i, *span) for i, span in enumerate(intervals[:nominations], 1)]
        model = Cloud(picks, _strong_contender(title="当庭对质"), second, *extras)
        batch.run_batch(job, store, model)
        return store, job, model, store.snapshot(job.batch_id)

    return create


def test_contender_replaces_only_weak_edit_and_recovers_same_file_after_budget_change(contender_batch, monkeypatch):
    store, job, model, state = contender_batch(_weak_contender(), _strong_contender(opening=4))
    assert state["state"] == "completed" and state["ready_count"] == state["output_count"] == 2
    first, second = state["highlights"]
    assert [first["title"], second["title"]] == ["当庭对质", "出示原件后签字"]
    assert model.previews == [b"0-14000", b"16000-30000", b"48000-62000"]
    assert store.ready_output(job.id, "highlight", 1).read_bytes() == model.previews[0]
    output = store.ready_output(job.id, "highlight", 2)
    assert output.read_bytes() == model.previews[2]
    assert not store.checkpoint(job.id, "export/3/highlight")
    audit = state["timings"]["contenders"]
    assert audit["budget"] == 2 and audit["attempts"] == 1 and not audit["warnings"]
    change, = audit["replacements"]
    assert change["removed_title"] == "宣布任命" and change["title"] == second["title"]
    assert change["event_ids"] == second["event_ids"] == ["W0-S4"]
    assert change["previous_score"] == 60 and change["score"] == second["quality_score"]

    output.unlink()
    monkeypatch.setenv("CLIPPER_EXTRA_REVIEWS", "0")
    assert store.retry(job.batch_id)
    batch.run_batch(store.claim_next(), store, model)
    assert store.snapshot(job.batch_id)["state"] == "completed"
    assert len(model.previews) == 3 and len(model.prompts) == 1
    assert store.ready_output(job.id, "highlight", 2).read_bytes() == model.previews[2]


def test_contender_rejection_and_error_spend_budget_without_repair_or_downgrade(contender_batch):
    store, job, model, state = contender_batch(
        _weak_contender(), _strong_contender(broken_speech=True), ValueError("review unavailable"),
        _strong_contender())
    assert model.previews[2:] == [b"48000-62000", b"64000-78000"]
    assert state["state"] == "completed" and not state["retryable"] and not state["issues"]
    audit = state["timings"]["contenders"]
    assert audit["attempts"] == 2 and audit["warnings"] and not audit["replacements"]
    assert state["highlights"][1]["title"] == "宣布任命"
    assert store.ready_output(job.id, "highlight", 2).read_bytes() == model.previews[1]


@pytest.mark.parametrize("budget,nominations,weak", [("0", 5, True), ("2", 5, False), ("2", 2, True)])
def test_contenders_stop_without_extra_requests(contender_batch, monkeypatch, budget, nominations, weak):
    monkeypatch.setenv("CLIPPER_EXTRA_REVIEWS", budget)
    _, _, model, state = contender_batch(_weak_contender() if weak else _strong_contender(),
                                        nominations=nominations)
    assert state["state"] == "completed" and len(model.previews) == 2
    assert not state["timings"].get("contenders", {}).get("attempts")


class _PrefetchReviewer(Reviewer):
    review_prefetch = True

    def __init__(self, *args):
        super().__init__(*args)
        self.usage = {}
        self.on_ready = None
        self.after_first = None

    @contextmanager
    def review_media_cache(self, on_ready=None):
        self.on_ready = on_ready
        try:
            yield
        finally:
            self.on_ready = None

    def ask(self, prompt, media, schema):
        if schema is Screening:
            self.usage["requests"] = self.usage.get("requests", 0)+1
            self.usage["total_tokens"] = self.usage.get("total_tokens", 0)+13
            if self.on_ready:
                self.on_ready()
            if self.after_first and not self.previews:
                self.after_first()
        return super().ask(prompt, media, schema)


@pytest.mark.parametrize("mode", ["enabled", "disabled", "failed"])
def test_media_prefetch_preserves_review_order_and_recovers_locally(pipeline, monkeypatch, mode):
    from threading import Event, get_ident

    monkeypatch.setenv("CLIPPER_REVIEW_PREFETCH", "1")
    monkeypatch.delenv("CLIPPER_REVIEW_MEDIA_PREFETCH", raising=False)
    if mode == "disabled":
        monkeypatch.setenv("CLIPPER_REVIEW_MEDIA_PREFETCH", "0")
    store, job, renders = pipeline(story((0, 5000), (6500, 12000)), 2)
    foreground = get_ident()
    ready = Event()
    received = []

    class Prefetch(_PrefetchReviewer):
        def prefetch_review_media(self, path):
            assert get_ident() != foreground and not self.previews
            ready.set()
            if mode == "failed":
                raise ValueError("transcode failed")
            return {"video": path.read_bytes()}

        @contextmanager
        def review_media_cache(self, on_ready=None, *, prepared=None):
            assert get_ident() == foreground
            received.append(prepared)
            with super().review_media_cache(on_ready):
                yield

    model = Prefetch([pick(1, 0, 5000), pick(2, 6500, 12000)], verdict(), verdict())
    if mode != "disabled":
        model.after_first = lambda: ready.wait(5)
    batch.run_batch(job, store, model)
    result = store.snapshot(job.batch_id)
    assert result["state"] == "completed"
    assert model.previews == [b"0-5000", b"6500-12000"] and len(renders) == 2
    assert received == [None, {"video": b"6500-12000"} if mode == "enabled" else None]
    assert ready.is_set() == (mode != "disabled")
    stats = result["timings"]["prefetch"]
    assert stats["media_failures"] == int(mode == "failed")
    assert stats["media_prepared"] == int(mode == "enabled")
    assert stats["used"] == 1 and stats["failures"] == 0


def test_preview_overlaps_review_without_changing_calls_or_files(pipeline, monkeypatch):
    from threading import Event, get_ident

    monkeypatch.setenv("CLIPPER_REVIEW_PREFETCH", "1")
    ranges = [(0, 5000), (6500, 12000), (14000, 22000)]
    store, job, renders = pipeline(story(*ranges), 2)
    model = _PrefetchReviewer([pick(i, *r) for i, r in enumerate(ranges, 1)], verdict(), verdict())
    foreground, ready = get_ident(), Event()
    original = batch.render

    def render(sources, timeline, span, dest, **kwargs):
        result = original(sources, timeline, span, dest, **kwargs)
        if span.start_ms == 6500:
            assert get_ident() != foreground and not model.previews
            ready.set()
        return result

    def wait_for_next():
        assert ready.wait(5) and not model.previews

    model.after_first = wait_for_next
    monkeypatch.setattr(batch, "render", render)
    batch.run_batch(job, store, model)
    state = store.snapshot(job.batch_id)
    assert state["state"] == "completed"
    assert ready.is_set() and renders == [Span(*r) for r in ranges[:2]]
    assert model.previews == [b"0-5000", b"6500-12000"]
    assert store.ready_output(job.id, "highlight", 2).read_bytes() == model.previews[1]
    stats = state["timings"]
    assert stats["prefetch"]["scheduled"] == stats["prefetch"]["used"] == 1
    assert stats["prefetch"]["overlap_seconds"] > 0
    assert stats["model_usage"]["review"]["requests"] == 2
    assert stats["model_usage"]["review"]["total_tokens"] == 26
    # Recompute the decision from verified stages without preparing a new preview.
    store.clear_ranked_outputs(job.id)
    batch.run_batch(job, store, model)
    again = store.snapshot(job.batch_id)["timings"]
    assert again["review_cache_hits"] == 2 and again["prefetch"]["scheduled"] == 0
    assert again["model_usage"]["review"]["requests"] == 0


@pytest.mark.parametrize("off", [False, True])
def test_preview_failure_and_disabled_mode_both_recover_serially(pipeline, monkeypatch, off):
    from threading import get_ident

    monkeypatch.setenv("CLIPPER_REVIEW_PREFETCH", "0" if off else "1")
    store, job, renders = pipeline(story((1000, 8000), (12000, 22000)), 2)
    model = _PrefetchReviewer([pick(1, 1000, 8000), pick(2, 12000, 22000)], verdict(), verdict())
    original = batch.render
    foreground = get_ident()

    def faulty(*args, **kwargs):
        if get_ident() != foreground:
            raise ValueError("local encoder busy")
        return original(*args, **kwargs)

    monkeypatch.setattr(batch, "render", faulty)
    batch.run_batch(job, store, model)
    state = store.snapshot(job.batch_id)
    assert state["state"] == "completed" and not state["issues"]
    assert model.previews == [b"1000-8000", b"12000-22000"]
    assert len(renders) == 2
    stats = state["timings"]["prefetch"]
    assert stats["failures"] == stats["scheduled"] == int(not off)
    assert not stats["used"]


def test_prefetch_does_not_bypass_newly_accepted_duplicate(pipeline, monkeypatch):
    monkeypatch.setenv("CLIPPER_REVIEW_PREFETCH", "1")
    store, job, _ = pipeline(story((0, 5000), (6000, 12000), (14000, 20000)), 2)
    model = _PrefetchReviewer([pick(1, 0, 5000), pick(2, 6000, 12000), pick(3, 14000, 20000)],
                              verdict(), verdict())
    original = batch.render
    def render(sources, timeline, span, dest, **kwargs):
        if span.start_ms == 14000:
            assert not list(dest.parent.glob("next-*.mp4"))
        return original(sources, timeline, span, dest, **kwargs)
    monkeypatch.setattr(batch, "render", render)
    monkeypatch.setattr(batch, "duplicate_event", lambda evidence, events, spans, chosen:
                        {"event_ids": events} if chosen and events == ["W0-S2"] else None)
    batch.run_batch(job, store, model)
    state = store.snapshot(job.batch_id)
    assert model.previews == [b"0-5000", b"14000-20000"]
    assert state["timings"]["prefetch"]["discarded"] == 1
    assert state["timings"]["duplicate_events_skipped"] == 1
    assert state["state"] == "completed"


@pytest.mark.parametrize(("counter", "value", "expected"), [
    ("rate_limits", 1, 2), ("timeouts", 2, 2), ("timeouts", 1, 3)])
def test_pressure_stops_only_optional_reviews(pipeline, monkeypatch, counter, value, expected):
    monkeypatch.setenv("CLIPPER_EXTRA_REVIEWS", "2")
    monkeypatch.setattr(batch, "assess_opening", lambda *a, **kw: {"risks": []})
    ranges = [(0, 5000), (6000, 12000), (14000, 20000)]
    record = story(*ranges, dialogue=[(14100, 15700), (16000, 17300), (17900, 19700)])
    record.dialogue[1].speaker = "B"
    store, job, _ = pipeline(record, 2)
    model = _PrefetchReviewer([pick(i, *r) for i, r in enumerate(ranges, 1)],
                              _weak_contender(), _strong_contender(), _strong_contender())
    model.after_first = lambda: model.usage.update({counter: value})
    batch.run_batch(job, store, model)
    state = store.snapshot(job.batch_id)
    assert len(model.previews) == expected and state["ready_count"] == 2
    assert state["state"] == "completed"
    assert bool(state["timings"]["contenders"].get("stop_reason")) == (expected == 2)


def test_failed_ranking_retains_current_usage(pipeline):
    class Broken:
        def __init__(self):
            self.usage = {}

        def ask(self, prompt, media, schema):
            assert schema is Shortlist
            self.usage.update(requests=1, response_ms=312)
            raise RuntimeError("ranking unavailable")

    store, job, _ = pipeline(story((0, 5000)), 1)
    batch.run_batch(job, store, Broken())
    state = store.snapshot(job.batch_id)
    assert state["state"] == "failed" and state["retryable"]
    assert "ranking unavailable" in state["error"]
    assert state["timings"]["wall_seconds"] >= 0
    usage = state["timings"]["model_usage"]
    assert usage["ranking"]["requests"] == 1 and usage["ranking"]["response_ms"] == 312
    assert usage["review"]["requests"] == 0


def test_cache_only_adapter_can_run_without_prefetch_callback(pipeline):
    class CacheOnly(Reviewer):
        @contextmanager
        def review_media_cache(self):
            self.entered = True
            yield

    store, job, _ = pipeline(story((0, 5000)), 1)
    model = CacheOnly([pick(1, 0, 5000)], verdict())
    batch.run_batch(job, store, model)
    assert model.entered and store.snapshot(job.batch_id)["state"] == "completed"


@pytest.mark.parametrize("previous", [True, False])
def test_restored_lead_never_overlaps_prior_winner_or_uses_an_extra_attempt(pipeline, monkeypatch, previous):
    monkeypatch.setenv("CLIPPER_PACING", "1")
    store, job, renders = pipeline(story((0, 5500), (6000, 23000)), 2 if previous else 1)
    first, second = pick(1, 0, 5500), pick(2, 6000, 23000)
    model = Reviewer([first, second] if previous else [second],
                     verdict() if previous else verdict(misleading=True), verdict())

    def extend(sources, timeline, edit, candidate, evidence):
        if candidate.pick.event_id == second.event_id:
            return Edit((Span(4800, 23000),), (), 1200, "same_turn")
        return edit

    monkeypatch.setattr(batch, "restore_lead", extend)
    batch.run_batch(job, store, model)
    state = store.snapshot(job.batch_id)
    assert state["state"] == "completed"
    assert renders == [Span(0, 5500) if previous else Span(4800, 23000), Span(6000, 23000)]
    assert len(model.previews) == 2 and state["timings"]["restored_ms"] == 0
    assert state["timings"]["pacing_fallbacks"] == int(not previous)


def test_quality_upgrade_restores_old_file_before_running_new_rules(pipeline, monkeypatch):
    store, job, _ = pipeline(story((3000, 23000)), 1)
    model = Reviewer([pick(1, 3000, 23000)], verdict(), verdict())
    monkeypatch.setenv("CLIPPER_PACING", "1")
    batch.run_batch(job, store, model)
    old = store.checkpoint(job.id, "decision")
    assert old["context"].pop("quality_revision") == 1
    store.record(job.id, "decision", old)
    store.ready_output(job.id, "highlight", 1).unlink()
    assert store.retry(job.batch_id)
    monkeypatch.setattr(batch, "restore_lead",
                        lambda *a: Edit((Span(1800, 23000),), (), 1200, "same_turn"))
    batch.run_batch(store.claim_next(), store, model)
    assert store.ready_output(job.id, "highlight", 1).read_bytes() == b"3000-23000"
    assert len(model.previews) == 1
    batch.run_batch(job, store, model)
    assert model.previews == [b"3000-23000", b"1800-23000"]
    assert len(model.prompts) == 1
    assert store.snapshot(job.batch_id)["timings"]["restored_ms"] == 1200
