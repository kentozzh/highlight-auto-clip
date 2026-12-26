from copy import deepcopy

from clipper.media import Span
from clipper.selection import Ranking, Evidence
from clipper.priority import prioritize
from clipper.timeline import Timeline, Track
from scripts.compare_priority import compare


def fixture():
    tracks = [Track(number=i+1, start=i*60000, end=(i+1)*60000, width=64, height=48, audio=False, origin=0)
              for i in range(4)]
    layout = Timeline(ends=[t.end for t in tracks], tracks=tracks, subtitles=[], issues=[])
    intervals = [(0, 14000), (20000, 27000), (36000, 71000), (74000, 88000),
                 (90000, 105000), (120000, 145000), (160000, 175000), (185000, 239000)]
    record = dict(offset_ms=0, shots=[], scenes=[], dialogue=[])
    picks = []
    for i, (a, b) in enumerate(intervals, 1):
        text = f"Where did the document go number {i}?"
        record["scenes"].append(dict(span=dict(start_ms=a, end_ms=b), event=f"Talk {i}",
                                     evidence=text if i in (4, 6) else "They argue."))
        record["dialogue"].append(dict(span=dict(start_ms=a+1000, end_ms=a+2500), speaker="A", text=text))
        picks.append(dict(event_id=f"W0-S{i}", anchor_id=f"W0-D{i}", start_ms=a, end_ms=b))
    return layout, record, Ranking(highlights=picks)


def test_catalog_order_deprioritizes_unconfirmed_cross_episode_and_long_events_without_dropping_them():
    layout, record, ranking = fixture()
    old = deepcopy(ranking)
    evidence = Evidence([record], list(layout.runs()))
    revised, info = prioritize(ranking, evidence, layout)
    assert ranking == old
    assert [p.event_id for p in revised.highlights] == [f"W0-S{i}" for i in (4, 6, 1, 2, 5, 7, 3, 8)]
    assert info["deferred"] == info["corroborated"] == 2
    assert info["chronological"] == 8
    for candidate in revised.highlights:
        assert evidence.resolve(candidate) == evidence.resolve(next(p for p in old.highlights if p == candidate))


def test_keep_model_order_when_ranked_short_or_single_episode():
    layout, record, ranking = fixture()
    evidence = Evidence([record], [Span(0, 240000)])
    small = Ranking(highlights=ranking.highlights[:6])
    assert prioritize(small, evidence, layout) == (small, None)
    single = layout.model_copy(update={"ends": [240000], "tracks": [layout.tracks[0].model_copy(update={"end": 240000})]})
    assert prioritize(ranking, evidence, single) == (ranking, None)
    ranked = Ranking(highlights=ranking.highlights[::-1])
    assert prioritize(ranked, evidence, layout) == (ranked, None)


def test_order_replay_distinguishes_unseen_from_rejected_and_ignores_repairs():
    layout, record, ranking = fixture()
    verdict = dict(title="观点", matches_event=True, missing_payoff=False, broken_speech=False,
                   misleading=False, missing_referent=False, abrupt_audio=False, requires_backstory=False,
                   opening=4, conflict=5, ending=3, comment="ok")
    stages = {"merge": dict(data=layout.model_dump()), "narrative/0": dict(state="ready", data=record),
              "candidates": dict(data=ranking.model_dump()),
              "review/first": dict(state="ready", events=["W0-S1"], data={**verdict, "abrupt_audio": True}),
              "review/repair": dict(state="ready", events=["W0-S1"], data=verdict),
              "review/better": dict(state="ready", events=["W0-S4"], data=verdict)}
    result = compare(dict(batch="offline", stages=stages, count=2))
    assert result["original"]["reasons"] == {"abrupt_audio": 1}
    assert result["original"]["accepted_range"] == [0, 1]
    assert result["reordered"]["accepted_range"] == [1, 2]
    assert result["cloud_calls"] == 0
