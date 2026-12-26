"""Check proposed edit points against speech in the soundtrack, including over music."""
from pathlib import Path
from threading import local

from silero_vad_lite import SileroVAD

from .media import Span, _run, fast_probe

_RATE = 16000
_FRAME_MS = 32  # One Silero inference is 512 mono float samples at 16 kHz.
_FRAME_BYTES = _FRAME_MS * (_RATE // 1000) * 4
_CONTEXT_MS = 6400
_MAX_MOVE_MS = 5500
_PAD_MS = 160
_worker = local()


def _detector() -> SileroVAD:
    """Share model weights within a worker. _speech resets each audio stream."""
    if not hasattr(_worker, "vad"):
        _worker.vad = SileroVAD(_RATE)
    return _worker.vad


def _audio(source: Path, start_pts_ms: int, length_ms: int) -> bytes:
    # Seek on the original PTS clock. Let aresample trim preroll and insert
    # silence for delayed tracks. FFmpeg's default accurate seek can apply
    # the container start time a second time under -copyts.
    return _run(
        "ffmpeg", "-nostdin", "-v", "error", "-copyts", "-noaccurate_seek", "-seek_timestamp", "1",
        "-ss", f"{start_pts_ms / 1000:.3f}", "-i", str(source), "-map", "0:a:0",
        "-af", f"asetpts=PTS-({start_pts_ms}/1000)/TB,aresample={_RATE}:async=1:first_pts=0,"
               f"apad,atrim=end_sample={length_ms * (_RATE // 1000)}",
        "-ac", "1", "-f", "f32le", "-",
    )


def _speech(vad: SileroVAD, audio: bytes, offset_ms: int) -> list[Span]:
    vad.reset()
    runs = []
    for index in range(0, len(audio), _FRAME_BYTES):
        frame = audio[index:index + _FRAME_BYTES].ljust(_FRAME_BYTES, b"\0")
        if vad.process(frame) < 0.7:
            continue
        start = offset_ms + index // _FRAME_BYTES * _FRAME_MS
        # Bridge consonants and brief confidence drops inside an utterance.
        if runs and start - runs[-1].end_ms <= 160:
            runs[-1] = Span(runs[-1].start_ms, start + _FRAME_MS)
        else:
            runs.append(Span(start, start + _FRAME_MS))
    return [s for s in runs if s.end_ms - s.start_ms >= 96]


def speech_near_tail(source: Path, origin_ms: int, new_end: int, old_end: int) -> bool:
    """Protect words and consonants around a proposed visual adjustment."""
    left = max(0, old_end - 3200)
    duration = old_end - left + 1000
    samples = _audio(source, origin_ms + left, duration)
    if len(samples) != duration * (_RATE // 1000) * 4:
        return True
    runs = _speech(_detector(), samples, left)
    return any(run.end_ms + _PAD_MS > new_end and run.start_ms < old_end for run in runs)


def _adjust(point: int, opening: bool, runs: list[Span], limit: int) -> int:
    for i, speech in enumerate(runs):
        a, b = speech.start_ms, speech.end_ms
        previous = runs[i - 1].end_ms if i else a - 2 * _PAD_MS
        following = runs[i + 1].start_ms if i + 1 < len(runs) else b + 2 * _PAD_MS
        # Keep both sides of a cut in the gap when speakers alternate quickly.
        before = max(a - _PAD_MS, (previous + a) // 2)
        after = min(b + _PAD_MS, (b + following) // 2)
        if not before < point < after:
            continue
        # A stray syllable from the preceding/following line is better removed
        # than adding an entire new line. Otherwise preserve the current line.
        if opening:
            target = after if b - point <= 240 and point - a > 240 else before
            target = max(limit, target)
        else:
            # When we have already heard more than a short onset, keep the
            # utterance. Backtracking over a weak consonant can clip the word.
            target = before if point - a <= _PAD_MS and b - point > 240 else after
            target = min(limit, target)
        # Continuous speech up to the analysis window is not a verified pause.
        return target if abs(target - point) <= _MAX_MOVE_MS else point
    return point


def refine_edges(source: Path, span: Span, bounds: Span) -> Span:
    """Refine one candidate in milliseconds from first picture, within hard limits."""
    info = fast_probe(source)
    low, high = max(0, bounds.start_ms), min(info.duration_ms, bounds.end_ms)
    if not low <= span.start_ms < span.end_ms <= high:
        raise ValueError("Proposed speech edit is outside its source bounds")
    if not info.has_audio or span.end_ms - span.start_ms < 2 * _PAD_MS:
        return span

    def window(point: int) -> Span:
        return Span(max(0, point - _CONTEXT_MS), min(info.duration_ms, point + _CONTEXT_MS))

    def detect(region: Span) -> list[Span]:
        audio = _audio(source, info.video_start_ms + region.start_ms, region.end_ms - region.start_ms)
        return _speech(_detector(), audio, region.start_ms)

    left, right = window(span.start_ms), window(span.end_ms)
    if left.end_ms >= right.start_ms:
        first = last = detect(Span(left.start_ms, right.end_ms))
    else:
        first, last = detect(left), detect(right)
    start = _adjust(span.start_ms, True, first, low)
    end = _adjust(span.end_ms, False, last, high)
    if end - start < max(2 * _PAD_MS, (span.end_ms - span.start_ms) // 2):
        return span
    return Span(start, end)
