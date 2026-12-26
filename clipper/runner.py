"""Run one claimed episode and resume it from verified stage checkpoints."""

import json
import logging
import math
from contextlib import contextmanager
from contextvars import ContextVar
from email.utils import parsedate_to_datetime
from pathlib import Path
from random import uniform
from subprocess import TimeoutExpired
from time import perf_counter, sleep, time
from uuid import uuid4

import httpx
from pydantic import ValidationError

from .editor import Decision, select_highlight
from .media import export
from .model import Model
from .narrative import InvalidStoryEvidence, Narrative, Story, analyze
from .store import EpisodeJob, Store

_ATTEMPTS = 3
_LOG = logging.getLogger(__name__)
_STAGE_RETRIES = ContextVar("stage_retries", default=None)
_STORY_FEEDBACK = ContextVar("story_feedback", default="")


class _RequestFailed(Exception):
    """A model request has exhausted its own retry budget."""


def _transient(error: Exception) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        return status in {408, 429} or 500 <= status < 600
    return isinstance(error, (TimeoutError, TimeoutExpired, httpx.TransportError, ValidationError,
                              json.JSONDecodeError, InvalidStoryEvidence))


def _error_text(error: Exception) -> str:
    if isinstance(error, httpx.TimeoutException):
        return f"模型请求超时（{type(error).__name__}）"
    if isinstance(error, httpx.HTTPStatusError):
        if error.response.status_code == 400:
            try:
                payload = error.response.json()
            except ValueError:
                payload = None
            if isinstance(payload, dict):
                details = payload.get("error", payload)
                if isinstance(details, dict) and details.get("code") == "data_inspection_failed":
                    return "模型服务的内容审核拒绝了该输入视频（data_inspection_failed）"
        return f"Model service returned HTTP {error.response.status_code}"
    if isinstance(error, ValidationError):
        return "Model reply did not match the expected schema"
    return str(error) or type(error).__name__


@contextmanager
def _retry_budget():
    # A malformed reply can trigger a request retry followed by a stage-level
    # evidence error. Both draw from this same per-stage, per-thread allowance.
    token = _STAGE_RETRIES.set(0)
    feedback = _STORY_FEEDBACK.set("")
    try:
        yield
    finally:
        _STORY_FEEDBACK.reset(feedback)
        _STAGE_RETRIES.reset(token)


def _retry_after(response: httpx.Response) -> float:
    value = response.headers.get("Retry-After")
    if not value:
        return 0
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = parsedate_to_datetime(value).timestamp() - time()
        except (TypeError, ValueError, OverflowError, OSError):
            return 0
    return min(60, max(0, seconds)) if math.isfinite(seconds) else 0


def _retry(model, operation, error, attempt):
    spent = _STAGE_RETRIES.get()
    index = attempt if spent is None else spent
    if index >= _ATTEMPTS - 1 or not _transient(error):
        return False
    if spent is not None:
        _STAGE_RETRIES.set(index + 1)
    delay = 0
    reason = type(error).__name__
    if isinstance(error, (httpx.NetworkError, httpx.RemoteProtocolError)):
        transfer = getattr(model, "transfer", None)
        if transfer:
            transfer.disconnected()
    if isinstance(error, (httpx.TransportError, httpx.HTTPStatusError, TimeoutError)):
        delay = 2**index + uniform(0, .5)
        if isinstance(error, httpx.HTTPStatusError):
            reason = f"HTTP {error.response.status_code}"
            delay = max(delay, _retry_after(error.response))
    _LOG.warning("Retrying %s after %s (retry %s/%s, %.2fs wait)",
                 operation, reason, index + 1, _ATTEMPTS - 1, delay)
    if hasattr(model, "record_retry"):
        model.record_retry(delay)
    if delay:
        sleep(delay)
    return True


