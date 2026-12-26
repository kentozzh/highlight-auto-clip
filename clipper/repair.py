"""Avoid a second screening only when it leaves a specific rejection unresolved."""
import re

from .dialogue import _compact
from .media import Span
from .pacing import Edit
from .selection import Evidence, Screening


_END = re.compile(r"片尾|结尾|末尾|收尾|最后一句|最后画面|最后一幕")
_SOUND_CUT = re.compile(
    r"(?:音频|声音|音乐|配乐|旁白|对白|台词|话音|语音|音轨|人声|最后一句)"
    r"([^，,。！？；\n]{0,36}?)(?:切断|截断|中断|突断|戛然而止|硬切|切掉)"
)
_QUOTE = re.compile(r'“([^”]{1,90})”|"([^"]{1,90})"|‘([^’]{1,90})’')


def _tail_complaint(comment):
    # The reviewer also describes the opening hook and the ending beat on
    # perfectly good clips. A mention of either alone does not locate a fault.
    for sentence in re.split(r"[。！？；\n]", comment):
        end = _END.search(sentence)
        if not end:
            continue
        tail = sentence[end.start():]
        if re.search(r"开头|片头|开场|起始|开篇|未见|没有|并非|并未|不存在|无明显|爆音|过载|削波", tail):
            continue
        cut = _SOUND_CUT.search(tail)
        if cut and not re.search(r"画面|镜头|场景|未|没|无|不|并非", cut.group(1)):
            return tail[:cut.end()]
    return None


def _still_in_line(complaint, old, new, evidence):
    # Transcript timestamps alone are coarse. Require the exact quoted
    # opening of ONE sentence at the old cut, with substantial speech left.
    quotes = [_compact(m.group(m.lastindex)) for m in _QUOTE.finditer(complaint)]
    if len(quotes) != 1 or len(quotes[0]) < 5:
        return False
    turns = [(s, text) for s, _, text in evidence.turns if s.start_ms < new < s.end_ms]
    if len(turns) != 1:
        return False
    span, text = turns[0]
    words = _compact(text)
    return (abs(span.start_ms - old) <= 350
            and new - span.start_ms >= 600 and span.end_ms - new >= 800
            and words.startswith(quotes[0]) and words != quotes[0]
            and not re.search(r"[.!?。！？；;…]", text.rstrip(" .!?。！？")))


def focus_repair(verdict: Screening, previous: Edit, proposed: Span) -> Span:
    """A single localized audio fault need not change the opposite edge."""
    if (verdict.rejection_reasons != ["abrupt_audio"] or not verdict.audio_issue
            or len(previous.spans) != 1 or previous.removals or previous.restored_ms):
        return proposed
    old = previous.spans[0]
    if (verdict.audio_issue.position == "end" and old.end_ms < proposed.end_ms
            and proposed.start_ms < old.start_ms):
        return Span(old.start_ms, proposed.end_ms)
    if (verdict.audio_issue.position == "start" and proposed.start_ms < old.start_ms
            and old.end_ms < proposed.end_ms):
        return Span(proposed.start_ms, old.end_ms)
    return proposed


def _new_incomplete_turn(old, new, evidence, continues):
    if not continues or not 600 <= new - old <= 5000:
        return False
    lines = [s for s, _, text in evidence.turns if s.start_ms < new < s.end_ms and text.strip()]
    if len(lines) != 1:
        return False
    line = lines[0]
    return (old <= line.start_ms <= new - 600 and line.end_ms - new >= 800 and continues(new))


def skip_reason(verdict: Screening, previous: Edit, proposed: Edit, evidence: Evidence,
                *, ends=(), continues=None) -> str | None:
    """A nonempty result keeps the rejection in force. None leaves normal review intact."""
    if verdict.rejection_reasons != ["abrupt_audio"]:
        return None
    before, after = previous.spans, proposed.spans
    if len(before) != 1 or len(after) != 1:
        return None
    old, new = before[0], after[0]
    if _new_incomplete_turn(old.end_ms, new.end_ms, evidence, continues):
        return "cut_into_next_line"
    issue = verdict.audio_issue
    if issue and issue.position == "start":
        if (old.start_ms == new.start_ms and old.end_ms != new.end_ms
                and min(old.end_ms, new.end_ms) - old.start_ms >= 3000
                and previous.attenuation_db == proposed.attenuation_db):
            return "unchanged_audio_start"
        return None
    if issue and issue.position == "join":
        joins = [t for t in ends if old.start_ms < t < old.end_ms]
        if (len(joins) == 1 and joins == [t for t in ends if new.start_ms < t < new.end_ms]
                and max(old.start_ms, new.start_ms) + 3000 <= joins[0] <= min(old.end_ms, new.end_ms) - 3000
                and previous.attenuation_db == proposed.attenuation_db):
            return "unchanged_audio_join"
        return None
    if previous.tail_fade_ms != proposed.tail_fade_ms or previous.tail_hold_ms != proposed.tail_hold_ms:
        return None
    if issue and issue.position == "unknown":
        return None
    # A new gain can address overload even at the exact same out point.
    # Preserve the legacy comment-only checks for confirmed timing defects.
    if issue and previous.attenuation_db != proposed.attenuation_db:
        return None
    complaint = issue.evidence if issue else _tail_complaint(verdict.comment)
    if complaint is None:
        return None
    # Headroom may change with the new opening. Constant gain still leaves
    # the end point and the envelope of an abrupt cutoff untouched.
    if (old.end_ms == new.end_ms and old.start_ms != new.start_ms
            and old.end_ms - max(old.start_ms, new.start_ms) >= 3000):
        return "unchanged_audio_tail"
    if new.end_ms > old.end_ms and _still_in_line(complaint, old.end_ms, new.end_ms, evidence):
        return "incomplete_last_line"
    return None
