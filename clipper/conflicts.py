"""Prioritize independent exchanges and flag repeated beats on adjacent cuts."""
import re
import unicodedata

from .event_similarity import _compact, _units
from .media import Span


def _tokens(text, *, han_phrase=4):
    # Match long phrases within individual turns. A bag of repeated names
    # or a similar location cannot establish a common conflict.
    text = unicodedata.normalize("NFKC", text).casefold()
    terms, phrases = set(), set()
    for run in re.findall(r"[\u3400-\u9fff]+", text):
        terms.update(run[i:i+2] for i in range(len(run)-1))
        phrases.update(run[i:i+han_phrase] for i in range(len(run)-han_phrase+1))
    words = re.findall(r"[^\W\d_\u3400-\u9fff]+", text)
    terms.update(w for w in words if len(w) >= 4)
    phrases.update(tuple(words[i:i+5]) for i in range(len(words)-4))
    return terms, phrases


def _profile(evidence, spans, margin=0):
    terms, phrases, turns = set(), set(), []
    for s, _, text in evidence.turns:
        if s.start_ms >= spans[-1].end_ms + margin:
            break
        if not any(c.start_ms-margin <= s.start_ms < s.end_ms <= c.end_ms+margin for c in spans):
            continue
        t, p = _tokens(text, han_phrase=10)
        terms.update(t)
        phrases.update(p)
        turns.append(_compact(text))
    return terms, phrases, turns


def _adjacent(left, right):
    a, b = sorted((left, right), key=lambda spans: spans[0].start_ms)
    return 0 <= b[0].start_ms - a[-1].end_ms <= 12_000


def _shared(a, b):
    return len(a[0] & b[0]) >= 4 and not a[1].isdisjoint(b[1])


def _nearby_echo(left, right):
    # With short gaps, both 2.5 s handles could borrow the same line. Fall
    # back to complete turns inside the nominations in that case.
    a, b = sorted((left, right), key=lambda item: item[0].start_ms)
    gap = b[0].start_ms - a[0].end_ms
    if not 0 <= gap <= 12_000:
        return False
    return _shared(a[1], b[1]) if gap < 5000 else _shared(a[2], b[2])


def _continues(evidence, left, right):
    """A continuous scene can change its outcome without replaying a whole sentence."""
    (a, x), (b, y) = sorted((left, right), key=lambda item: item[1].start_ms)
    if not 0 <= y.start_ms-x.end_ms <= 750 or a.partition("-")[0] != b.partition("-")[0]:
        return False
    events = {row[0]: row[3] for w in getattr(evidence, "catalog", []) for row in w["events"]
              if row[0] in (a, b)}
    if not re.match(r"(?:still (?:standing|holding|sitting|facing|at|in|on|among)\b|"
                    r"continuing (?:the|their|his|her)\b|in the same\b)", events.get(b, ""), re.I):
        return False
    # Character IDs are local to a single story window. Require the same
    # speaker in both clips and a two-word phrase repeated near the seam.
    def cues(span, head):
        actors, phrases = set(), set()
        for line, actor, text in evidence.turns:
            if not span.start_ms <= line.start_ms < line.end_ms <= span.end_ms:
                continue
            actors.add(actor)
            if (line.start_ms-span.start_ms if head else span.end_ms-line.end_ms) > 12000:
                continue
            words = re.findall(r"[^\W\d_]+", text.casefold())
            phrases.update((u,v) for u,v in zip(words, words[1:]) if min(len(u),len(v)) >= 4)
        return actors, phrases

    actors, words = cues(x, False)
    others, repeated = cues(y, True)
    return bool(actors & others and words & repeated)


def defer_conflicts(ranking, evidence):
    """Stable, reversible ordering only. Nearby dialogue may move during alignment."""
    independent, deferred, prior = [], [], []
    for pick in ranking.highlights:
        candidate = evidence.resolve(pick)
        if not candidate or len(candidate.events) != 1:
            independent.append(pick)
            continue
        spans = (candidate.span,)
        profile = (candidate.span, _profile(evidence, spans), _profile(evidence, spans, margin=2500))
        if any(key != pick.event_id and (_nearby_echo(other, profile) or
               _continues(evidence, (key, other[0]), (pick.event_id, candidate.span))) for key, other in prior):
            deferred.append(pick)
        else:
            independent.append(pick)
            prior.append((pick.event_id, profile))
    if not deferred:
        return ranking, None
    return (ranking.model_copy(update={"highlights": independent + deferred}),
            {"deferred": [p.event_id for p in deferred]})


def _reviewed(row):
    beats = (row.get("review") or {}).get("beats") or {}
    conflict, ending = beats.get("conflict_evidence"), beats.get("ending_evidence")
    if not conflict or not ending or len(row.get("event_ids") or []) != 1:
        return None
    spans = [Span(**s) for s in row.get("spans") or []]
    if not spans and "start_ms" in row and "end_ms" in row:
        spans = [Span(row["start_ms"], row["end_ms"])]
    if not spans or not _compact(ending):
        return None
    return spans, _tokens(conflict), _compact(ending)


def find_conflict(evidence, row, chosen):
    """Use only retained turns and two independent reviews. Never infer from titles."""
    current = _reviewed(row)
    if not current or not chosen:
        return None
    spans, conflict, ending = current
    profile = _profile(evidence, spans)
    best = None
    for other in chosen:
        prior = _reviewed(other)
        if (not prior or row["event_ids"] == other["event_ids"]
                or not _adjacent(spans, prior[0])):
            continue
        earlier = _profile(evidence, prior[0])
        if not _shared(conflict, prior[1]) or not _shared(profile, earlier):
            if (not best and len(spans) == len(prior[0]) == 1
                    and _continues(evidence, (row["event_ids"][0], spans[0]),
                                   (other["event_ids"][0], prior[0][0]))):
                best = dict(event_ids=row["event_ids"], duplicate_of=other["event_ids"],
                            action="compare", score=0, reason="同一场景中的相邻回应，建议按剧情顺序复看")
            continue
        # Even the same demand and object can lead to a different reply.
        # Only suppress a repeated conclusion with matching substantial lines.
        repeated = {t for t in set(profile[2]) & set(earlier[2]) if _units(t) >= 24}
        same = (len(repeated) >= 2 and profile[2][-1] == earlier[2][-1] in repeated
                and 4 * sum(map(_units, repeated)) >= 3 * max(
                    sum(map(_units, turns)) for turns in (profile[2], earlier[2]))
                and ending == prior[2] and _units(ending) >= 32)
        common = len(conflict[0] & prior[1][0])
        score = round(2 * common / (len(conflict[0]) + len(prior[1][0])), 3)
        match = dict(event_ids=row["event_ids"], duplicate_of=other["event_ids"],
                     action="skip" if same else "compare", score=score,
                     reason="相邻片段重复了同一冲突、对白和收尾动作" if same else
                            "相邻片段涉及同一冲突，建议对照两段的结局")
        if same:
            return match
        if not best or score > best["score"]:
            best = match
    return best