def _story_feedback(previous, error):
    """Use only trusted instructions. Never replay model text or validation messages."""
    if isinstance(error, InvalidStoryEvidence):
        hint = ("Recheck all scene and dialogue spans in window milliseconds: "
                "0 <= start_ms < end_ms <= window duration. Use unique character IDs and unique scene IDs.")
    elif isinstance(error, json.JSONDecodeError):
        hint = ("Output one complete JSON object only, with double-quoted keys and escaped dialogue. "
                "Keep descriptions concise so all arrays and the object close correctly.")
    else:
        issues = error.errors(include_input=False, include_context=False, include_url=False)
        location = issues[0]["loc"] if issues else ()
        field = location[-1] if location else None
        if field in ("span", "start_ms", "end_ms"):
            hint = "Every span must be an object with both start_ms and end_ms as integer milliseconds."
        elif field in ("characters", "dialogue", "scenes"):
            hint = f"Include {field} as a JSON array of objects, even when there are no entries."
        elif field in ("id", "description", "text", "speaker", "event", "evidence"):
            hint = f"Check every required {field} field. Each must be a non-empty JSON string."
        else:
            hint = "Return one complete valid JSON object with all required fields and properly escaped strings."
    result = previous if hint in previous else previous + "\n" + hint
    # A later evidence failure can retry the entire stage on the same window.
    # Standalone requests keep their corrections local to ask().
    if _STAGE_RETRIES.get() is not None:
        _STORY_FEEDBACK.set(result)
    return result


class _RetryingModel:
    def __init__(self, model: Model):
        self.model = model

    def ask(self, prompt, media, schema):
        feedback = _STORY_FEEDBACK.get() if schema is Story else ""
        for attempt in range(_ATTEMPTS):
            try:
                return self.model.ask(prompt + feedback if feedback else prompt, media, schema)
            except Exception as error:
                if not _transient(error):
                    raise
                if not _retry(self.model, schema.__name__, error, attempt):
                    raise _RequestFailed(_error_text(error)) from error
                if schema is Story and isinstance(error, (ValidationError, InvalidStoryEvidence,
                                                          json.JSONDecodeError)):
                    feedback = _story_feedback(feedback, error)


def _usage(model: Model) -> dict[str, int]:
    return dict(getattr(model, "usage", {}))


@_retry_budget()
def _run_stage(store, job, stage, model, context, action, serialize, *, usage_sink=None):
    previous = store.checkpoint(job.id, stage) or {}
    if previous.get("context") != context:
        previous = {}
    elapsed = previous.get("elapsed_seconds", 0)
    usage = previous.get("usage", {})
    attempts = previous.get("attempts", 0)
    actual_model = getattr(model, "review_model", context["model"]) if stage.startswith("review/") else context["model"]
    metadata = {"context": context, "model": actual_model, "source": str(job.source)}
    store.record(job.id, stage, {
        **metadata, "state": "running", "elapsed_seconds": elapsed, "attempts": attempts,
        "usage": usage,
    })
    for attempt in range(_ATTEMPTS):
        before = _usage(model)
        started = perf_counter()
        error = None
        try:
            result = action()
            payload = serialize(result)
        except Exception as exc:
            error = exc
            payload = {"state": "failed", "error": _error_text(exc)}
            retry = _retry(model, stage, exc, attempt)
            if retry and isinstance(exc, InvalidStoryEvidence):
                _story_feedback(_STORY_FEEDBACK.get(), exc)
        elapsed += perf_counter() - started
        attempts += 1
        increments = {}
        for key, count in _usage(model).items():
            delta = count - before.get(key, 0)
            if delta > 0:
                usage[key] = usage.get(key, 0) + delta
                increments[key] = delta
        if usage_sink is not None:
            usage_sink(stage, increments)
        store.record(job.id, stage, {
            **payload, **metadata,
            "elapsed_seconds": elapsed, "attempts": attempts, "usage": usage,
        })
        if error is None:
            return result
        if not retry:
            raise error


