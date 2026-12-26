"""Plan an optional release for sustained, non-speech audio at a highlight out point."""
from array import array
from functools import lru_cache
import logging
import math
from subprocess import SubprocessError

from .audio_joins import _db
from .lead_in import _peak_headroom
from .media import BED_RELEASES_MS, Span, _identity
from .speech import _FRAME_BYTES, _FRAME_MS, _RATE, _audio, _detector


_LOG = logging.getLogger(__name__)
_BEFORE = 3200
_AFTER = 96
_SAMPLES_MS = _RATE // 1000


def _measure(raw: bytes) -> int:
    """Return a half-cosine ramp in ms, or zero to leave the sound alone."""
    if len(raw) != (_BEFORE + _AFTER) * _SAMPLES_MS * 4:
        return 0
    pcm = array("f", raw)
    if not all(math.isfinite(x) for x in pcm):
        return 0

    def level(start, stop=0):
        return _db(pcm[(_BEFORE + start)*_SAMPLES_MS:(_BEFORE + stop)*_SAMPLES_MS])

    # Require sustained energy right up to the cut. An ongoing natural fade
    # or a new isolated attack (e.g. a door slam) should keep its envelope.
    near, bed = level(-40), level(-160, -40)
    if (min(near, level(-20), bed) < -32 or near < bed - 4
            or level(-100) - level(-280, -120) >= 10):
        return 0
    # Protect even an isolated, low-confidence syllable. The normal dialogue
    # grouping drops short runs, which is unsafe for this decision. Keep 384 ms
    # of clearance including at least 240 ms before the longest release.
    detector = _detector()
    detector.reset()
    guard = (_BEFORE - 384) // _FRAME_MS * _FRAME_BYTES
    for pos in range(0, len(raw), _FRAME_BYTES):
        probability = detector.process(raw[pos:pos+_FRAME_BYTES])
        if pos >= guard and not (0 <= probability < .2):
            return 0
    return min(144, 96 + round((min(near, bed) + 32) * 3))


@lru_cache(maxsize=128)
def _plan(identity, end_ms):
    return _measure(_audio(identity[0], end_ms - _BEFORE, _BEFORE + _AFTER))


def tail_fade_ms(sources, timeline, spans) -> int:
    """Measure only the final kept episode piece. Never move an edit boundary."""
    if not spans:
        return 0
    try:
        track, local = timeline.pieces(spans[-1])[-1]
        if (not track.audio or local.end_ms - local.start_ms < _BEFORE
                or track.origin + local.end_ms < _BEFORE):
            return 0
        return _plan(_identity(sources[track.number - 1]), track.origin + local.end_ms)
    except (OSError, SubprocessError, ValueError, RuntimeError) as exc:
        _LOG.warning("Keeping original clip ending after audio probe error: %s", exc)
        return 0


_REPAIR_BEFORE = 5760
_REPAIR_AFTER = 800
_VOICE_FLANK = 10  # 320 ms on each side
_VOICE_AFTER = _VOICE_FLANK * _FRAME_MS


def _continuous_voice(raw: bytes) -> bool:
    """Corroborate speech across a proposed out point on two VAD contexts."""
    cut = _REPAIR_BEFORE // _FRAME_MS
    if len(raw) != (cut + _VOICE_FLANK) * _FRAME_BYTES:
        return False
    pcm = array("f", raw)
    if not all(math.isfinite(x) for x in pcm):
        return False
    # The VAD can stay high briefly after a word. A quiet gap at the cut
    # outweighs its residual confidence even if another line follows.
    width = _FRAME_BYTES // 4
    if any(_db(pcm[i*width:(i+1)*width]) < -45 for i in range(cut-2, cut+3)):
        return False
    detector = _detector()
    for length in (_BEFORE, _REPAIR_BEFORE):
        detector.reset()
        start = cut - length // _FRAME_MS
        scores = [detector.process(raw[i*_FRAME_BYTES:(i+1)*_FRAME_BYTES])
                  for i in range(start, cut + _VOICE_FLANK)]
        if not all(0 <= p <= 1 for p in scores):
            return False
        before = scores[-2*_VOICE_FLANK:-_VOICE_FLANK][::-1]
        after = scores[-_VOICE_FLANK:]
        # Allow a brief consonant dip, never bridge a clear pause. At most
        # two preceding and three following frames may form a weak interval.
        for side, gap in ((before, 2), (after, 3)):
            if (sum(p >= .7 for p in side) < _VOICE_FLANK // 2 or min(side[:gap]) < .1
                    or not any(min(side[i:i+3]) >= .65 for i in range(gap+1))):
                return False
    return True


