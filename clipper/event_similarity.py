"""Conservative, offline replay detection across different highlight edits."""
from difflib import SequenceMatcher
import unicodedata

from .media import Span


def _compact(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def _units(text):
    # Allow compact CJK writing to meet the same minimum information threshold.
    return sum(2 if unicodedata.east_asian_width(c) in {"W", "F"} else 1 for c in text)


def _kept(span, cuts):
    return sum(max(0, min(span.end_ms, c.end_ms) - max(span.start_ms, c.start_ms)) for c in cuts)


def _profile(evidence, ids, cuts):
    # A batch's Evidence is fixed after calibration. Keep its edit profiles
    # with that instance only, including each distinct repair or set of cuts.
    cache = vars(evidence).setdefault("_edit_profiles", {})
    key = (tuple(ids), tuple(cuts))
    if key not in cache:
        cache[key] = _build_profile(evidence, ids, cuts)
    return cache[key]


def _build_profile(evidence, ids, cuts):
    lines = []
    duration = sum(c.end_ms - c.start_ms for c in cuts)
    speech = last_end = 0
    has_dialogue = False
    for interval, _, text in evidence.turns:
        if interval.end_ms <= cuts[0].start_ms:
            continue
        if interval.start_ms >= cuts[-1].end_ms:
            break
        kept = _kept(interval, cuts)
        if not kept:
            continue
        has_dialogue = True
        if kept >= .7 * (interval.end_ms - interval.start_ms):
            lines.append(_compact(text))
            # Evidence.turns is chronological. Overlapping speakers share time.
            if interval.end_ms > last_end:
                speech += _kept(Span(max(last_end, interval.start_ms), interval.end_ms), cuts)
                last_end = interval.end_ms
    if has_dialogue:
        # A few shared words over a long visual sequence are weak evidence.
        return (lines if speech >= duration / 4 else []), None

    # Without speech, require the entire same detailed action AND its separate
    # evidence. A shared location, cast, title, or subject is never sufficient.
    if len(ids) == 1 and ids[0] in evidence.events:
        event = evidence.events[ids[0]]
        if _kept(event, cuts) >= .8 * (event.end_ms - event.start_ms):
            for window in evidence.catalog:
                for key, _, _, description, detail in window["events"]:
                    if key != ids[0] or description.endswith("…") or detail.endswith("…"):
                        continue
                    a, b = _compact(description), _compact(detail)
                    if _units(a) >= 48 and _units(b) >= 64 and a not in b and b not in a:
                        return [], (a, b)
    return [], None


def _matched_lines(lines, mask):
    # Count distinct substantial turns, not repeated shouts of the same line.
    offset = 0
    matched = set()
    for line in lines:
        end = offset + len(line)
        if (_units(line) >= 12 and len(set(line)) >= 5
                and sum(mask[offset:end]) >= .8 * len(line)):
            matched.add(line)
        offset = end
    return len(matched)


def _has_continuation(long_lines, long_mask, short_text):
    # Require a meaningful later line, not just a longer introduction, a
    # different transcript split, or a speaker repeating the same words.
    last = long_mask.rfind(b"\x01") + 1
    extra = 0
    offset = 0
    for line in long_lines:
        if offset >= last and len(set(line)) >= 5 and line not in short_text:
            size = _units(line)
            if size >= 12:
                extra += size
        offset += len(line)
    return extra >= 24


def _possible_coverage(a, b):
    # Every counted block has at least eight units, hence at least four
    # characters. Shared four-character substrings cover every such block,
    # ignoring order, so their union gives a safe upper bound before alignment.
    if len(a) > len(b):
        a, b = b, a
    grams = {b[i:i+4] for i in range(len(b) - 3)}
    count = end = 0
    for i in range(len(a) - 3):
        if a[i:i+4] in grams:
            count += i + 4 - max(end, i)
            end = i + 4
    return count / len(a)


def _replay(left, right, *, notice=False):
    required = 3 if notice else 2
    if min(len(left), len(right)) < required:
        return None
    # Compare the retained text in order, ignoring where each transcript
    # split a sentence. Exclude short incidental matches and runaway replies.
    a, b = "".join(left), "".join(right)
    shorter, longer = sorted((len(a), len(b)))
    # Only consider a notice when even a perfect containment cannot meet
    # the hard rule. The two routes never run SequenceMatcher on the same pair.
    partial = shorter < .65 * longer
    if not shorter or longer > 4096 or partial != notice:
        return None
    minimum = .9 if notice else .82
    if _possible_coverage(a, b) < minimum:
        return None
    mask_a, mask_b = bytearray(len(a)), bytearray(len(b))
    units = 0
    for i, j, length in SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks():
        size = _units(a[i:i+length])
        if size >= 8:
            mask_a[i:i+length] = mask_b[j:j+length] = b"\x01" * length
            units += size
    shared = sum(mask_a)
    coverage = shared / shorter
    if units < 48 or coverage < minimum:
        return None
    if notice:
        extra = (left, mask_a, b) if len(a) > len(b) else (right, mask_b, a)
        if not _has_continuation(*extra):
            return None
    elif shared / longer < .65:
        return None
    count = min(_matched_lines(left, mask_a), _matched_lines(right, mask_b))
    if count < required:
        return None
    reason = (f"至少 {count} 句对白重合，较长片段还有后续对白，建议复看" if notice
              else f"原语种对白中至少 {count} 句按相同顺序重复")
    return dict(reason=reason, matched_lines=count,
                coverage=round(coverage, 4), score=round(2 * shared / (len(a) + len(b)), 4))


def duplicate_event(evidence, event_ids, spans, chosen):
    """Return the strongest confirmed match, or None when evidence is weak.

    For dialogue, coverage is the shared fraction of the shorter transcript
    and score is the Dice coefficient over both ordered transcripts.
    """
    return _best_match(evidence, event_ids, spans, chosen, notice=False)


def overlap_notice(evidence, event_ids, spans, chosen):
    """Flag a replay followed by additional dialogue for review, never for rejection."""
    return _best_match(evidence, event_ids, spans, chosen, notice=True)


def _best_match(evidence, event_ids, spans, chosen, *, notice):
    if not chosen or not spans or not event_ids:
        return None
    lines, visual = _profile(evidence, event_ids, spans)
    best = None
    for item in chosen:
        other = item["event_ids"]
        if set(event_ids) == set(other) and all(k in evidence.events for k in event_ids):
            if notice:
                continue
            match = dict(reason="引用同一组剧情事件", matched_lines=0, coverage=1.0, score=1.0)
        else:
            cuts = [Span(**s) for s in (item.get("spans") or ())] or [Span(item["start_ms"], item["end_ms"])]
            prior, other_visual = _profile(evidence, other, cuts)
            if visual and visual == other_visual:
                if notice:
                    continue
                match = dict(reason="场景描述和具体动作证据均相同", matched_lines=0, coverage=1.0, score=1.0)
            else:
                match = _replay(lines, prior, notice=notice)
        if match and (best is None or match["score"] > best["score"]):
            best = dict(event_ids=list(event_ids), duplicate_of=list(other), **match)
    return best
