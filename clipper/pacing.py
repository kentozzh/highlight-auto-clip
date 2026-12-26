"""Propose small, reversible rhythm edits on the original presentation clock."""
from dataclasses import asdict, dataclass
import logging
from subprocess import SubprocessError
import unicodedata
from typing import Literal

from .duplicates import duplicate_gap
from .edges import _distance, _frames
from .media import Span
from .selection import overlaps
from .speech import _RATE, _audio, _detector, _speech

_LOG = logging.getLogger(__name__)
LEAD_REASONS = ("lead", "setup", "previous_scene")


@dataclass(frozen=True)
class Removal:
    start_ms: int
    end_ms: int
    reason: Literal["lead", "setup", "previous_scene", "hold", "duplicate"]


@dataclass(frozen=True)
class Edit:
    spans: tuple[Span, ...]
    removals: tuple[Removal, ...] = ()
    restored_ms: int = 0
    restored_reason: str = ""
    attenuation_db: int = 0
    tail_fade_ms: int = 0
    tail_hold_ms: int = 0

    def render_options(self):
        return {key: getattr(self, key) for key in ("attenuation_db", "tail_fade_ms", "tail_hold_ms")
                if getattr(self, key)}

    @property
    def duration(self):
        return sum(s.end_ms - s.start_ms for s in self.spans)

    def metadata(self):
        data = dict(start_ms=self.spans[0].start_ms, end_ms=self.spans[-1].end_ms,
                    spans=[asdict(s) for s in self.spans], duration_ms=self.duration,
                    omissions=[asdict(g) for g in self.removals],
                    pacing_removed_ms=sum(g.end_ms - g.start_ms for g in self.removals))
        if self.restored_ms:
            data.update(restored_ms=self.restored_ms, restored_reason=self.restored_reason)
        data.update(self.render_options())
        return data

    def original_start(self):
        first = self.spans[0]
        return Edit((Span(first.start_ms + self.restored_ms, first.end_ms), *self.spans[1:]), self.removals)

    def instruction(self):
        restored = ""
        if self.restored_ms:
            restored = ("The opening includes the preceding words. Confirm they give the subject "
                        "or demand needed by the next line. Reject unrelated setup or a clipped "
                        "opening by setting misleading. ")
        if not self.removals:
            return restored
        elapsed, joins = 0, []
        for span in self.spans[:-1]:
            elapsed += span.end_ms - span.start_ms
            joins.append(round(elapsed/1000, 3))
        opening = ""
        if self.removals[0].reason == "previous_scene":
            opening = ("An earlier scene's line was excluded. Verify that the first line starts "
                       "cleanly and makes sense without that exchange. ")
        elif self.removals[0].reason == "setup":
            opening = ("A single opening shot was shortened. Verify that the first action is readable "
                       "and neither speech nor an essential gesture is missing. ")
        return restored + opening + (
            "This edit was shortened. Check that the setup, every essential action and its reaction "
            "are still understandable. Listen for clipped speech or abrupt music. "
            f"Internal join times in the edited clip (seconds): {joins}. Check each side of each join. "
            "Set misleading if a cut changes meaning or breaks continuity. "
        )