def speech_continues(sources, timeline, point_ms) -> bool:
    """A positive result is supporting evidence only, never a rejection on its own."""
    track = next((t for t in timeline.tracks
                  if t.audio and t.start + _REPAIR_BEFORE <= point_ms <= t.end - _VOICE_AFTER), None)
    if track is None or not 1 <= track.number <= len(sources):
        return False
    try:
        start = track.origin + point_ms - track.start - _REPAIR_BEFORE
        raw = _audio(sources[track.number-1], start, _REPAIR_BEFORE + _VOICE_AFTER)
        return _continuous_voice(raw)
    except (OSError, SubprocessError, ValueError, RuntimeError) as exc:
        _LOG.warning("Keeping ordinary review after speech probe error: %s", exc)
        return False


def _repair_measure(raw: bytes) -> int:
    """Resolve a borderline speech probability with two windows of original sound."""
    if len(raw) != (_REPAIR_BEFORE + _REPAIR_AFTER) * _SAMPLES_MS * 4:
        return 0
    pcm = array("f", raw)
    if not all(math.isfinite(x) for x in pcm):
        return 0

    def level(start, stop=0):
        return _db(pcm[(_REPAIR_BEFORE + start)*_SAMPLES_MS:(_REPAIR_BEFORE + stop)*_SAMPLES_MS])

    # Only a louder sustained bed can justify relaxing the probability
    # threshold. Keep the first pass safeguards for fades and sharp attacks.
    near, bed = level(-40), level(-160, -40)
    if (min(near, level(-20), bed) < -24 or near < bed - 4
            or level(-100) - level(-280, -120) >= 10):
        return 0
    detector = _detector()
    for length in (_BEFORE, _REPAIR_BEFORE):
        # Both windows end on precisely the same frame grid. A single
        # disagreeing context or isolated voice onset vetoes the release.
        detector.reset()
        start = (_REPAIR_BEFORE - length) * _SAMPLES_MS * 4
        probabilities = [detector.process(raw[i:i+_FRAME_BYTES])
                         for i in range(start, len(raw), _FRAME_BYTES)]
        if not all(0 <= x <= 1 for x in probabilities):
            return 0
        cut = length // _FRAME_MS
        peak = max(probabilities[cut-12:cut+3])  # Same 384 + 96 ms as first pass.
        if length == _BEFORE and peak < .2:
            return 0
        if (peak >= .35 or max(probabilities[cut-5:cut+3]) >= .15
                or max(probabilities[cut-16:cut+16]) >= .7):
            return 0
        # Require actual speech (at least three consecutive 32 ms frames)
        # followed by a pause of at least 512 ms on both sides of the cut.
        if not any(min(probabilities[i:i+3]) >= .7 for i in range(cut-87, cut-18)):
            return 0
    return min(144, 96 + round((min(near, bed) + 32) * 3))


