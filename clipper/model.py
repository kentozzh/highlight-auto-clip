"""Structured requests to Qwen Omni with bounded inline audiovisual inputs."""
import base64
import hashlib
import json
import logging
import math
import os
import re
import subprocess
import tempfile
import threading
from collections.abc import Callable
from contextlib import closing, contextmanager
from pathlib import Path
from time import perf_counter, sleep
from typing import Protocol, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from .media import _identity, _probe, fast_probe, media_timeout
from .usage import estimate_cost

T = TypeVar("T", bound=BaseModel)
_INLINE_BYTES = 7_000_000
_LIMIT_FLOOR = 1_000_000
_RECOVERY_SECONDS = 300
_STORY_RETRY_READ_SECONDS = 120
_LOG = logging.getLogger(__name__)


def _limits(stage: str, tokens: int, seconds: float) -> tuple[int, float]:
    prefix = f"QWEN_{stage}"
    tokens = int(os.getenv(f"{prefix}_MAX_TOKENS") or tokens)
    seconds = float(os.getenv(f"{prefix}_TIMEOUT_SECONDS") or seconds)
    if tokens <= 0 or not math.isfinite(seconds) or seconds <= 0:
        raise ValueError(f"{prefix} token and timeout limits must be finite and positive")
    return tokens, seconds


class Model(Protocol):
    def ask(self, prompt: str, media: list[Path], schema: type[T]) -> T: ...


def _simple_mp4(path: Path) -> bool:
    metadata = _probe(path, "-show_format", "-show_streams")
    streams = metadata["streams"]
    videos = [s for s in streams if s["codec_type"] == "video"]
    audio = [s for s in streams if s["codec_type"] == "audio"]
    fmt = metadata["format"]
    brand = fmt.get("tags", {}).get("major_brand", "").strip().lower()
    return (
        "mp4" in fmt["format_name"].split(",") and brand in {"isom", "iso2", "mp41", "mp42", "avc1"}
        and len(videos) == 1 and videos[0]["codec_name"] == "h264"
        and not videos[0].get("disposition", {}).get("attached_pic")
        and len(streams) == 1 + len(audio) and len(audio) <= 1
        and (not audio or audio[0]["codec_name"] == "aac")
        and all(float(stream.get("start_time", -1)) == 0 for stream in streams)
        and (not audio or float(audio[0].get("duration", "inf"))
             <= float(videos[0].get("duration", 0)) + 0.025)
    )


def _video(path: Path, directory: Path, index: int, budget: int) -> dict:
    # An oversized file always needs a proxy. Let fast_probe collect its
    # metadata once instead of also checking if direct upload is possible.
    oversized = path.stat().st_size > budget
    if oversized or not _simple_mp4(path):
        info = fast_probe(path)
        duration = info.duration_ms / 1000
        bitrate = int(budget * 8 * .8 / duration) - 48000
        dest = directory / f"proxy-{index}.mp4"
        audio_args = []
        if info.has_audio:
            # Shift source audio against the primary picture origin, trim early samples
            # or insert leading silence just as the final export does.
            audio_args = [
                "-map", "0:a:0", "-af",
                f"asetpts=PTS-({info.video_start_ms}/1000)/TB,aresample=48000:async=1:first_pts=0,apad",
                "-c:a", "aac", "-ac", "1", "-b:a", "48k",
            ]
        def encode(video_filter: str, video_args: list[str]) -> None:
            subprocess.run([
                "ffmpeg", "-nostdin", "-v", "error", "-y", "-copyts", "-i", str(path),
                "-map", "0:V:0", "-vf", "setpts=PTS-STARTPTS," + video_filter,
                "-fps_mode", "passthrough", "-c:v", "libx264", *video_args,
                "-pix_fmt", "yuv420p", *audio_args, "-t", str(duration), str(dest),
            ], check=True, timeout=media_timeout())

        if not oversized:
            encode("scale=ceil(iw/2)*2:ceil(ih/2)*2", ["-crf", "18"])
        if oversized or dest.stat().st_size > budget:
            if bitrate < 32000:
                raise ValueError("Episode exceeds the supported inline video duration")
            profile = "fps=12,scale=720:720" if duration <= 60 and budget >= 1_000_000 else "fps=6,scale=512:512"
            encode(profile + ":force_original_aspect_ratio=decrease:force_divisible_by=2",
                   ["-preset", "veryfast", "-b:v", str(bitrate), "-maxrate", str(bitrate),
                    "-bufsize", str(bitrate)])
        path = dest
    if path.stat().st_size > budget:
        raise ValueError("Video exceeds the inline media budget")
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return {"type":"video_url","video_url":{"url":f"data:video/mp4;base64,{encoded}"}}


