"""Select an episode highlight by independently screening rendered edits."""
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import BaseModel, Field

from .media import Span, export
from .model import Model
from .narrative import Narrative, Scene


class Proposal(BaseModel):
    scene_ids: list[str]
    start_ms: int
    end_ms: int
    omissions: list[Span] = Field(default_factory=list)


class Slate(BaseModel):
    proposals: list[Proposal]


class Review(BaseModel):
    broken_speech: bool
    misleading: bool
    missing_referent: bool
    abrupt_audio: bool
    requires_backstory: bool
    opening: int = Field(ge=0, le=5)
    conflict: int = Field(ge=0, le=5)
    ending: int = Field(ge=0, le=5)
    comment: str

    @property
    def broken(self):
        return self.broken_speech or self.misleading or self.missing_referent or self.abrupt_audio


class Candidate(BaseModel):
    evidence: list[Scene]
    continuous: Span
    spans: list[Span]
    review: Review
    continuous_review: Review | None = None
    pruned_review: Review | None = None
    pruned_spans: list[Span] | None = None
    repaired_review: Review | None = None
    repaired_span: Span | None = None
    first_review: Review | None = None
    first_spans: list[Span] | None = None


class Decision(BaseModel):
    spans: list[Span]
    labels: list[str]
    candidates: list[Candidate]
    reason: str


def _edge(point, start, narrative):
    lines = [line.span for line in narrative.dialogue]
    # Expand an intersected utterance, including overlapping voices.
    while crossing := [s for s in lines if s.start_ms < point < s.end_ms]:
        point = min(s.start_ms for s in crossing) if start else max(s.end_ms for s in crossing)
    anchors = {v for shot in narrative.shots for v in (shot.start_ms, shot.end_ms)}
    anchors.update(s.start_ms if start else s.end_ms for s in lines)
    safe = [v for v in anchors if abs(v-point) <= 350 and
            not any(s.start_ms < v < s.end_ms for s in lines)]
    return min(safe, key=lambda v: (abs(v-point), v)) if safe else point


def _edit(proposal, narrative, scenes):
    low = min(s.span.start_ms for s in scenes)
    high = max(s.span.end_ms for s in scenes)
    # Scene estimates can omit a lead-in or reaction. Keep nearby proposal handles.
    left = max(0, low - 1500, proposal.start_ms)
    right = min(narrative.duration_ms, high + 1500, proposal.end_ms)
    if right <= left or right <= low or left >= high:
        left, right = low, high
    continuous = Span(_edge(left, True, narrative), _edge(right, False, narrative))
    if continuous.end_ms <= continuous.start_ms:
        continuous = Span(low, high)
    spans = []
    cursor = continuous.start_ms
    for gap in sorted(proposal.omissions, key=lambda s: s.start_ms):
        if not cursor < gap.start_ms < gap.end_ms < continuous.end_ms:
            continue
        before = _edge(gap.start_ms, False, narrative)
        after = _edge(gap.end_ms, True, narrative)
        if cursor + 350 <= before < after <= continuous.end_ms - 350:
            spans.append(Span(cursor, before))
            cursor = after
    return continuous, [*spans, Span(cursor, continuous.end_ms)]


_PLAN = """Act as a short drama editor. Find 1-3 DISTINCT events with a clear cold open,
readable conflict and a reveal, unresolved choice or silent reaction that earns the end.
Merge coverage of the same event; cite existing scene_ids. Retain necessary setup and
reaction. Estimate natural start_ms/end_ms on the SOURCE timeline from dialogue, shot
and pause evidence. About 20 seconds is a soft reference only for equally strong edits.
Let a complete exchange or reaction determine natural boundaries, shorter or longer. Suggest interior omissions only for dispensable
repetition or dead time, keeping original order, antecedents, speech and musical continuity.
If every event depends on earlier episodes, choose the most understandable continuous event.
Episode record:
"""

_SCREEN = """Watch and listen to this clip once as a first-time viewer. Judge only what is
visible and audible. Identify clipped words, deceptive joins, missing referents, sudden
soundtrack jumps, or essential unexplained backstory. Score opening pull, understandable
conflict, and desire to keep watching at the ending, each from 0 (absent) to 5 (strong).
In comment cite concrete sights and sounds, especially at the opening, joins and ending."""


def _quality(r):
    return (not r.broken, not r.requires_backstory, r.opening + r.conflict + r.ending)


def _rank(candidate):
    duration = sum(span.end_ms - span.start_ms for span in candidate.spans)
    return (*_quality(candidate.review), -len(candidate.spans), -abs(duration - 20000))


def select_highlight(source: Path, narrative: Narrative, model: Model, workdir: Path) -> Decision:
    if not narrative.scenes:
        raise ValueError("No scene evidence to edit")
    slate = model.ask(_PLAN + narrative.model_dump_json(), [], Slate)
    scenes = {s.id: s for s in narrative.scenes}
    seen = set()
    candidates = []
    workdir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory() as directory:
        preview = Path(directory) / "screen.mp4"

        def screen(spans):
            export(source, spans, "highlight", preview, prefer_nvenc=False)
            return model.ask(_SCREEN, [preview], Review)

        proposals = list(slate.proposals)
        first = narrative.scenes[0]
        fallback = Proposal(scene_ids=[first.id], **vars(first.span))
        for proposal in [*proposals, fallback]:
            if proposal is fallback and candidates:
                break
            ids = frozenset(i for i in proposal.scene_ids if i in scenes)
            if not ids or ids in seen:
                continue
            seen.add(ids)
            evidence = [s for s in narrative.scenes if s.id in ids]
            continuous, spans = _edit(proposal, narrative, evidence)
            review = screen(spans)
            candidate = Candidate(evidence=evidence, continuous=continuous, spans=spans, review=review)
            candidate.continuous_review = review
            if len(spans) > 1:
                candidate.pruned_spans, candidate.pruned_review = spans, review
                candidate.first_spans, candidate.first_review = spans, review
                candidate.continuous_review = screen([continuous])
                if (review.broken or review.requires_backstory or
                        _quality(review) <= _quality(candidate.continuous_review)):
                    candidate.spans = [continuous]
                    candidate.review = candidate.continuous_review
            candidates.append(candidate)
            if len(candidates) == 3:
                break
        if all(c.review.broken for c in candidates):
            for candidate in candidates:
                # A continuous edit can still start mid-exchange or end before the
                # response. Reopen the complete evidenced scene for one screening.
                left = min(s.span.start_ms for s in candidate.evidence)
                right = max(s.span.end_ms for s in candidate.evidence)
                corrected = Span(_edge(left, True, narrative), _edge(right, False, narrative))
                if corrected.start_ms < corrected.end_ms and corrected != candidate.continuous:
                    candidate.repaired_span = corrected
                    candidate.repaired_review = screen([corrected])
                    if candidate.first_review is None:
                        candidate.first_spans = candidate.spans
                        candidate.first_review = candidate.review
                    if _quality(candidate.repaired_review) >= _quality(candidate.review):
                        candidate.spans = [corrected]
                        candidate.review = candidate.repaired_review
    winner = max(candidates, key=_rank)
    review = winner.review
    labels = ["建议复看"] if review.broken or review.requires_backstory else []
    return Decision(spans=winner.spans, labels=labels, candidates=candidates, reason=review.comment)
