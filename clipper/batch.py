"""Resumable batch analysis, evidence-bound editing and verified publication."""
import hashlib
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from subprocess import SubprocessError
from tempfile import TemporaryDirectory
from time import perf_counter

from pydantic import BaseModel, Field, ValidationError, model_validator

from .contenders import extra_reviews, improve
from .anchor import complete_reaction, review_evidence
from .cold_open import improve_opening
from .context_lead import restore_context
from .conflicts import defer_conflicts, find_conflict
from .excerpts import bind_exchange, excerpt_prompt, protects_turns
from .hook import tighten_approach
from . import end_audio
from .dialogue import calibrate_dialogue
from .edges import refine_tail, trim_visual_overrun
from .event_similarity import duplicate_event
from .exchange import recover_exchange
from .lead_in import restore_lead
from .media import BED_RELEASES_MS, Span, export
from .narrative import MAX_EVIDENCE_CHARS, Narrative, analyze, normalize_units
from .opening import assess_opening
from .pacing import LEAD_REASONS, Edit, Removal, tighten
from .preview_queue import PreviewQueue
from .priority import prioritize
from .independent import prioritize_independent
from .grounding import prioritize_grounded
from .quoted_turns import omitted_quote
from .preview_qc import inspect_tail
from .tail_guard import proposed_hold
from .store import published_file
from .repair import focus_repair, skip_reason
from .shortlist import rank_for_screening
from .runner import _RetryingModel, _error_text, _run_stage
from .selection import (Candidate, Evidence, Ranking, Screening, align, editorial_checks, order_highlights,
                        overlaps, screen, trim_episode_leak)
from .timeline import Timeline, audio_join_mode, index_sources, render, render_edit
from .usage import BatchUsage
from .windows import map_windows, recovery_cut, worker_count

_WINDOW_MS = 240_000


class _EditRenderFailed(Exception):
    """An optional cut failed locally before any screening request."""


@dataclass(frozen=True)
class _Preview:
    key: str
    candidate: Candidate
    aligned: Span
    cut: Span
    edit: Edit
    probe_seconds: float
    path: Path
    tail_check: dict | None = None
    prefetched: bool = True
    media: dict | None = None


def _review_key(candidate, edit):
    return _digest([candidate.events, candidate.pick.anchor_id, edit.metadata()])


class Selected(BaseModel):
    title: str = Field(min_length=1)
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    first_episode: int = Field(gt=0)
    last_episode: int = Field(gt=0)
    event_ids: list[str] = Field(min_length=1)
    anchor_id: str
    labels: list[str]
    review: Screening
    quality_score: int | None = Field(default=None, ge=0, le=100)
    tail_trim_ms: int = Field(default=0, ge=0)
    spans: list[Span] = Field(default_factory=list)
    omissions: list[Removal] = Field(default_factory=list)
    duration_ms: int | None = Field(default=None, gt=0)
    pacing_removed_ms: int = Field(default=0, ge=0)
    pacing_fallback: bool = False
    restored_ms: int = Field(default=0, ge=0, le=3800)
    restored_reason: str = ""
    attenuation_db: int = Field(default=0, ge=0, le=6)
    tail_fade_ms: int = Field(default=0, ge=0, le=max(BED_RELEASES_MS))
    tail_hold_ms: int = Field(default=0, ge=0, le=400)
    opening_check: dict | None = None
    tail_check: dict | None = None
    title_check: dict | None = None
    ranking_detail: dict | None = None
    overlap_notice: dict | None = None

    @model_validator(mode="after")
    def check_cut(self):
        if self.tail_fade_ms > 144 and self.tail_fade_ms not in BED_RELEASES_MS:
            raise ValueError("Invalid music release")
        intervals = self.spans or [Span(self.start_ms, self.end_ms)]
        if 120 < self.tail_hold_ms < 160 or (self.tail_hold_ms > 120 and self.end_ms-self.start_ms < 6000):
            raise ValueError("Invalid transition hold")
        if self.tail_hold_ms and (len(intervals) != 1 or self.first_episode != self.last_episode):
            raise ValueError("A picture hold requires a single continuous episode")
        if (intervals[0].start_ms != self.start_ms or intervals[-1].end_ms != self.end_ms
                or any(s.start_ms >= s.end_ms for s in intervals)
                or any(a.end_ms > b.start_ms for a, b in zip(intervals, intervals[1:]))):
            raise ValueError("Invalid edit intervals")
        actual = sum(s.end_ms-s.start_ms for s in intervals)
        if self.duration_ms is not None and self.duration_ms != actual:
            raise ValueError("Inconsistent edit duration")
        internal = [(a.end_ms, b.start_ms) for a, b in zip(intervals, intervals[1:]) if a.end_ms < b.start_ms]
        gaps = [(g.start_ms, g.end_ms) for g in self.omissions if g.reason not in LEAD_REASONS]
        if (internal != gaps or any(g.end_ms <= g.start_ms or g.start_ms < 0 for g in self.omissions)
                or any(g.reason in LEAD_REASONS and (i or g.end_ms != self.start_ms)
                       for i, g in enumerate(self.omissions))
                or sum(g.end_ms-g.start_ms for g in self.omissions) != self.pacing_removed_ms):
            raise ValueError("Inconsistent removed intervals")
        return self


class Decision(BaseModel):
    highlights: list[Selected]
    duplicate_events: list[dict] = Field(default_factory=list)
    contenders: dict | None = None
    shortage_reason: str
    issues: list[str]