def _bed_release(raw: bytes) -> int:
    """Find the longest safe release for sustained music, including abrupt packet ends."""
    if len(raw) != (_REPAIR_BEFORE + _REPAIR_AFTER) * _SAMPLES_MS * 4:
        return 0
    pcm = array("f", raw)
    cut = _REPAIR_BEFORE * _SAMPLES_MS
    if not all(math.isfinite(x) for x in pcm):
        return 0

    def level(a, b):
        return _db(pcm[cut + a*_SAMPLES_MS:cut + b*_SAMPLES_MS])

    # Some AAC tracks end slightly before the last picture. Look through
    # up to 80 ms of silence, but keep gradual fades and isolated hits intact.
    stop = 0
    while stop > -80 and level(stop - 10, stop) < -48:
        stop -= 10
    near = level(stop-40, stop)
    bed = level(stop-240, stop-40)
    if (min(near, bed, level(stop-80, stop-40)) < -30 or near < bed-6
            or level(stop-100, stop) - level(stop-300, stop-100) >= 10):
        return 0

    # Require 160 ms of clean audio before the fade, and check the same
    # exact frames from two independent recurrent VAD warm-ups.
    clear = max(BED_RELEASES_MS) + 160
    detector = _detector()
    for context in (_BEFORE, _REPAIR_BEFORE):
        detector.reset()
        for ms in range(-context, _AFTER, _FRAME_MS):
            pos = (_REPAIR_BEFORE + ms) * _SAMPLES_MS * 4
            probability = detector.process(raw[pos:pos+_FRAME_BYTES])
            if not 0 <= probability <= 1:
                return 0
            if probability >= .2:
                clear = min(clear, -ms - _FRAME_MS)
    return next((ms for ms in BED_RELEASES_MS if ms + 160 <= clear
                 and level(-ms, -ms+160) >= -34), 0)


@lru_cache(maxsize=128)
def _preview_plan(identity, end, allow_long=True, full_lookahead=True):
    # The short and long windows share a sample grid. Decode once, without
    # mixing the lookahead into the preview or borrowing from another episode.
    raw = _audio(identity[0], end - _REPAIR_BEFORE, _REPAIR_BEFORE + _REPAIR_AFTER)
    first = (_REPAIR_BEFORE - _BEFORE) * _SAMPLES_MS * 4
    last = (_REPAIR_BEFORE + _AFTER) * _SAMPLES_MS * 4
    if allow_long and (release := _bed_release(raw)):
        return release
    return _measure(raw[first:last]) or (_repair_measure(raw) if full_lookahead else 0)


def _caption_at_cut(timeline, end):
    return any(c["start_ms"] < end + 96 and c["end_ms"] > end - 384 for c in timeline.subtitles)


def repair_bed_end(sources, timeline, previous: Span, proposed: Span, evidence) -> int | None:
    """Find a quieter out point inside an existing music/ambience retry."""
    old, limit = previous.end_ms, proposed.end_ms
    if previous.start_ms != proposed.start_ms or not 800 <= limit - old <= 5000:
        return None
    try:
        track, local = timeline.pieces(previous)[-1]
        available = min(limit, track.end) - old
        if (not track.audio or not 1 <= track.number <= len(sources) or available < 800
                or local.end_ms - local.start_ms < _REPAIR_BEFORE):
            return None
        # Decode only the original episode. Silence padded beyond its end
        # must never beat a real sound bed, even on a cross-episode retry.
        length = _REPAIR_BEFORE + available
        start = track.origin + local.end_ms - _REPAIR_BEFORE
        raw = _audio(sources[track.number-1], start, length)
        if len(raw) != length * _SAMPLES_MS * 4:
            return None
        pcm = array("f", raw)
        if not all(math.isfinite(x) for x in pcm):
            return None

        def level(offset):
            end = (_REPAIR_BEFORE + offset) * _SAMPLES_MS
            return _db(pcm[end - 160*_SAMPLES_MS:end])

        # Stay in the episode only if it really decays to near silence.
        # Otherwise require improvement over BOTH existing alternatives.
        ceiling = min(-25, level(0) - 5,
                      -42 if limit > track.end else level(available) - 5)
        choices = []
        for offset in range(640, available - 159, _FRAME_MS):
            end = old + offset
            loudness = max(level(offset), level(offset - 64))
            if (loudness > ceiling or _caption_at_cut(timeline, end)
                    or any(s.start_ms < end + 160 and s.end_ms > end - 384 for s, _, _ in evidence.turns)
                    or any(end - 250 < shot < end for shot in evidence.shots)):
                continue
            choices.append((loudness, offset))
        if not choices:
            return None
        # Check the exact candidate frame grid. Even a single weak syllable
        # in either context vetoes this change. Keep the ordinary retry.
        loudness, offset = min(choices)
        cut = (_REPAIR_BEFORE + offset) * _SAMPLES_MS * 4
        detector = _detector()
        for context in (_BEFORE, _REPAIR_BEFORE):
            detector.reset()
            for i in range(cut - context*_SAMPLES_MS*4, cut + 5*_FRAME_BYTES, _FRAME_BYTES):
                probability = detector.process(raw[i:i+_FRAME_BYTES])
                if not 0 <= probability <= 1 or (i >= cut - 12*_FRAME_BYTES and probability >= .2):
                    return None
        # A non-silent dip must qualify for the normal preview release.
        if loudness > -42 and not _measure(raw[cut-_BEFORE*_SAMPLES_MS*4:cut+_AFTER*_SAMPLES_MS*4]):
            return None
        return old + offset
    except (OSError, SubprocessError, ValueError, RuntimeError) as exc:
        _LOG.warning("Keeping original repair after music probe error: %s", exc)
        return None