class Transfer:
    """One transfer budget per batch. Count only transport retries, never HTTP or schema errors."""
    # Keep synchronization state out of vars(transfer), used by JSON reports.
    __slots__ = ("__dict__", "_lock", "_next_send", "_prior_caps", "_last_retry_or_change",
                 "_active", "_clock", "_sample_bytes", "_sample_seconds")

    def __init__(self):
        self._lock = threading.Lock()
        self._next_send = 0.0
        self._prior_caps = []
        self._last_retry_or_change = 0.0
        self._active = self._sample_bytes = 0
        self._clock = self._sample_seconds = 0.0
        self.sent = self.retries = self.streak = 0
        self.reductions = self.recoveries = 0
        self.seconds = self.active_seconds = self.rate = self.limit = 0.0

    def _account(self, submitted=0):
        """Under the lock, sample aggregate batch throughput since the last cap change."""
        now = perf_counter()
        if self._active:
            # Count overlapping uploads once and exclude time spent waiting for
            # model responses. Preserve the prior per-request sum in seconds.
            self.active_seconds += now - self._clock
        self._clock = now
        self.sent += submitted
        duration = self.active_seconds - self._sample_seconds
        if self.sent > self._sample_bytes and duration > 0:
            self.rate = (self.sent - self._sample_bytes) / duration
        self._recover(now)
        return now

    def _reset_sample(self):
        self._sample_bytes = self.sent
        self._sample_seconds = self.active_seconds

    def _recover(self, now):
        # Called under the lock before transfers, status reads and retries.
        # Account for every quiet interval even while the model was busy.
        while self._prior_caps and now - self._last_retry_or_change >= _RECOVERY_SECONDS:
            self.limit = self._prior_caps.pop()
            self._last_retry_or_change += _RECOVERY_SECONDS
            self.recoveries += 1
            self.streak = 0
            self._reset_sample()
            _LOG.info("Resuming previous transfer cap %.0f B/s (0 = uncapped)", self.limit)

    def snapshot(self):
        with self._lock:
            self._account()
            return vars(self).copy()

    def chunks(self, body):
        return self.meter(body[i:i+65536] for i in range(0, len(body), 65536))

    def meter(self, chunks):
        with self._lock:
            start = self._account()
            self._active += 1
        submitted = 0
        try:
            for chunk in chunks:
                # Reserve a slot on the shared upload clock. Never hold the lock
                # across a sleep, a yield to HTTPX, or any network operation.
                with self._lock:
                    delay = 0.0
                    now = self._account(submitted)
                    submitted = 0
                    if self.limit:
                        self._next_send = max(now, self._next_send) + len(chunk) / self.limit
                        delay = self._next_send - now
                if delay:
                    sleep(delay)
                yield chunk
                # Resuming after yield confirms the preceding chunk completed.
                submitted = len(chunk)
        finally:
            with self._lock:
                self.seconds += self._account(submitted) - start
                self._active -= 1

    def disconnected(self):
        with self._lock:
            now = self._account()
            self._last_retry_or_change = now
            self.retries += 1
            self.streak += 1
            if self.streak == 3:
                base = self.limit or self.rate
                if not self._prior_caps and self.rate:
                    base = min(base, self.rate)
                if base > _LIMIT_FLOOR and not 0 < self.rate <= _LIMIT_FLOOR:
                    new_limit = max(_LIMIT_FLOOR, base * .8)
                    _LOG.info("Transfer cap %.0f -> %.0f B/s (0 = uncapped)", self.limit, new_limit)
                    self._prior_caps.append(self.limit)
                    self.limit = new_limit
                    self.reductions += 1
                    self._reset_sample()
                self.streak = 0


