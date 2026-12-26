"""Verify a rendered short tail against the intact shot in the source."""
from itertools import pairwise

from .edges import _distance, _fractional_hold, _frames, _picture_hold, _proposal


def _clipped_flash(frames, end, duration):
    """A partial white ramp is verifiable only if the original returns to the same picture."""
    before = [f for f in frames if f.ms < end][-9:]
    after = [f for f in frames if end <= f.ms <= end+520]
    if len(before) < 9 or len(after) < 4 or abs(end-before[-1].ms-duration) > 1:
        return None
    if any(not 15 <= b.ms-a.ms <= 60 for a, b in pairwise(before+after)):
        return None
    steady, rise = before[-6], before[-5:]
    # Permit small motion over several frames, but no instantaneous jump
    # before the ramp or at its first, still recognisable frame.
    if (not steady.visible or any(_distance(steady, f) > 16 for f in before[:3])
            or any(_distance(a, b) > 12 for a, b in pairwise(before[:5]))):
        return None
    means = [sum(f.pixels)/len(f.pixels) for f in rise]
    if (means[-1] < 215 or not 0 <= means[0]-sum(steady.pixels)/len(steady.pixels) <= 16
            or any(b-a < 18 for a, b in pairwise(means))):
        return None
    # The white peak is just outside the requested clip. Reject a new scene,
    # an exposure jump, or an arbitrary action obscured by the flash.
    peak = after[0]
    if (sum(peak.pixels) < 235*len(peak.pixels)
            or sum(p >= 204 for p in peak.pixels) < .95*len(peak.pixels)):
        return None
    if not any(max(_distance(steady, a), _distance(steady, b)) <= 12
               for a, b in pairwise(after[2:])):
        return None
    return rise[0].ms


def _two_frame_boundary(frames, end, duration):
    """Look past a borderline two-frame cut to exclude flashes, motion and fades."""
    before = [f for f in frames if f.ms < end][-6:]
    after = [f for f in frames if f.ms >= end][:4]
    if len(before) < 6 or len(after) < 4 or end-before[-2].ms != duration:
        return None
    if (any(not f.visible for f in before+after)
            or any(not 16 <= b.ms-a.ms <= 48 for a, b in pairwise(before+after))):
        return None
    left, right = before[-3], before[-2]
    delta = _distance(left, right)
    if (delta <= 35 or abs(sum(left.pixels)-sum(right.pixels)) >= .4 * delta * len(left.pixels)
            or sum(abs(x-y) >= 28 for x, y in zip(left.pixels, right.pixels)) < len(left.pixels)/2):
        return None
    for shot in (before[:-2], before[-2:]+after):
        if (any(_distance(a, b) > 6 for a, b in pairwise(shot))
                or any(_distance(shot[0], f) > 12 for f in shot[1:])):
            return None
    return right.ms


def proposed_hold(qc, edit, sources, timeline, evidence) -> int:
    """Return a picture-only hold. Audio samples and edit boundaries stay fixed."""
    count, duration = qc.get("short_tail_frames"), qc.get("short_tail_ms")
    flash = qc.get("kind") == "uncertain" and qc.get("white_rise") is True and count == 1
    hard = qc.get("kind") == "hard_cut" and qc.get("high_confidence") is True
    pair = qc.get("kind") == "uncertain" and qc.get("two_frame_cut") is True and count == 2
    if (qc.get("checked") is not True or not (flash or hard or pair) or qc.get("short_tail_transition") != "cut"
            or qc.get("black_tail_frames") or type(count) is not int or not 1 <= count <= 3
            or type(duration) is not int or not 1 <= duration <= 120
            or edit.tail_hold_ms or len(edit.spans) != 1 or evidence is None):
        return 0
    cut, = edit.spans
    if flash and (edit.duration < 6000 or duration > 60):
        return 0
    if pair and (edit.duration < 6000 or not 40 <= duration <= 85
                 or any(line.start_ms < cut.end_ms and line.end_ms > cut.end_ms-250
                        for line, _, _ in evidence.turns)
                 or any(s["start_ms"] < cut.end_ms and s["end_ms"] > cut.end_ms-250
                        for s in timeline.subtitles)):
        return 0
    parts = timeline.pieces(cut)
    if len(parts) != 1 or cut.end_ms - cut.start_ms - duration < 500:
        return 0
    track, local = parts[0]
    if (not track.audio or track.start + local.start_ms != cut.start_ms
            or track.start + local.end_ms != cut.end_ms):
        return 0
    # Ongoing speech is preserved. Do not conceal a new speaker's entrance
    # or the first caption of a following line behind a held picture.
    at = cut.end_ms - duration
    if (any(at <= line.start_ms < cut.end_ms for line, _, _ in evidence.turns)
            or any(at <= sub["start_ms"] < cut.end_ms for sub in timeline.subtitles)):
        return 0
    source = sources[track.number - 1]
    end = local.end_ms
    frames = _frames(source, track.origin, end)
    if pair:
        boundary = _two_frame_boundary(frames, end, duration)
        hold = _picture_hold(source, boundary, end, expected_frames=2)
        return hold if hold == duration else 0
    if flash:
        boundary = _clipped_flash(frames, end, duration)
        if boundary is None:
            return 0
        hold = _picture_hold(source, boundary, end, transition=True, expected_frames=5)
        at = cut.end_ms - hold
        if (not hold or any(line.start_ms < cut.end_ms and line.end_ms > at for line, _, _ in evidence.turns)
                or any(sub["start_ms"] < cut.end_ms and sub["end_ms"] > at for sub in timeline.subtitles)):
            return 0
        return hold
    proposal = _proposal(frames, end, trim_black=False)
    if not proposal and count == 1:
        # Rounding can place a sub-millisecond final picture at the exclusive
        # end. This helper still verifies exactly one frame on the source PTS.
        hold = _fractional_hold(source, frames, end)
    elif proposal and proposal[0] == proposal[1]:
        hold = _picture_hold(source, proposal[0], end, expected_frames=count)
    else:
        return 0
    return hold if hold == duration else 0