def _fingerprint(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return [info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _digest(value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


class Batch:
    def __init__(self, job, store, model):
        self.job, self.store, self.model = job, store, model
        self.sources = job.sources
        self.guarded = _RetryingModel(model)
        self.context = {"model": getattr(model, "model", type(model).__qualname__),
                        "pipeline": 3, "window_ms": _WINDOW_MS,
                        "inputs": [_fingerprint(p) for p in self.sources]}
        self.issues = []
        self.previews = {}
        self.screened = {}
        self.tail_checks = {}
        self._window_dirs = {}
        self._recovery_spans = set()
        self.exchanges = []
        self.timings = {}
        self.usage = BatchUsage()
        opt_in = getattr(model, "review_prefetch", False) and callable(getattr(model, "review_media_cache", None))
        self.queue = PreviewQueue(opt_in and os.getenv("CLIPPER_REVIEW_PREFETCH", "1").lower()
                                  not in {"0", "false", "off"})
        self.prefetch_media = getattr(model, "prefetch_review_media", None)
        if os.getenv("CLIPPER_REVIEW_MEDIA_PREFETCH", "1").lower() in {"0", "false", "off"}:
            self.prefetch_media = None
        self.extra_reviews = extra_reviews()
        self.legacy_quality = False  # Used by offline comparisons of earlier cuts.
        self.pacing = os.getenv("CLIPPER_PACING", "1").lower() not in {"0", "false", "off"}
        self.refinements = os.getenv("CLIPPER_PREVIEW_REFINEMENT", "1").lower() not in {"0", "false", "off"}
        self.standalone = os.getenv("CLIPPER_STANDALONE", "1").lower() not in {"0", "false", "off"}
        self.exchange_repair = os.getenv("CLIPPER_EXCHANGE_REPAIR", "").lower() in {"1", "true", "on"}
        self.event_beats = os.getenv("CLIPPER_EVENT_BEATS", "1").lower() not in {"0", "false", "off"}
        self.production_qc = os.getenv("CLIPPER_PRODUCTION_QC", "1").lower() not in {"0", "false", "off"}
        self.grounded = os.getenv("CLIPPER_GROUNDED_EVENTS", "1").lower() not in {"0", "false", "off"}

    @property
    def ground_events(self):
        return self.grounded and self.check_previews and len(self.sources) >= 3

    @property
    def check_previews(self):
        return self.production_qc and self.beat_checks and self.pacing and len(self.sources) >= 3

    @property
    def production_checks(self):
        return self.standalone and self.refinements and not self.legacy_quality

    @property
    def beat_checks(self):
        return self.production_checks and self.event_beats

    def stage_context(self, name, extra=None):
        context = {**self.context, **(extra or {})}
        if name == "decision" or name.startswith("review/"):
            context["audio_review_revision"] = 1
        # Preview keys already contain the exact edit. Reuse unchanged media.
        if name == "decision" and self.pacing:
            context["opening_revision"] = 1
        if name == "decision" and not self.legacy_quality:
            context["quality_revision"] = 1
            if self.refinements:
                context["preview_revision"] = 6 if self.beat_checks else 4 if self.production_checks else 2
                if self.check_previews:
                    context["preview_revision"] = 12 if self.ground_events else 11
                if self.production_checks and self.pacing:
                    context["bed_repair_revision"] = 1
                    context["music_release_revision"] = 1
                if self.production_checks and self.exchange_repair:
                    context["exchange_repair"] = 1
        if name == "candidates" and self.production_checks and len(self.sources) >= 3:
            context["shortlist_revision"] = 4 if self.ground_events else 2 if self.beat_checks else 1
        if name == "decision" and self.extra_reviews:
            context["contenders"] = [1, self.extra_reviews]
        if context.get("editor") in (5, 6) and name in {"candidates", "reserves", "window_reserves"}:
            context["editor"] = 4  # Initial nominations are independent of cut decisions.
        if context.get("editor") in (4, 5, 6) and (name == "decision" or name.startswith(("review/", "export/"))):
            review = getattr(self.model, "review_model", context["model"])
            context["review_model"] = review
        return context

    def cached(self, name, extra=None):
        check = self.store.checkpoint(self.job.id, name) or {}
        if check.get("state") == "ready" and check.get("context") == self.stage_context(name, extra):
            return check
        return {}

    def restore(self, name, schema, extra=None):
        check = self.cached(name, extra)
        if check:
            try:
                return schema.model_validate(check.get("data"))
            except ValidationError:
                # A truncated or obsolete checkpoint must not poison every retry.
                pass
        return None

    def stage(self, name, action, serialize=None, extra=None):
        save = serialize or (lambda value: {"state": "ready", "data": value.model_dump()})
        return _run_stage(self.store, self.job, name, self.model,
                          self.stage_context(name, extra), action, save, usage_sink=self.usage.record)

    def read_window(self, window):
        start, end = window.start_ms, window.end_ms
        existing = self._window_dirs.get(window)
        with nullcontext(existing) if existing else TemporaryDirectory(dir=self.job.workdir) as folder:
            pieces = self.timeline.pieces(window)
            track, local = pieces[0]
            if (len(pieces) == 1 and local == Span(0, track.end - track.start)
                    and window not in self._recovery_spans):
                video = self.sources[track.number-1]
            else:
                video = Path(folder)/"proxy.mp4"
                if not video.is_file():
                    # A timed-out renderer can leave an incomplete MP4. Only a
                    # successful return may populate this window's retry cache.
                    draft = Path(folder)/"pending.mp4"
                    rendered = render(self.sources, self.timeline, window, draft, proxy=True)
                    video = rendered.replace(video) if existing else rendered
            cues = [{**c, "start_ms": max(start, c["start_ms"]) - start,
                     "end_ms": min(end, c["end_ms"]) - start} for c in self.timeline.subtitles
                    if c["start_ms"] < end and start < c["end_ms"]]
            options = {}
            if self.beat_checks and len(self.sources) >= 3:
                options["episode_joins"] = sorted({t-start for t in self.timeline.ends if start < t < end})
            if self.ground_events:
                options["grounded"] = True
            return analyze(video, self.guarded, subtitles=cues, allow_empty=True, window_ms=end-start, **options)

    def _record_window(self, window):
        start = window.start_ms
        name = f"narrative/{start}"
        saved = self.restore(name, Narrative)
        if saved and saved.duration_ms == window.end_ms - start:
            raw = saved.model_dump()
            record = normalize_units(saved, window.end_ms - start)
            if record.model_dump() != raw:
                previous = self.cached(name)
                self.store.record(self.job.id, name, {**previous, "data": record.model_dump(),
                                                     "normalized_units": True})
            return record, True, None
        try:
            cache = getattr(self.model, "story_media_cache", None)
            with TemporaryDirectory(dir=self.job.workdir) as folder, cache() if callable(cache) else nullcontext():
                self._window_dirs[window] = folder
                try:
                    return self.stage(name, lambda: self.read_window(window)), False, None
                finally:
                    del self._window_dirs[window]
        except Exception as error:
            return None, False, _error_text(error)

    def _analysis_windows(self):
        """Split only on a subsequent run. A fresh run never expands its request budget."""
        self._recovery_spans.clear()
        for window in self.timeline.windows(_WINDOW_MS):
            start, end = window.start_ms, window.end_ms
            if end-start < 120_000:
                yield window
                continue
            name = f"window_plan/{start}"
            plan = self.cached(name)
            cut = plan.get("split_ms")
            if (plan.get("end_ms") != end or type(cut) is not int
                    or not start+60_000 <= cut <= end-60_000):
                parent = f"narrative/{start}"
                previous = self.store.checkpoint(self.job.id, parent) or {}
                usage = previous.get("usage") or {}
                if (not self.check_previews or previous.get("context") != self.stage_context(parent)
                        or previous.get("state") != "failed" or not isinstance(usage, dict)
                        or type(usage.get("timeouts")) is not int or usage["timeouts"] < 2
                        or type(usage.get("requests")) is not int or usage["requests"] < 3):
                    yield window
                    continue
                cut = recovery_cut(window, self.timeline.ends)
                # Save the layout before either child starts. If the process
                # stops after one succeeds, never resubmit that half on resume.
                self.store.record(self.job.id, name, dict(state="ready", context=self.stage_context(name),
                                                         split_ms=cut, end_ms=end))
            self.timings.setdefault("split_windows", []).append([start, cut, end])
            halves = (Span(start, cut), Span(cut, end))
            self._recovery_spans.update(halves)
            yield from halves

    def analyze(self):
        workers = worker_count(self.model)
        previous = self.restore("merge", Timeline)
        if previous and not previous.issues:
            self.timeline = previous
        else:
            if not previous:
                self.store.clear_ranked_outputs(self.job.id)
            self.timeline = self.stage("merge", lambda: index_sources(self.sources))
        offset = getattr(self.job, "first_index", 1) - 1
        self.issues.extend(re.sub(r"^第 (\d+) 集", lambda m: f"第 {int(m[1]) + offset} 集", issue)
                           for issue in self.timeline.issues)
        self.context["layout"] = _digest(self.timeline.model_dump())
        records, available = [], []
        windows = list(self._analysis_windows())
        start_clock = perf_counter()
        results = map_windows(self.model, windows, self._record_window, workers)
        self.timings.update(window_workers=min(workers, len(windows)), window_count=len(windows),
                            window_wall_seconds=perf_counter() - start_clock,
                            cached_windows=sum(cached for _, cached, _ in results))
        for window, (record, _, error) in zip(windows, results, strict=True):
            start = window.start_ms
            if error is not None:
                self.issues.append(f"窗口 {start/1000:g}–{window.end_ms/1000:g} 秒分析失败：{error}")
                continue
            records.append({"offset_ms": start, **record.model_dump()})
            if (available and available[-1].end_ms == start
                    and any(r.start_ms < start < r.end_ms for r in self.timeline.runs())):
                available[-1] = Span(available[-1].start_ms, window.end_ms)
            else:
                available.append(window)
        self.original_evidence = _digest(records)
        self.timings["long_scene_evidence"] = sum(
            len(scene["evidence"]) > MAX_EVIDENCE_CHARS for r in records for scene in r["scenes"])
        records, repairs = calibrate_dialogue(records)
        self.timings["dialogue_repairs"] = repairs
        editor = 6 if audio_join_mode() == "adaptive" else 5
        self.context.update(evidence=_digest(records) if repairs else self.original_evidence,
                            count=self.job.highlight_count, editor=editor if self.pacing else 4,
                            editorial=1)
        return Evidence(records, available)

    def render_spans(self, spans, path, variant="highlight", *, attenuation_db=0, tail_fade_ms=0, tail_hold_ms=0):
        if tail_hold_ms:
            if len(spans) != 1:
                raise ValueError("A picture hold requires one span")
            (track, local), = self.timeline.pieces(spans[0])
            return export(self.sources[track.number-1], [local], variant, path,
                          tail_hold_ms=tail_hold_ms, tail_fade_ms=tail_fade_ms, attenuation_db=attenuation_db)
        if len(spans) == 1 and not (attenuation_db or tail_fade_ms):
            return render(self.sources, self.timeline, spans[0], path, variant=variant)
        mode = "adaptive" if self.context["editor"] == 6 else "legacy"
        options = {"attenuation_db": attenuation_db} if attenuation_db else {}
        if tail_fade_ms:
            options["tail_fade_ms"] = tail_fade_ms
        return render_edit(self.sources, self.timeline, list(spans), path, variant=variant, audio_joins=mode,
                           **options)

    def _render_preview(self, edit, path):
        return self.render_spans(edit.spans, path, **edit.render_options())

    def _review_input(self, candidate, edit, evidence):
        prompt = ""
        if self.refinements and not self.legacy_quality and evidence is not None:
            prompt = review_evidence(self.timeline, candidate, evidence, edit.spans)
            if self.beat_checks and candidate.pick.setup_id and candidate.pick.response_id:
                prompt = excerpt_prompt(candidate, evidence, edit.spans, prompt)
        extra = {"anchor_prompt": _digest(prompt)} if prompt else None
        # Different nominations can produce the identical screening request.
        # Do not merge different anchors if they actually changed the prompt.
        request = (tuple(candidate.events), prompt or candidate.evidence, edit.instruction(),
                   edit.spans, tuple(sorted(edit.render_options().items())),
                   getattr(self.model, "review_model", self.context["model"]))
        return prompt, extra, request

    def _render_for_review(self, edit, path):
        try:
            self._render_preview(edit, path)
        except (OSError, ValueError, SubprocessError) as exc:
            if edit.removals or edit.restored_ms or edit.render_options():
                raise _EditRenderFailed(str(exc)) from exc
            raise

    def _check_preview(self, candidate, edit, directory, evidence, prepared, aligned, cut, allow_fix):
        """Check the exact MP4 before selecting its review key or paying for a verdict."""
        key = _review_key(candidate, edit)
        _, extra, request = self._review_input(candidate, edit, evidence)
        if request in self.screened:
            return edit, None, self.tail_checks.get(request)
        saved = self.cached(f"review/{key}", extra)
        if saved and self.restore(f"review/{key}", Screening, extra):
            return edit, None, saved.get("tail_check")
        if not prepared or prepared.key != key or not prepared.path.is_file():
            path = directory / f"{key}.mp4"
            self._render_for_review(edit, path)
            prepared = _Preview(key, candidate, aligned, cut, edit, 0, path, prefetched=False)

        started = perf_counter()
        stats = self.timings.setdefault("preview_qc", dict(checked=0, unavailable=0, fixed=0,
                                                          warnings=0, failed_fixes=0, seconds=0.0))
        qc = prepared.tail_check or inspect_tail(prepared.path)
        stats["checked" if qc["checked"] else "unavailable"] += 1
        verify_source = qc.get("white_rise") or qc.get("two_frame_cut")
        if (allow_fix and (qc["kind"] == "hard_cut" or verify_source) and not edit.tail_hold_ms
                and candidate.pick.anchor_id not in candidate.events):
            try:
                hold = proposed_hold(qc, edit, self.sources, self.timeline, evidence)
                core = candidate.required or candidate.core
                required_end = core.end_ms if verify_source else core.start_ms
                if hold and required_end < edit.spans[-1].end_ms - hold:
                    fixed = replace(edit, tail_hold_ms=hold)
                    new_key = _review_key(candidate, fixed)
                    new_path = directory / f"fixed-{new_key}.mp4"
                    self._render_preview(fixed, new_path)
                    after = inspect_tail(new_path)
                    if after["checked"] and after["kind"] == "clean":
                        qc = {**after, "before": qc, "fixed_ms": hold}
                        edit = fixed
                        prepared = replace(prepared, key=new_key, path=new_path, edit=fixed, media=None)
                        stats["fixed"] += 1
                    else:
                        stats["failed_fixes"] += 1
            except (OSError, ValueError, SubprocessError):
                # Never discard a usable render because an optional fix failed.
                stats["failed_fixes"] += 1
        stats["warnings"] += int(bool(qc["warnings"]))
        stats["seconds"] += perf_counter()-started
        return edit, replace(prepared, tail_check=qc), qc

    def inspect(self, candidate, edit, directory, evidence, *, prepared=None):
        key = _review_key(candidate, edit)
        name = f"review/{key}"
        prompt, extra, request = self._review_input(candidate, edit, evidence)
        if request in self.screened:
            self.timings["duplicate_screenings"] = self.timings.get("duplicate_screenings", 0) + 1
            return self.screened[request]
        check = self.restore(name, Screening, extra) if extra else self.restore(name, Screening)
        if check:
            self.timings["review_cache_hits"] = self.timings.get("review_cache_hits", 0) + 1
            saved = self.cached(name, extra)
            self.tail_checks[request] = saved.get("tail_check")
            self.screened[request] = check, saved.get("opening_check")
            return self.screened[request]
        path = directory / f"{key}.mp4"
        rendered = False
        if prepared and prepared.key == key and prepared.path.is_file():
            path = prepared.path
            rendered = True
            if prepared.prefetched:
                self.queue.used()
        tail_check = prepared.tail_check if rendered else None
        opening = None

        def review():
            nonlocal opening, rendered
            if not rendered or not path.is_file():
                self._render_for_review(edit, path)
                rendered = True
            target = replace(candidate, evidence=prompt) if prompt else candidate
            verdict = screen(self.guarded, path, target, pacing=edit.instruction())
            if verdict.accepted:
                started = perf_counter()
                opening = assess_opening(edit.spans, evidence, preview=path)
                self.timings["opening_probe_seconds"] = (
                    self.timings.get("opening_probe_seconds", 0) + perf_counter() - started)
            return verdict

        cache = getattr(self.model, "review_media_cache", None)
        hooks = {"on_ready": self.queue.start} if self.queue.enabled else {}
        if rendered and prepared.media is not None:
            hooks["prepared"] = prepared.media
        with cache(**hooks) if callable(cache) else nullcontext():
            verdict = self.stage(name, review, lambda r: {
                "state": "ready", "data": r.model_dump(), "events": candidate.events,
                "opening_check": opening, "tail_check": tail_check, **edit.metadata()}, extra)
        # A repair is a different clip. Count each fresh verdict once, never
        # network retries, failed renders or previous checkpoint hits.
        stats = self.timings.setdefault("screenings", dict(accepted=0, rejected=0, reasons={}))
        stats["accepted" if verdict.accepted else "rejected"] += 1
        for reason in verdict.rejection_reasons:
            stats["reasons"][reason] = stats["reasons"].get(reason, 0) + 1
        if verdict.abrupt_audio:
            issues = self.timings.setdefault("audio_faults", {"positions": {}, "sources": {}})
            issue = verdict.audio_issue
            for group, field in (("positions", "position"), ("sources", "source")):
                value = getattr(issue, field, "unknown")
                issues[group][value] = issues[group].get(value, 0) + 1
        if verdict.accepted:
            self.previews[(edit.spans, tuple(sorted(edit.render_options().items())))] = path
        else:
            path.unlink(missing_ok=True)
        self.screened[request] = verdict, opening
        self.tail_checks[request] = tail_check
        return self.screened[request]

    def proposals(self, evidence, ranking):
        # Both searches are lazy: reaching the requested count stops billing.
        yield from ranking.highlights
        options = evidence.available(ranking)
        remaining = self.job.highlight_count * 3 - len(ranking.highlights)
        if not options or remaining <= 0:
            return
        windows = evidence.uncovered(options)
        missing = {key: options[key] for keys in windows.values() for key in keys}
        other = {k: v for k, v in options.items() if k not in missing}
        log = self.timings["recovery"] = dict(uncovered=list(windows), available=len(options),
                                              budget=remaining, initial_shortage=bool(ranking.shortage_reason))
        for stage, pool in (("window_reserves", missing), ("reserves", other)):
            limit = min(len(pool), remaining)
            if not limit:
                continue
            context = {"reserve_options": _digest([2, pool, limit])}
            extra = self.restore(stage, Ranking, context)
            if not extra:
                try:
                    extra = self.stage(stage, lambda: evidence.backups(
                        pool, limit, self.guarded, windows=windows if stage == "window_reserves" else None),
                                       extra=context)
                except Exception as error:
                    self.issues.append(f"{stage} 补选失败：{_error_text(error)}")
                    continue
            picks = extra.highlights[:limit]
            log[stage] = [p.event_id for p in picks]
            remaining -= len(picks)
            yield from picks

    def _align(self, candidate, repair):
        return align(candidate, self.timeline, self.sources, repair)

    def _aligned_cut(self, candidate, repair, evidence):
        aligned = self._align(candidate, repair)
        if candidate.required and not protects_turns(candidate, evidence, (aligned,)):
            # A fixed 350 ms handle can exceed the length of a short answer.
            # Keep any useful extension on the other edge of the aligned cut.
            aligned = Span(min(aligned.start_ms, candidate.span.start_ms),
                           max(aligned.end_ms, candidate.span.end_ms))
        cut, hold = self._refine(aligned, candidate)
        if candidate.required and not protects_turns(candidate, evidence, (cut,)):
            cut, hold = aligned, 0
        return aligned, cut, hold

    def _refine(self, aligned, candidate):
        options = {"trim_black": False} if self.legacy_quality else {}
        guarded = []
        if self.refinements and self.pacing and not self.legacy_quality:
            options["guarded_hold"] = guarded
            if self.production_checks:
                options["protect_transition"] = True
        cut = refine_tail(self.sources, self.timeline, aligned, candidate.required or candidate.core,
                          visual_anchor=candidate.pick.anchor_id in candidate.events, **options)
        return cut, guarded[0] if guarded else 0

    def _pace(self, cut, candidate, evidence, *, optional=False, legacy_pacing=False):
        options = {"quick_start": True} if optional else {}
        if legacy_pacing:
            options["legacy"] = True
        edit = tighten(self.sources, self.timeline, cut, candidate, evidence, **options)
        if self.beat_checks and not protects_turns(candidate, evidence, edit.spans):
            edit = Edit((cut,))
        if optional or self.legacy_quality:
            return edit
        edit = restore_lead(self.sources, self.timeline, edit, candidate, evidence)
        if self.production_checks:
            edit = restore_context(self.sources, self.timeline, edit, candidate, evidence)
        if self.refinements:
            edit = improve_opening(self.sources, self.timeline, edit, candidate, evidence)
        if self.beat_checks:
            edit = tighten_approach(self.sources, self.timeline, edit, candidate, evidence)
            if not protects_turns(candidate, evidence, edit.spans):
                return Edit((cut,))
        return edit

    def _quieter_end(self, verdict, old, cut, evidence):
        issue = verdict.audio_issue
        if (not self.pacing or verdict.rejection_reasons != ["abrupt_audio"] or not issue
                or issue.position != "end" or issue.source not in ("music", "ambience")
                or len(old.spans) != 1 or old.removals or old.restored_ms or old.tail_hold_ms
                or cut.start_ms != old.spans[0].start_ms or cut.end_ms <= old.spans[0].end_ms):
            return None
        return end_audio.repair_bed_end(self.sources, self.timeline, old.spans[0], cut, evidence)

    def _finish_edit(self, edit, hold, evidence):
        if not (self.refinements and self.pacing) or self.legacy_quality:
            return edit
        spans = edit.spans
        if len(spans) != 1 or len(self.timeline.pieces(spans[0])) != 1:
            hold = 0
        level = end_audio.headroom_db(self.sources, self.timeline, spans, prefixed="prefixed" in self.job.variants)
        release = (end_audio.preview_fade_ms(self.sources, self.timeline, spans, turns=evidence.turns)
                   if self.production_checks else end_audio.tail_fade_ms(self.sources, self.timeline, spans))
        return replace(edit, tail_hold_ms=hold, tail_fade_ms=release,
                       attenuation_db=max(level, edit.attenuation_db))

    def _prepare_candidate(self, candidate, evidence):
        if self.beat_checks:
            candidate = bind_exchange(candidate, self.timeline, evidence)
        if self.refinements and self.pacing and not self.legacy_quality:
            candidate = trim_visual_overrun(self.sources, self.timeline, candidate, evidence)
            return complete_reaction(self.sources, self.timeline, candidate, evidence)
        return candidate

    def _prefetch(self, pick, current, evidence, directory, chosen):
        """Local operations only. No mutation of model state, checkpoints or winners."""
        candidate = evidence.resolve(pick)
        if not candidate or set(current.events).intersection(candidate.events):
            return None
        if any(set(h["event_ids"]).intersection(candidate.events) for h in chosen):
            return None
        candidate = self._prepare_candidate(candidate, evidence)
        aligned, cut, hold = self._aligned_cut(candidate, False, evidence)
        if (overlaps(cut, current.span)
                or any(overlaps(cut, Span(h["start_ms"], h["end_ms"])) for h in chosen)):
            return None
        started = perf_counter()
        edit = self._pace(cut, candidate, evidence) if self.pacing else Edit((cut,))
        edit = self._finish_edit(edit, hold, evidence)
        probe_seconds = perf_counter()-started
        key = _review_key(candidate, edit)
        if (self.store.checkpoint(self.job.id, f"review/{key}") or {}).get("state") == "ready":
            return None
        if duplicate_event(evidence, candidate.events, edit.spans, chosen):
            return None
        path = directory / f"next-{key}.mp4"
        try:
            self._render_preview(edit, path)
        except Exception:
            with suppress(OSError):
                path.unlink(missing_ok=True)
            raise
        qc = inspect_tail(path) if self.check_previews else None
        media = None
        if callable(self.prefetch_media):
            # Only the foreground can decide whether to submit this clip.
            started = perf_counter()
            try:
                media = self.prefetch_media(path)
                self.queue.stats["media_prepared"] += 1
            except Exception:
                # Keep the verified preview. Normal request preparation retries locally.
                self.queue.stats["media_failures"] += 1
            finally:
                self.queue.stats["media_seconds"] += perf_counter() - started
        return _Preview(key, candidate, aligned, cut, edit, probe_seconds, path, qc, media=media)

    def _screen_pick(self, candidate, evidence, directory, chosen, duplicates, *, optional=False,
                     legacy_pacing=False, prepared=None, exchange=False):
        cuts = [Span(h["start_ms"], h["end_ms"]) for h in chosen]
        previous = None
        trimmed = None
        fallback = False
        render_failed = False
        retry_edit = None
        rejection = None
        rejected_tail_trim = 0
        pick = candidate.pick
        if prepared and prepared.key != _review_key(candidate, prepared.edit):
            prepared = None
        candidate = prepared.candidate if prepared else self._prepare_candidate(candidate, evidence)
        for repair in ((False,) if optional else (False, True)):
            active = trimmed or candidate
            preview = None if repair else prepared
            if not fallback and retry_edit is None:
                if preview:
                    aligned, cut = preview.aligned, preview.cut
                    hold = preview.edit.tail_hold_ms
                else:
                    aligned, cut, hold = self._aligned_cut(active, repair and not trimmed, evidence)
                    if repair and rejection and self.production_checks:
                        focused = focus_repair(*rejection, cut)
                        if focused != cut:
                            if focused.end_ms != cut.end_ms:
                                aligned = Span(focused.start_ms, focused.end_ms + rejected_tail_trim)
                                hold = rejection[1].tail_hold_ms
                            cut = focused
                            self.timings["focused_repairs"] = self.timings.get("focused_repairs", 0) + 1
                        # Never undo a visual trim or freeze to move a music cut.
                        if not hold and not rejected_tail_trim and aligned.end_ms == cut.end_ms:
                            end = self._quieter_end(*rejection, cut, evidence)
                            if end is not None:
                                self.timings.setdefault("bed_repairs", []).append({
                                    "old_ms": rejection[1].spans[0].end_ms,
                                    "proposed_ms": cut.end_ms, "end_ms": end,
                                })
                                aligned = cut = Span(cut.start_ms, end)
                if cut == previous or any(overlaps(cut, prior) for prior in cuts):
                    break
                previous = cut
            edit = preview.edit if preview else retry_edit or Edit((cut,))
            if self.pacing and not repair:
                if preview:
                    elapsed = preview.probe_seconds
                else:
                    started = perf_counter()
                    edit = self._pace(cut, active, evidence, optional=optional, legacy_pacing=legacy_pacing)
                    elapsed = perf_counter()-started
                self.timings["pacing_probe_seconds"] = (
                    self.timings.get("pacing_probe_seconds", 0) + elapsed)
            if edit.restored_ms and any(overlaps(edit.spans[0], prior) for prior in cuts):
                edit = edit.original_start()
                preview = None
            duplicate = duplicate_event(evidence, candidate.events, edit.spans, chosen)
            if duplicate and edit.restored_ms:
                edit = edit.original_start()
                preview = None
                duplicate = duplicate_event(evidence, candidate.events, edit.spans, chosen)
            if duplicate:
                duplicates.append(duplicate)
                break
            # Recalculate audio protection on a continuous fallback. After
            # a local filter failure do not apply the same failed options.
            if not preview and not render_failed and not edit.tail_fade_ms:
                edit = self._finish_edit(edit, hold, evidence)
            if repair and rejection and self.production_checks:
                reason = skip_reason(*rejection, edit, evidence, ends=self.timeline.ends,
                                     continues=lambda point: end_audio.speech_continues(
                                         self.sources, self.timeline, point))
                if reason:
                    stats = self.timings.setdefault("skipped_repairs", {})
                    stats[reason] = stats.get(reason, 0) + 1
                    break
            if candidate.required and not protects_turns(candidate, evidence, edit.spans):
                self.timings["incomplete_exchanges"] = self.timings.get("incomplete_exchanges", 0) + 1
                break
            tracks = self.timeline.pieces(cut)
            complex_edit = (repair or exchange or bool(edit.removals or edit.restored_ms)
                            or len(tracks) > 1 or len(candidate.events) > 1)
            route = getattr(self.model, "review_context", None)
            try:
                with route(complex_edit) if route else nullcontext():
                    tail_check = None
                    if self.check_previews:
                        edit, preview, tail_check = self._check_preview(
                            candidate, edit, directory, evidence, preview, aligned, cut, not render_failed)
                    kwargs = {"prepared": preview} if preview else {}
                    verdict, opening = self.inspect(candidate, edit, directory, evidence, **kwargs)
            except _EditRenderFailed:
                fallback = True
                render_failed = True
                if edit.restored_ms:
                    retry_edit = edit.original_start()
                if self.check_previews and edit.attenuation_db and (edit.tail_hold_ms or edit.tail_fade_ms):
                    retry_edit = replace(retry_edit or Edit((cut,)), attenuation_db=edit.attenuation_db)
                continue
            quote = omitted_quote(candidate, evidence, self.timeline, edit.spans) if self.ground_events else None
            if quote:
                self.timings.setdefault("omitted_quotes", []).append({
                    k: v for k, v in quote.items() if k != "quote"
                })
            if not verdict.accepted:
                rejection = verdict, edit
                rejected_tail_trim = aligned.end_ms - cut.end_ms
                # Keep the exact pictures and dialogue for a music-only repair.
                # This spends the one existing retry and needs its own verdict.
                # The standalone preview already measured both audio windows.
                if (not self.production_checks and not optional and not repair and self.refinements and self.pacing
                        and not self.legacy_quality and not edit.tail_fade_ms
                        and verdict.rejection_reasons == ["abrupt_audio"]):
                    fade = end_audio.repair_fade_ms(self.sources, self.timeline, edit.spans)
                    if fade:
                        retry_edit = replace(edit, tail_fade_ms=fade)
                        continue
                if edit.restored_ms:
                    # Revert just the added dialogue, keeping verified internal gaps.
                    fallback = True
                    retry_edit = edit.original_start()
                    continue
                if edit.removals:
                    # Spend the existing repair attempt on the continuous
                    # version. Never reuse a verdict for different media.
                    fallback = True
                    continue
                if not verdict.matches_event:
                    if not repair and not optional and self.production_checks and self.exchange_repair:
                        retry = recover_exchange(candidate, verdict, edit, evidence, self.timeline)
                        if retry:
                            self.exchanges.append(retry)
                    break
                if verdict.misleading:
                    trimmed = trim_episode_leak(candidate, self.timeline)
                    if not trimmed:
                        break
                continue
            labels = []
            if quote:
                labels.append("关键引文位于相邻集，请核对")
            if self.check_previews and (not tail_check or tail_check["warnings"] or not tail_check["checked"]):
                labels.append("片尾需复看")
            if verdict.requires_backstory or verdict.opening + verdict.conflict + verdict.ending < 8:
                labels.append("建议复看")
            checks = editorial_checks(verdict.title, evidence, candidate, edit.spans, labels, chosen,
                                      beats=verdict.beats, legacy=self.legacy_quality)
            row = dict(**checks, **edit.metadata(), pacing_fallback=fallback,
                        first_episode=self.timeline.pieces(edit.spans[0])[0][0].number,
                        last_episode=tracks[-1][0].number,
                        event_ids=candidate.events, anchor_id=pick.anchor_id,
                        tail_trim_ms=aligned.end_ms-cut.end_ms,
                        opening_check=opening, tail_check=tail_check, review=verdict.model_dump())
            if self.beat_checks and (notice := find_conflict(evidence, row, chosen)):
                if notice["action"] == "skip":
                    duplicates.append(notice)
                    break
                if optional and not exchange:
                    return None
            return row
        return None

    def select(self, evidence, directory):
        try:
            return self._select(evidence, directory)
        finally:
            self.queue.close()
            self.timings["prefetch"] = dict(self.queue.stats)

    def _select(self, evidence, directory):
        count = self.job.highlight_count
        ranking = self.restore("candidates", Ranking)
        if ranking is None:
            options = {"standalone": True} if self.production_checks and len(self.sources) >= 3 else {}
            if options and self.beat_checks:
                options["beats"] = True
            if self.ground_events:
                options["grounded"] = True
            ranking = self.stage("candidates", lambda: evidence.plan(count, self.timeline.ends, self.guarded,
                                                                    **options))
        if self.refinements and not self.legacy_quality:
            ranking, info = prioritize(ranking, evidence, self.timeline)
            if info:
                self.timings["priority"] = info
            elif self.production_checks:
                ranking, info = rank_for_screening(ranking, evidence, self.timeline)
                if info:
                    self.timings["screening_order"] = info
        if self.beat_checks and len(ranking.highlights) >= 6 and len(self.sources) >= 3:
            if self.check_previews:
                ranking, info = prioritize_independent(ranking, evidence, self.timeline)
                if info:
                    self.timings["independent_order"] = info
            if self.ground_events:
                ranking, info = prioritize_grounded(ranking, evidence, self.timeline)
                if info:
                    self.timings["grounded_order"] = info
            ranking, info = defer_conflicts(ranking, evidence)
            if info:
                self.timings["conflict_order"] = info
        if self.beat_checks:
            self.timings["bound_exchanges"] = sum(bool(p.setup_id and p.response_id) for p in ranking.highlights)
        chosen, used, duplicates = [], set(), []
        pending = []
        for position, pick in enumerate(self.proposals(evidence, ranking), 1):
            prepared = self.queue.take()
            candidate = evidence.resolve(pick)
            try:
                if not candidate or used.intersection(candidate.events):
                    continue
                # Never force the lazy backup request or speculate on the last slot.
                if self.queue.enabled and len(chosen)+1 < count and position < len(ranking.highlights):
                    following = ranking.highlights[position]
                    self.queue.offer(lambda p=following, c=candidate, rows=tuple(chosen):
                                     self._prefetch(p, c, evidence, directory, rows))
                row = self._screen_pick(candidate, evidence, directory, chosen, duplicates, prepared=prepared)
                if row:
                    chosen.append(row)
                    used.update(candidate.events)
            except Exception as error:
                self.issues.append(f"候选 {pick.event_id} 复核失败：{_error_text(error)}")
            finally:
                if prepared and prepared.path not in self.previews.values():
                    with suppress(OSError):
                        prepared.path.unlink(missing_ok=True)
            if len(chosen) == count:
                # Do not advance the lazy generator into a paid backup search.
                pending = ranking.highlights[position:]
                break

        # Give untouched nominations first refusal. At most one evidence-bound
        # recut per batch, using the candidate's otherwise unused retry.
        if len(chosen) < count and self.exchanges:
            for candidate in self.exchanges:
                if used.intersection(candidate.events) or any(
                        overlaps(candidate.span, Span(row["start_ms"], row["end_ms"])) for row in chosen):
                    continue
                log = self.timings["exchange_repair"] = dict(events=candidate.events, accepted=False)
                try:
                    row = self._screen_pick(candidate, evidence, directory, chosen, duplicates,
                                            optional=True, exchange=True)
                    if row:
                        chosen.append(row)
                        log["accepted"] = True
                except Exception as error:
                    self.issues.append(f"补全对话后复核失败：{_error_text(error)}")
                break

        def preview(candidate, winners):
            return self._screen_pick(candidate, evidence, directory, winners, duplicates, optional=True)

        winners = order_highlights(chosen)
        started = perf_counter()
        def pressure():
            # Only discretionary work may be shed, never the requested count.
            usage = self.usage.snapshot()["review"]
            if usage["rate_limits"]:
                return "选片时复核遇到限流，已停止后续增审。"
            if usage["timeouts"] >= 2:
                return "选片时复核累计超时两次，已停止后续增审。"
            return None

        contenders = improve(evidence, self.timeline, pending, winners, self.extra_reviews, preview,
                             stop_reason=pressure, same_episode_only=self.check_previews)
        self.timings["extra_review_seconds"] = perf_counter() - started
        if self.beat_checks:
            for i, row in enumerate(winners):
                notice = find_conflict(evidence, row, winners[:i])
                if notice:
                    self.timings.setdefault("related_conflicts", []).append(notice)
                    row["labels"].append("相邻片段涉及同一冲突，建议择一")
        recovery = self.timings.get("recovery")
        if recovery:
            for stage in ("window_reserves", "reserves"):
                ids = set(recovery.get(stage, []))
                recovery[stage + "_accepted"] = [h["event_ids"][0] for h in winners if h["event_ids"][0] in ids]
        reason = (ranking.shortage_reason if not recovery else "") or "通过完整性复核的独立事件不足。"
        return {"highlights": winners, "shortage_reason": reason if len(chosen) < count else "",
                "issues": self.issues.copy(), "duplicate_events": duplicates, "contenders": contenders}

    def _publish_one(self, variant, rank, item, multiple):
        """Each rank has its own paths and checkpoint. Return whether it was reused."""
        cut = Span(item["start_ms"], item["end_ms"])
        spans = tuple(Span(**s) for s in item.get("spans", [])) or (cut,)
        name = f"export/{rank}/{variant}"
        path = self.job.workdir / f"{rank}-{variant}.mp4"
        extra = {"cut": [cut.start_ms, cut.end_ms]}
        options = {k: item[k] for k in ("attenuation_db", "tail_fade_ms", "tail_hold_ms") if item.get(k)}
        extra.update(options)
        if len(spans) > 1:
            extra["spans"] = item["spans"]

        if self.cached(name, extra) and self.store.ready_output(self.job.id, variant, rank):
            return True
        previous = self.store.checkpoint(self.job.id, name) or {}

        def write():
            preview = self.previews.get((spans, tuple(sorted(options.items()))))
            if variant == "highlight" and preview and preview.exists():
                preview.replace(path)
            else:
                self.render_spans(spans, path, variant, **options)
            if getattr(self.job, "folder", None):
                return self.store.deliver(self.job, path, item, rank, variant,
                                          multiple, previous.get("path"))
            return path

        self.stage(name, write, published_file, extra)
        return False

    def publish(self, results):
        started = perf_counter()
        highlights = results["highlights"]
        multiple = len(highlights) > 1
        parallel = multiple and os.getenv("CLIPPER_EXPORT_WORKERS", "2") == "2"
        exports = self.timings["exports"] = {}
        # Finish all independent highlights before starting any full-episode encode.
        for variant in sorted(self.job.variants):
            begin = perf_counter()
            workers = 2 if variant == "prefixed" and parallel else 1
            stats = exports[variant] = dict(ready=0, reused=0, failed=0, workers=workers)

            def publish_rank(pair):
                rank, item = pair
                try:
                    return self._publish_one(variant, rank, item, multiple), None
                except Exception as error:
                    return False, f"第 {rank} 条 {variant}：{_error_text(error)}"

            # Only the coordinator updates counters and issues, in rank order.
            executor = ThreadPoolExecutor(workers, thread_name_prefix="export") if workers > 1 else nullcontext()
            with executor as pool:
                dispatch = pool.map if pool else map
                for reused, error in dispatch(publish_rank, enumerate(highlights, 1)):
                    if error:
                        stats["failed"] += 1
                        self.issues.append(error)
                    else:
                        stats["ready"] += 1
                        stats["reused"] += int(reused)
            finish = perf_counter()
            stats.update(seconds=finish-begin, finished_after_publish_start=finish-started)
        return sum(stats["ready"] for stats in exports.values())

    def _missing(self, check):
        return any(not self.store.ready_output(self.job.id, variant, rank)
                   for rank in range(1, len(check.highlights) + 1) for variant in self.job.variants)

    def _decision(self):
        current = self.restore("decision", Decision)
        if current:
            return current
        # A missing accepted output can be restored using its original cut even
        # after an editor upgrade. Require identical sources, layout and story.
        previous = self.store.checkpoint(self.job.id, "decision") or {}
        # These options affect selection only, never how we restore saved cuts.
        old = {k: v for k, v in previous.get("context", {}).items()
               if k not in ("contenders", "opening_revision", "quality_revision", "preview_revision",
                            "exchange_repair", "audio_review_revision", "bed_repair_revision",
                            "music_release_revision")}
        expected = {**self.context, "editor": old.get("editor")}
        if "editorial" not in old:
            expected.pop("editorial", None)
        if old.get("editor") in (3, 4, 5, 6) and old.get("evidence") == self.original_evidence:
            expected["evidence"] = self.original_evidence
        if old.get("editor") in (4, 5, 6):
            expected["review_model"] = getattr(self.model, "review_model", self.context["model"])
        if (old.get("editor") not in (3, 4, 5, 6) or old != expected
                or previous.get("state") != "ready"):
            return None
        try:
            check = Decision.model_validate(previous.get("data"))
        except ValidationError:
            return None
        if self._missing(check):
            self.context = old
            if old.get("evidence") == self.original_evidence:
                self.timings["dialogue_repairs"] = []
            return check
        return None

    def run(self):
        started = perf_counter()
        evidence = self.analyze()
        selection_start = perf_counter()
        self.timings["analysis_wall_seconds"] = selection_start - started
        with TemporaryDirectory(dir=self.job.workdir) as temp:
            check = self._decision()
            # Restore accepted files first. A separate failed candidate should
            # not force paid re-screening or change ranks during file recovery.
            if check and (not check.issues or self._missing(check)):
                results = check.model_dump()
                self.issues.extend(issue for issue in check.issues if issue not in self.issues)
            else:
                if not check:
                    self.store.clear_ranked_outputs(self.job.id)
                results = self.select(evidence, Path(temp))
                # Cached decisions have explicit defaults. Fresh edits omit
                # zero options. Compare normalized values before clearing MP4s.
                if check and check.highlights != [Selected.model_validate(h) for h in results["highlights"]]:
                    self.store.clear_ranked_outputs(self.job.id)
                self.stage("decision", lambda: results, lambda r: {"state": "ready", "data": r})
            publish_start = perf_counter()
            self.timings["selection_wall_seconds"] = publish_start - selection_start
            ready = self.publish(results)
        finished = perf_counter()
        self.timings.update(publish_wall_seconds=finished - publish_start, wall_seconds=finished - started)
        winners = results["highlights"]
        if results.get("contenders"):
            self.timings["contenders"] = results["contenders"]
        self.timings.update(duplicate_events_skipped=len(results.get("duplicate_events", [])),
                            titles_adjusted=sum(bool((h.get("title_check") or {}).get("changed")) for h in winners),
                            titles_flagged=sum(bool((h.get("title_check") or {}).get("needs_review")) for h in winners))
        self.timings.update(pacing_removed_ms=sum(h.get("pacing_removed_ms", 0) for h in winners),
                            guarded_tails=sum(bool(h.get("tail_hold_ms")) for h in winners),
                            audio_fades=sum(bool(h.get("tail_fade_ms")) for h in winners),
                            music_releases=sum(h.get("tail_fade_ms", 0) in BED_RELEASES_MS for h in winners),
                            gain_reductions=sum(bool(h.get("attenuation_db")) for h in winners),
                            restored_ms=sum(h.get("restored_ms", 0) for h in winners),
                            pacing_fallbacks=sum(bool(h.get("pacing_fallback")) for h in winners),
                            jump_cuts=sum(max(0, len(h.get("spans", []))-1) for h in winners))
        for reason in ("previous_scene", "setup"):
            self.timings[reason + "_trims"] = sum(
                g["reason"] == reason for h in winners for g in h.get("omissions", []))
        errors = self.issues.copy()
        if results["shortage_reason"]:
            errors.append(f"期望 {self.job.highlight_count} 条，实际 {len(results['highlights'])} 条。"
                          + results["shortage_reason"])
        state = "completed" if not errors else "partial" if ready else "failed"
        self.finish(state, " ".join(errors) or None, retryable=bool(self.issues))

    def finish(self, state, error, *, retryable):
        self.timings["model_usage"] = self.usage.snapshot()
        estimate = getattr(self.model, "estimate_cost", None)
        if callable(estimate):
            cost = estimate(self.timings["model_usage"])
            if cost:
                self.timings["model_cost"] = cost
        transfer = getattr(self.model, "transfer", None)
        self.store.record(self.job.id, "result", {"state": state, "error": error,
                          "retryable": retryable, "timings": self.timings,
                          "transfer": transfer.snapshot() if hasattr(transfer, "snapshot") else {}})


def run_batch(job, store, model):
    if hasattr(model, "begin_batch"):
        model.begin_batch()
    batch = Batch(job, store, model)
    started = perf_counter()
    try:
        batch.run()
    except Exception as error:
        # Failed rankings can consume requests too. Keep their counters with
        # the terminal state, just like a partial export or a normal run.
        batch.timings["wall_seconds"] = perf_counter() - started
        batch.finish("failed", _error_text(error), retryable=True)