def _restore(checkpoint, context, schema):
    if (
        not checkpoint or checkpoint.get("state") != "ready"
        or checkpoint.get("context") != context
        or not isinstance(checkpoint.get("revision"), str)
    ):
        return None
    try:
        value = schema.model_validate(checkpoint.get("data"))
    except ValidationError:
        return None
    if isinstance(value, Narrative):
        if value.duration_ms <= 0 or not value.scenes or not value.shots:
            return None
        spans = [*value.shots, *(item.span for item in [*value.scenes, *value.dialogue])]
        speakers = {item.id for item in value.characters}
        scenes = {item.id for item in value.scenes}
        if (
            len(speakers) != len(value.characters) or len(scenes) != len(value.scenes)
            or any(line.speaker not in speakers for line in value.dialogue)
            or any(not 0 <= span.start_ms < span.end_ms <= value.duration_ms for span in spans)
        ):
            return None
    elif not value.spans or any(
        not 0 <= span.start_ms < span.end_ms <= context["duration_ms"] for span in value.spans
    ) or any(a.end_ms > b.start_ms for a, b in zip(value.spans, value.spans[1:])):
        return None
    return value


def run_episode(job: EpisodeJob, store: Store, model: Model) -> None:
    """Publish each selected variant independently and record the episode result."""
    guarded_model = _RetryingModel(model)
    errors = []
    ready = 0

    def retract_stale_exports(context=None):
        for variant in sorted(job.variants):
            stage = f"export/{variant}"
            checkpoint = store.checkpoint(job.id, stage) or {}
            if checkpoint.get("state") == "ready" and (
                context is None or checkpoint.get("context") != context
            ):
                store.record(job.id, stage, {
                    **checkpoint, "state": "failed", "error": "Output dependencies have changed",
                })

    def load_or_run(stage, context, schema, action):
        checkpoint = store.checkpoint(job.id, stage)
        value = _restore(checkpoint, context, schema)
        if value is None:
            retract_stale_exports()

            def serialize(result):
                payload = {"state": "ready", "revision": uuid4().hex, "context": context,
                           "data": result.model_dump(mode="json")}
                if isinstance(result, Decision):
                    payload["labels"] = result.labels
                if _restore(payload, context, schema) is None:
                    raise ValueError(f"{stage} produced invalid spans or missing evidence")
                return payload

            _run_stage(store, job, stage, model, context, action, serialize)
            checkpoint = store.checkpoint(job.id, stage)
            value = _restore(checkpoint, context, schema)
        return value, checkpoint["revision"]

    try:
        info = job.source.stat()
        context = {
            "source_fingerprint": [
                info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
            ],
            "model": getattr(model, "model", f"{type(model).__module__}.{type(model).__qualname__}"),
        }
        narrative, revision = load_or_run(
            "narrative", context, Narrative, lambda: analyze(job.source, guarded_model),
        )
        context = {**context, "narrative_revision": revision, "duration_ms": narrative.duration_ms}
        decision, revision = load_or_run(
            "decision", context, Decision,
            lambda: select_highlight(job.source, narrative, guarded_model, job.workdir),
        )
    except Exception as error:
        retract_stale_exports()
        store.record(job.id, "result", {"state": "failed", "error": _error_text(error)})
        return

    context = {**context, "decision_revision": revision}
    retract_stale_exports(context)
    for variant in sorted(job.variants):
        stage = f"export/{variant}"
        checkpoint = store.checkpoint(job.id, stage) or {}
        if checkpoint.get("context") == context and store.ready_output(job.id, variant) is not None:
            ready += 1
            continue
        output = job.workdir / f"{variant}.mp4"
        try:
            _run_stage(
                store, job, stage, model, context,
                lambda: export(job.source, decision.spans, variant, output),
                lambda path: {"state": "ready", "path": str(Path(path))},
            )
            ready += 1
        except Exception as error:
            errors.append(f"{variant}: {_error_text(error)}")
    state = "completed" if not errors else "partial" if ready else "failed"
    store.record(job.id, "result", {"state": state, "error": "; ".join(errors) or None})