def _voices(source, track, start, end):
    """Return times relative to the first picture of one episode."""
    end = min(track.end - track.start, end)
    buf = _audio(source, track.origin + start, end-start)
    if len(buf) != (_RATE // 1000) * 4 * (end-start):
        raise ValueError("Incomplete speech probe")
    return _speech(_detector(), buf, start)


def _hard_cut(frames, target):
    # Refine a proxy's coarse shot time to the PTS of the new picture.
    choices = []
    for i in range(2, len(frames)-1):
        left, right = frames[i-1], frames[i]
        if abs(right.ms - target) > 310 or left.dark or right.dark:
            continue
        delta = _distance(left, right)
        if (delta >= 28 and _distance(left, frames[i-2]) < 17
                and _distance(right, frames[i+1]) < 17):
            choices.append((abs(right.ms - target), right.ms))
    return min(choices)[1] if choices else None


def _hold_start(frames, end):
    """Find a long still or slow optical push. Preserve its first second."""
    pictures = [p for p in frames if p.ms < end]
    if len(pictures) < 12 or pictures[-1].dark or end - pictures[-1].ms > 100:
        return None
    last = pictures[-1]
    i = len(pictures)-1
    while i:
        a, b = pictures[i-1], pictures[i]
        dt = b.ms - a.ms
        if (dt > 100 or a.dark or _distance(a, b) > max(.85, .022 * dt)
                or _distance(a, last) > 16):
            break
        # Reject local movement (a hand, mouth or subtitle) even on a static set.
        if sum(abs(x-y) > 15 for x, y in zip(a.pixels, b.pixels)) > 12:
            break
        i -= 1
    first = pictures[i].ms
    if end-first < 1800:
        return None
    target = max(first+1000, end-2200)
    return next((p.ms for p in pictures[i:] if p.ms >= target), None)


def _lead(sources, timeline, cut, shots, lines):
    track, local = timeline.pieces(cut)[0]
    if not track.audio:
        return None
    src = sources[track.number-1]
    span = local.end_ms-local.start_ms
    if 500 <= span <= 2100 and track.end < cut.end_ms:
        # A short outgoing episode reaction can precede a fresh spoken opening.
        if (not any(0 <= s.start_ms-track.end <= 1100 for s, _, _ in lines)
                or _voices(src, track, max(0, local.start_ms-400), local.end_ms)):
            return None
        return Span(cut.start_ms, track.end)
    if cut.end_ms-cut.start_ms < 45000 or span < 9500:
        return None
    first = next((x for x in shots if x > cut.start_ms + 300), None)
    if first is None or not 4500 <= first-cut.start_ms <= 7000:
        return None
    target = first-track.start
    point = _hard_cut(_frames(src, track.origin, target), target)
    if point is None:
        return None
    runs = _voices(src, track, local.start_ms, point+2600)
    if not runs or not 240 <= runs[0].start_ms-point <= 2000:
        return None
    return Span(cut.start_ms, track.start+point)


def _spoken_start(sources, timeline, cut, shots, lines):
    """For an optional preview, start on a real cut just before the first line."""
    if not lines:
        return None
    first = lines[0][0].start_ms
    track, local = timeline.pieces(cut)[0]
    if not track.audio or not 3000 <= first - cut.start_ms <= 6500 or first >= track.end:
        return None
    target = next((s for s in reversed(shots) if first - 900 <= s <= first), None)
    if target is None:
        return None
    src = sources[track.number - 1]
    point = _hard_cut(_frames(src, track.origin, target-track.start), target-track.start)
    if point is None or not 0 < point-local.start_ms <= (cut.end_ms-cut.start_ms)//5:
        return None
    runs = _voices(src, track, local.start_ms, point+2300)
    if not runs or not 160 <= runs[0].start_ms-point <= 1000:
        return None
    return Span(cut.start_ms, track.start+point)


def _text(value):
    return "".join(c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum())


def _prior_dialogue(cut, candidate, evidence, lines):
    """Require independent quotations on both sides of an event boundary."""
    key = candidate.events[0]
    if key not in getattr(evidence, "events", {}):
        return None
    boundary = evidence.events[key].start_ms
    if not 1000 <= boundary-cut.start_ms <= 4000:
        return None
    before = [row for row in lines if row[0].start_ms < boundary]
    after = lines[len(before):]
    if not 1 <= len(before) <= 2 or not after:
        return None
    if not 0 <= boundary-before[-1][0].end_ms <= 800 or not 0 <= after[0][0].start_ms-boundary <= 1500:
        return None
    if {k for _, k, _ in before}.intersection(k for _, k, _ in after):
        return None
    # Speaker IDs and quotes are only comparable within one analysis window.
    for window in evidence.catalog:
        for prior, current in zip(window["events"], window["events"][1:]):
            if current[0] != key or prior[2] != boundary:
                continue
            old = _text(prior[4])
            new = _text(current[4])
            first = _text(after[0][2])[:18]
            if len(first) < 10 or first not in new or first in old:
                return None
            for line, _, value in before:
                quote = _text(value)
                if (line.start_ms < prior[1] or line.end_ms > boundary or len(quote) < 10
                        or quote not in old or quote in new):
                    return None
            return boundary
    return None


def _scene_start(sources, timeline, cut, candidate, evidence, shots, lines):
    boundary = _prior_dialogue(cut, candidate, evidence, lines)
    if boundary is None or not any(abs(s-boundary) <= 320 for s in shots):
        return None
    track, local = timeline.pieces(cut)[0]
    if not track.audio or boundary+2000 > track.end:
        return None
    source = sources[track.number-1]
    target = boundary-track.start
    point = _hard_cut(_frames(source, track.origin, target), target)
    first_kept = next(s for s, _, _ in lines if s.start_ms >= boundary)
    if point is None or point <= local.start_ms or track.start+point+160 > first_kept.start_ms:
        return None
    # Transcripts can lag a cut slightly. Require two detected voices and
    # at least 250 ms of clearance on each side of the visual cut.
    runs = _voices(source, track, local.start_ms, point+2300)
    if (not runs or runs[0].end_ms > point-250
            or any(run.start_ms < point+250 and run.end_ms > point-250 for run in runs)):
        return None
    if not any(point+250 <= run.start_ms <= point+1600 for run in runs):
        return None
    return Span(cut.start_ms, track.start+point)


def _calm_prefix(frames, start, until):
    """Protect short action, flashes, fades, missing frames and large camera moves."""
    pictures = [f for f in frames if start <= f.ms <= until]
    if (len(pictures) < 12 or pictures[0].ms-start > 80 or until-pictures[-1].ms > 80
            or any(not f.visible for f in pictures)):
        return False
    first = pictures[0]
    for a, b in zip(pictures, pictures[1:]):
        if (not 0 < b.ms-a.ms <= 80 or _distance(a, b) > 4 or _distance(first, b) > 24
                or sum(abs(x-y) > 20 for x, y in zip(a.pixels, b.pixels)) > 50
                or sum(abs(x-y) > 24 for x, y in zip(first.pixels, b.pixels)) > 320):
            return False
    return True


def _setup_start(sources, timeline, cut, shots, lines):
    if cut.end_ms-cut.start_ms < 35000 or len(lines) < 4:
        return None
    first = lines[0][0].start_ms
    if (not 3000 <= first-cut.start_ms <= 6000
            or any(cut.start_ms+120 <= s <= first+240 for s in shots)):
        return None
    track, local = timeline.pieces(cut)[0]
    if not track.audio or first+1500 >= track.end:
        return None
    source = sources[track.number-1]
    stamp = first-track.start
    runs = _voices(source, track, local.start_ms, stamp+1800)
    if not runs or abs(runs[0].start_ms-stamp) > 600:
        return None
    onset = min(stamp, runs[0].start_ms)
    if onset-local.start_ms < 3000:
        return None
    frames = _frames(source, track.origin, onset, lookbehind_ms=onset-local.start_ms+160)
    if not _calm_prefix(frames, local.start_ms, onset):
        return None
    # Leave at least 1.2 seconds of the same establishing shot before speech.
    point = max(f.ms for f in frames if local.start_ms <= f.ms <= onset-1200)
    return Span(cut.start_ms, track.start+point)


def _rests(sources, timeline, cut, shots, lines):
    # Check episode holds first. Also inspect a shot change inside a long gap
    # between two known turns, without treating missing transcripts as silence.
    points = [(t.end, True) for t, _ in timeline.pieces(cut)[:-1]]
    for (prev, _, _), (following, _, _) in zip(lines, lines[1:]):
        if following.start_ms - prev.end_ms < 4800:
            continue
        possible = [s for s in shots if prev.end_ms+2600 <= s <= following.start_ms]
        if possible and all(abs(possible[-1]-p) > 500 for p, _ in points):
            points.append((possible[-1], False))
    for stamp, boundary in points[:3]:
        if not cut.start_ms+4500 <= stamp <= cut.end_ms-2500:
            continue
        track = next(t for t in timeline.tracks if t.start < stamp <= t.end)
        if not track.audio or stamp-track.start < 3200:
            continue
        source = sources[track.number-1]
        end = stamp-track.start
        frames = _frames(source, track.origin, end, lookbehind_ms=3500)
        if not boundary:
            end = _hard_cut(frames, end)
            if end is None:
                continue
        begin = _hold_start(frames, end)
        if begin is None or end-begin < 720:
            continue
        runs = _voices(source, track, max(0, begin-1800), end+500)
        if any(s.end_ms+250 > begin and s.start_ms < end+160 for s in runs):
            continue
        yield Span(track.start+begin, track.start+end)


def _assemble(cut, proposed, core, visual, lines):
    # At most two internal joins. Never leave an isolated sliver of a shot.
    kept, removed = [], []
    cursor = cut.start_ms
    budget = min(9000, (cut.end_ms-cut.start_ms)//5)
    for gap, reason in sorted(proposed, key=lambda pair: pair[0].start_ms):
        length = gap.end_ms-gap.start_ms
        opening = gap.start_ms == cut.start_ms and reason in LEAD_REASONS
        if reason in LEAD_REASONS and not opening:
            continue
        if (not 0 < length <= budget or gap.end_ms > cut.end_ms-2200
                or (not opening and gap.start_ms-cursor < 2200) or len(kept) >= 2):
            continue
        if overlaps(gap, core) and (not visual or core.end_ms-core.start_ms < 20000
                                    or reason == "duplicate"):
            continue
        if reason == "previous_scene":
            if visual or any(overlaps(gap, line) and line.end_ms > gap.end_ms+100 for line, _, _ in lines):
                continue
        elif reason != "duplicate" and any(overlaps(gap, line) for line, _, _ in lines):
            continue
        if not opening:
            kept.append(Span(cursor, gap.start_ms))
        removed.append(Removal(gap.start_ms, gap.end_ms, reason))
        cursor = gap.end_ms
        budget -= length
    kept.append(Span(cursor, cut.end_ms))
    return Edit(tuple(kept), tuple(removed))


def tighten(sources, timeline, cut, candidate, evidence, *, quick_start=False, legacy=False):
    """Only propose changes. The actual edited media must pass screening."""
    if cut.end_ms-cut.start_ms < 15000:
        return Edit((cut,))
    lines = [row for row in evidence.turns if overlaps(cut, row[0])]
    shots = sorted(p for p in evidence.shots if cut.start_ms <= p < cut.end_ms)
    visual = candidate.pick.anchor_id in candidate.events
    try:
        proposals = []
        lead = _lead(sources, timeline, cut, shots, lines)
        if quick_start and not lead and not visual:
            lead = _spoken_start(sources, timeline, cut, shots, lines)
        if lead:
            proposals.append((lead, "lead"))
        elif not legacy and not visual and len(candidate.events) == 1 and lines:
            boundary = _scene_start(sources, timeline, cut, candidate, evidence, shots, lines)
            if boundary:
                proposals.append((boundary, "previous_scene"))
            elif setup := _setup_start(sources, timeline, cut, shots, lines):
                proposals.append((setup, "setup"))
        proposals.extend((gap, "hold") for gap in _rests(sources, timeline, cut, shots, lines))
        duplicate = duplicate_gap(sources, timeline, cut, candidate.core, lines)
        if duplicate:
            proposals.append((duplicate, "duplicate"))
        return _assemble(cut, proposals, candidate.core, visual, lines)
    except (OSError, SubprocessError, ValueError, RuntimeError) as error:
        # Optional probing must not lose an otherwise renderable candidate.
        _LOG.warning("Skipping optional pace adjustment at %s ms: %s", cut.start_ms, error)
        return Edit((cut,))