def preview_fade_ms(sources, timeline, spans, *, turns=()):
    """Try the verified music release before the first paid screening."""
    if not spans:
        return 0
    track, local = timeline.pieces(spans[-1])[-1]
    end = spans[-1].end_ms
    if _caption_at_cut(timeline, end):
        return 0
    if (not track.audio or local.end_ms - local.start_ms < _REPAIR_BEFORE
            or track.origin + local.end_ms < _REPAIR_BEFORE):
        return tail_fade_ms(sources, timeline, spans)
    try:
        # VAD can miss speech over loud music. A transcript can veto a longer
        # fade but must never authorize one, even on a waveform cache hit.
        earliest = end - max(BED_RELEASES_MS) - 160
        allow_long = not (
            any(c["start_ms"] < end and c["end_ms"] > earliest for c in timeline.subtitles)
            or any(s.start_ms < end and s.end_ms > earliest for s, _, _ in turns)
        )
        return _preview_plan(_identity(sources[track.number-1]), track.origin + local.end_ms,
                             allow_long, track.end - end >= _REPAIR_AFTER)
    except (OSError, SubprocessError, ValueError, RuntimeError) as exc:
        _LOG.warning("Falling back to short audio check: %s", exc)
        return tail_fade_ms(sources, timeline, spans)


def repair_fade_ms(sources, timeline, spans) -> int:
    """For an audio-only rejection, keep every sample and every picture."""
    if not spans or _caption_at_cut(timeline, spans[-1].end_ms):
        return 0
    try:
        track, local = timeline.pieces(spans[-1])[-1]
        end = track.origin + local.end_ms
        if (not track.audio or local.end_ms - local.start_ms < _REPAIR_BEFORE
                or end < _REPAIR_BEFORE or track.end - spans[-1].end_ms < _REPAIR_AFTER):
            return 0
        raw = _audio(sources[track.number - 1], end - _REPAIR_BEFORE, _REPAIR_BEFORE + _REPAIR_AFTER)
        return _repair_measure(raw)
    except (OSError, SubprocessError, ValueError, RuntimeError) as exc:
        _LOG.warning("Keeping original clip ending after failed audio repair probe: %s", exc)
        return 0


@lru_cache(maxsize=256)
def _reserve(identity, origin, span):
    return _peak_headroom(identity[0], origin, span)


def headroom_db(sources, timeline, spans, *, prefixed=False) -> int:
    """Share one level between the reviewed preview and all requested variants."""
    reserve = 0
    first = None
    crosses = False
    for span in spans:
        pieces = timeline.pieces(span)
        crosses |= len(pieces) > 1
        for track, part in pieces:
            if first is None:
                first = track.number
            if not track.audio:
                continue
            # Starting at the actual edit can change resampling and peak
            # levels. A whole-episode probe alone misses some of these peaks.
            regions = (part,)
            if prefixed and track.number == first:
                episode = Span(0, track.end - track.start)
                if part != episode:
                    regions = (episode, part)
            for region in regions:
                try:
                    level = _reserve(_identity(sources[track.number-1]), track.origin, region)
                except (OSError, SubprocessError, ValueError, RuntimeError) as exc:
                    _LOG.warning("Keeping known headroom after peak probe error: %s", exc)
                    continue
                reserve = max(reserve, level)
    # A continuous cut across episodes followed by a restart in the
    # prefixed version crosses two audio joins before AAC encoding.
    # Keep the same gain for the review MP4 and the full delivery.
    if prefixed and crosses and reserve:
        return min(6, reserve + 2)
    return reserve