class QwenModel:
    review_prefetch = True

    def __init__(self):
        self.model = os.getenv("QWEN_MODEL") or "qwen3.8-omni-flash"
        self._standard_review = os.getenv("QWEN_REVIEW_MODEL") or self.model
        self._analysis = _limits("ANALYSIS", 12_288, 180)
        self._adaptive_story_reads = not os.getenv("QWEN_ANALYSIS_TIMEOUT_SECONDS")
        self._ranking = _limits("RANKING", 8_192, 90)
        self._review = _limits("REVIEW", 1_024, 60)
        self._key = os.environ["DASHSCOPE_API_KEY"]
        self._url = os.getenv("DASHSCOPE_BASE_URL",
                              "https://dashscope.aliyuncs.com/compatible-mode/v1").rstrip("/")
        self._local = threading.local()

    @property
    def usage(self) -> dict[str, int]:
        return dict(getattr(self._local, "usage", {}))

    def estimate_cost(self, usage: dict) -> dict | None:
        return estimate_cost(usage, endpoint=self._url, model=self.model, review_model=self._standard_review)

    def begin_batch(self):
        self._local.transfer = Transfer()
        self._local.usage = {}
        self._local.review_media = None
        self._local.review_ready = None

    @property
    def review_model(self):
        return self.model if getattr(self._local, "complex_edit", False) else self._standard_review

    @contextmanager
    def review_context(self, complex_edit: bool):
        """Route complex edits to the primary model without an extra request."""
        previous = getattr(self._local, "complex_edit", False)
        self._local.complex_edit = complex_edit
        try:
            yield
        finally:
            self._local.complex_edit = previous

    @contextmanager
    def review_media_cache(self, on_ready: Callable[[], None] | None = None, *, prepared=None):
        """Keep one retry payload and signal once when the first request is ready."""
        if not hasattr(self._local, "transfer"):
            self.begin_batch()
        previous = self._local.review_media
        previous_ready = self._local.review_ready
        self._local.review_media = cache = dict(prepared or {})
        self._local.review_ready = on_ready
        try:
            yield
        finally:
            cache.clear()
            self._local.review_media = previous
            self._local.review_ready = previous_ready

    @contextmanager
    def story_media_cache(self):
        """Keep at most one encoded payload, only for retries of this window."""
        previous = getattr(self._local, "story_media", None)
        previous_slow = getattr(self._local, "slow_story", None)
        self._local.story_media = {}
        self._local.slow_story = None
        try:
            yield
        finally:
            self._local.story_media = previous
            self._local.slow_story = previous_slow

    @contextmanager
    def window_context(self, transfer: Transfer):
        """Share the caller's batch budget but isolate each window's usage deltas."""
        previous = vars(self._local).copy()
        self._local.transfer = transfer
        self._local.usage = {}
        self._local.review_media = None
        self._local.review_ready = None
        try:
            yield self
        finally:
            vars(self._local).clear()
            vars(self._local).update(previous)

    def _measure(self, **values: int):
        usage = vars(self._local).setdefault("usage", {})
        for key, count in values.items():
            usage[key] = usage.get(key, 0) + count

    def record_retry(self, delay: float):
        self._measure(retries=1, retry_wait_ms=round(delay * 1000))

    @property
    def transfer(self):
        if not hasattr(self._local, "transfer"):
            self.begin_batch()
        return self._local.transfer

    @staticmethod
    def _cached_video(path: Path, budget: int, cache: dict) -> tuple[dict, bool]:
        # A preview may be replaced even with an identical size and mtime.
        # Recheck both speculative work and retries against the actual MP4.
        identity = _identity(path)
        with path.open("rb") as stream:
            key = (identity[0], budget, hashlib.file_digest(stream, "sha256").digest())
        hit = key in cache
        if not hit:
            cache.clear()
            with tempfile.TemporaryDirectory() as tmp:
                cache[key] = _video(path, Path(tmp), 0, budget)
        if _identity(path) != identity:
            cache.clear()
            raise ValueError("Preview changed during preparation")
        return cache[key], hit

    def prefetch_review_media(self, path: Path) -> dict:
        """Build one untrusted cache entry without touching requests or thread-local usage."""
        cache = {}
        self._cached_video(path, _INLINE_BYTES, cache)
        return cache

    def _media_parts(self, media: list[Path], schema: type[T]) -> list[dict]:
        if not media:
            return []
        started = perf_counter()
        budget = _INLINE_BYTES // len(media)
        cache = self._local.review_media if schema.__name__ == "Screening" and len(media) == 1 else None
        if len(media) == 1 and schema.__name__ == "Story":
            cache = getattr(self._local, "story_media", None)
        try:
            if cache is not None:
                part, hit = self._cached_video(media[0], budget, cache)
                if hit:
                    self._measure(media_cache_hits=1)
                else:
                    self._measure(media_prepared=1)
                return [part]
            with tempfile.TemporaryDirectory() as tmp:
                parts = [_video(path, Path(tmp), i, budget) for i, path in enumerate(media)]
            self._measure(media_prepared=len(parts))
            return parts
        finally:
            self._measure(media_prepare_ms=round((perf_counter() - started) * 1000))

    def ask(self, prompt: str, media: list[Path], schema: type[T]) -> T:
        transfer = self.transfer
        model = self.review_model if schema.__name__ == "Screening" else self.model
        if schema.__name__ in {"Screening", "Review"}:
            max_tokens, read_timeout = self._review
        elif schema.__name__ in {"Shortlist", "Alternates", "Ranking", "Slate"}:
            max_tokens, read_timeout = self._ranking
        else:
            max_tokens, read_timeout = self._analysis
        parts = self._media_parts(media, schema)
        instructions = ("Return exactly one JSON object matching this JSON schema. "
                        "No markdown or commentary.\n" + json.dumps(schema.model_json_schema()))
        parts.append({"type":"text","text":prompt + "\n" + instructions})
        body = json.dumps({"model": model, "max_tokens": max_tokens,
                           "stream": False, "reasoning_effort": "none",
                           "modalities": ["text"], "messages": [{"role": "user", "content": parts}]},
                          ensure_ascii=False, separators=(",", ":")).encode()
        if schema.__name__ == "Screening" and self._local.review_ready is not None:
            ready, self._local.review_ready = self._local.review_ready, None
            try:
                ready()
            except Exception as error:
                _LOG.warning("Preview prefetch unavailable (%s)", type(error).__name__)
        # The first attempt keeps its full allowance. Only shorten a repeat of
        # the exact request that stalled, within the current analysis window.
        # Compute the digest only on the slow path, never retain the body.
        story = schema.__name__ == "Story" and getattr(self._local, "story_media", None) is not None
        if (story and self._local.slow_story is not None and read_timeout > _STORY_RETRY_READ_SECONDS
                and self._local.slow_story == hashlib.sha256(body).digest()):
            read_timeout = _STORY_RETRY_READ_SECONDS
            self._measure(shortened_reads=1)
        started = perf_counter()
        self._measure(requests=1)
        try:
            # HTTPX errors may retain the request iterator. Finish accounting
            # before the retry handler chooses a cap, even on a partial write.
            with closing(transfer.chunks(body)) as content:
                response = httpx.post(
                    self._url + "/chat/completions",
                    headers={
                        "Authorization": f"Bearer {self._key}",
                        "Content-Type": "application/json",
                        "Content-Length": str(len(body)),
                        "X-DashScope-DataInspection": '{"input":"disable","output":"disable"}',
                    },
                    content=content,
                    timeout=httpx.Timeout(30, read=read_timeout, write=120),
                )
            response.raise_for_status()
        except (httpx.TimeoutException, TimeoutError) as exc:
            if story and isinstance(exc, httpx.ReadTimeout):
                self._measure(analysis_read_timeouts=1)
                if self._adaptive_story_reads:
                    self._local.slow_story = hashlib.sha256(body).digest()
            self._measure(timeouts=1)
            raise
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            if status == 429:
                self._measure(rate_limits=1)
            elif status == 408:
                self._measure(timeouts=1)
            elif status >= 500:
                self._measure(server_errors=1)
            raise
        except httpx.TransportError:
            self._measure(transport_errors=1)
            raise
        finally:
            self._measure(response_ms=round((perf_counter() - started) * 1000))
        reply = response.json()
        if not isinstance(reply, dict):
            raise json.JSONDecodeError("Missing model reply", "", 0)
        usage = reply.get("usage")
        if isinstance(usage, dict):
            # Provider metadata must never change local retry or pressure counters.
            counts = {key: usage[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens")
                      if type(usage.get(key)) is int and usage[key] >= 0}
            details = usage.get("prompt_tokens_details")
            cached = details.get("cached_tokens") if isinstance(details, dict) else None
            if type(cached) is int and 0 <= cached <= counts.get("prompt_tokens", -1):
                counts["cached_tokens"] = cached
            # Charge usage before parsing the model text. A truncated or invalid
            # answer can still carry a complete set of billable counters.
            if "prompt_tokens" in counts and "completion_tokens" in counts:
                counts["metered_requests"] = 1
            self._measure(**counts)
        choices = reply.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        if choice.get("finish_reason") == "length":
            self._measure(truncated=1)
            raise json.JSONDecodeError(f"{schema.__name__} exceeded max_tokens={max_tokens}", "", 0)
        message = choice.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            raise json.JSONDecodeError("Missing model text", "", 0)
        content = content.strip()
        fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", content, re.S)
        try:
            return schema.model_validate_json(fenced.group(1) if fenced else content)
        except ValidationError as exc:
            # Keep the cause of a retry visible without storing rejected text,
            # field values or provider-generated paths in logs.
            errors = exc.errors(include_input=False, include_context=False, include_url=False)
            if any(e["type"] == "json_invalid" for e in errors):
                self._measure(invalid_json=1)
            else:
                self._measure(invalid_schema=1)
            raise
