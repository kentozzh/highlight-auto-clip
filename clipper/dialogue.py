"""Repair compressed dialogue timestamps only when scene quotations corroborate the scale."""
from collections import Counter
from statistics import median
import unicodedata

from .narrative import MAX_EVIDENCE_CHARS


def _compact(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def _correction(window):
    duration = window.get("duration_ms", 0)
    lines = window["dialogue"]
    scenes = window["scenes"]
    if duration < 30_000 or len(lines) < 8 or len(scenes) < 3:
        return None
    # An unrelated continuation can supply false quotations. Truncating it
    # could also conceal a duplicate, making an ambiguous quote look unique.
    if any(len(s["evidence"]) > MAX_EVIDENCE_CHARS for s in scenes):
        return None
    spans = [(line["span"]["start_ms"], line["span"]["end_ms"]) for line in lines]
    last = max(b for _, b in spans)
    # normalize_units already covers seconds ending within the window.
    # Some replies use seconds AND run a few percent past the window end.
    drift = duration + 999 < last * 1000 <= duration * 1.10
    factor = duration / last if drift else 10
    if not drift and not .85 * duration <= last * factor <= duration:
        return None
    if (any(not 0 <= a < b for a, b in spans)
            or any(a > c for (a, _), (c, _) in zip(spans, spans[1:]))
            or median(b-a for a, b in spans) > (10 if drift else 550)):
        return None
    # Dense dialogue near the start of a mostly silent window is legitimate.
    # Require several unique lines quoted in distinct, independently timed
    # scenes. A scene summary or a repeated interjection is insufficient.
    texts = [_compact(line["text"]) for line in lines]
    counts = Counter(texts)
    quotes = [_compact(s["evidence"]) for s in scenes]
    matched = set()
    before = after = misses = 0
    for text, (a, b) in zip(texts, spans):
        if len(text) < 12 or counts[text] != 1:
            continue
        indices = [i for i, quote in enumerate(quotes) if text in quote]
        if len(indices) != 1:
            continue
        i = indices[0]
        scene = scenes[i]["span"]
        start, end = scene["start_ms"], scene["end_ms"]
        if not 0 <= start < end <= duration:
            return None
        mid = (a + b) / 2
        before += start <= mid < end
        if not start <= mid * factor < end:
            if not drift or max(start - mid * factor, mid * factor - end) > 5000:
                return None  # Do not scale a mixture of clocks.
            misses += 1
            continue
        after += 1
        matched.add(i)
    if after < 5 or len(matched) < 3 or before * 5 > after or misses * 4 > after:
        return None
    return dict(offset_ms=window["offset_ms"], factor=factor, lines=len(lines),
                original_end_ms=last, corrected_end_ms=round(last * factor),
                quoted_scenes=len(matched), matches_before=before, matches_after=after,
                unmatched_quotes=misses)


def calibrate_dialogue(records):
    """Build the ranking view without modifying model checkpoints or line IDs."""
    windows, repairs = [], []
    for record in records:
        repair = _correction(record)
        if repair:
            factor = repair["factor"]
            lines = [{**line, "span": {k: round(line["span"][k] * factor) for k in ("start_ms", "end_ms")}}
                     for line in record["dialogue"]]
            record = {**record, "dialogue": lines}
            repairs.append(repair)
        windows.append(record)
    return windows, repairs
