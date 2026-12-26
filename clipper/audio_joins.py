"""Soften a measured outgoing level drop without moving or mixing dialogue."""
from array import array
from dataclasses import dataclass
from functools import lru_cache
import logging
import math
import os
from pathlib import Path
from subprocess import SubprocessError

from .media import _identity, _run, container_start_ms
from .speech import _RATE, _detector, _speech


_CONTEXT_MS = 1600
_SAMPLES_MS = _RATE // 1000
_LOG = logging.getLogger(__name__)


def audio_join_mode(value: str | None = None) -> str:
    """An explicit mode wins over the process default, including on retries."""
    if value is None:
        value = os.getenv("CLIPPER_AUDIO_JOINS", "adaptive")
    if value not in ("legacy", "adaptive"):
        raise ValueError("CLIPPER_AUDIO_JOINS must be legacy or adaptive")
    return value


@dataclass(frozen=True)
class _Ramp:
    duration_ms: int
    end_gain: float

    def filter(self, length_ms: int) -> str:
        # Half-cosine ends with zero slope. The usual 8 ms de-click envelope
        # still runs at the splice. No audio from a deleted region is used.
        return (f",afade=t=out:ss={(length_ms - self.duration_ms) * 48}:ns={self.duration_ms * 48}"
                f":curve=hsin:silence={self.end_gain:.6f}")


def _context(left: Path, out_ms: int, right: Path, in_ms: int) -> bytes:
    """Read only the two retained sides of a join in one audio-only process."""
    inputs, graph = [], []
    for i, (source, start_ms) in enumerate(((left, out_ms - _CONTEXT_MS), (right, in_ms))):
        origin = container_start_ms(source)
        if origin is None or start_ms < origin:
            return b""
        inputs.extend(["-ss", f"{(start_ms - origin) / 1000:.3f}", "-t", "2", "-threads", "1",
                       "-i", str(source)])
        graph.append(
            f"[{i}:a:0]asettb=1/{_RATE},asetpts=PTS-({start_ms * _SAMPLES_MS}),"
            f"aresample={_RATE}:async=1:first_pts=0:min_hard_comp=0.001,"
            f"aformat=channel_layouts=mono,atrim=end_sample={_CONTEXT_MS * _SAMPLES_MS},"
            f"asetpts=PTS-STARTPTS[a{i}]"
        )
    graph.append("[a0][a1]concat=n=2:v=0:a=1[audio]")
    return _run("ffmpeg", "-nostdin", "-v", "error", "-copyts", *inputs,
                "-filter_complex_threads", "1", "-filter_complex", ";".join(graph),
                "-map", "[audio]", "-f", "f32le", "-")


def _db(samples: array) -> float:
    return 10 * math.log10(max(1e-12, sum(x*x for x in samples) / len(samples)))


def _measure(pcm: bytes) -> _Ramp | None:
    center = _CONTEXT_MS * _SAMPLES_MS
    if len(pcm) != 2 * center * 4:
        return None
    samples = array("f", pcm)

    def levels(ms):
        width = ms * _SAMPLES_MS
        return _db(samples[center-width:center]), _db(samples[center:center+width])

    # A sustained drop must be present both near the splice and over 100 ms.
    # Keep the original envelope on quiet material and existing fades.
    left, right = levels(100)
    near, following = levels(40)
    drop = min(left - right, near - following)
    if not (left >= -32 and near >= left - 6 and drop >= 10):
        return None
    duration = min(144, max(96, round(7 * drop)))
    runs = _speech(_detector(), pcm, -_CONTEXT_MS)
    if any(run.end_ms > -duration - 160 and run.start_ms < 64 for run in runs):
        return None
    return _Ramp(duration, 10 ** (-min(18, drop) / 20))


@lru_cache(maxsize=128)
def _plan(left_key: tuple, out_ms: int, right_key: tuple, in_ms: int) -> _Ramp | None:
    # Cache the decision only, never the decoded samples.
    return _measure(_context(left_key[0], out_ms, right_key[0], in_ms))


def outgoing_filter(sources, left, right) -> str:
    """Handle deliberate cuts between episodes. All other edits stay untouched."""
    before, end = left
    after, start = right
    length = end.end_ms - end.start_ms
    if (before.number == after.number or not before.audio or not after.audio
            or min(length, start.end_ms - start.start_ms) < _CONTEXT_MS):
        return ""
    try:
        plan = _plan(_identity(sources[before.number-1]), before.origin + end.end_ms,
                     _identity(sources[after.number-1]), after.origin + start.start_ms)
    except (OSError, SubprocessError, ValueError, RuntimeError) as exc:
        _LOG.warning("Keeping original join after episode %d: %s", before.number, exc)
        return ""
    return plan.filter(length) if plan else ""
