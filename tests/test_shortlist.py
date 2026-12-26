"""First-pass changes affect the trial order, never the eventual quality gate."""
from copy import deepcopy
import json

from clipper.media import Span
from clipper.selection import Evidence, Shortlist, Ranking
from clipper.shortlist import rank_for_screening
from clipper.timeline import Timeline, Track


def setup_catalog():
    ends = [60000, 120000, 180000, 240000]
    tracks = [Track(number=i+1, start=i*60000, end=end, width=64, height=48, audio=True, origin=0)
              for i, end in enumerate(ends)]
    timeline = Timeline(ends=ends, tracks=tracks, subtitles=[], issues=[])
    spans = [(32000, 102000), (0, 12000), (113000, 148000), (150000, 180000),
             (186000, 193000), (195000, 210000), (211000, 239000)]
    record = dict(offset_ms=0, shots=[], dialogue=[], scenes=[])
    rows = []
    for n, (a, b) in enumerate(spans, 1):
        record["scenes"].append(dict(span=dict(start_ms=a, end_ms=b), event=f"Event {n}", evidence="A reply."))
        rows.append(dict(event_id=f"W0-S{n}", anchor_id=f"W0-S{n}", start_ms=a, end_ms=b))
    record["dialogue"].append(dict(span=dict(start_ms=230000, end_ms=239000), speaker="B", text="What now?"))
    rows[-1]["anchor_id"] = "W0-D1"
    return Evidence([record], [Span(0, ends[-1])]), timeline, Ranking(highlights=rows, shortage_reason="end")


def test_first_two_and_tied_picks_keep_order_and_all_intervals_survive():
    e, timeline, ranking = setup_catalog()
    saved = deepcopy(ranking)
    changed, stats = rank_for_screening(ranking, e, timeline)
    assert ranking == saved
    assert changed.shortage_reason == "end"
    assert [p.event_id for p in changed.highlights] == [f"W0-S{n}" for n in [1, 2, 4, 6, 3, 5, 7]]
    assert stats["order"][0]["risks"] == ["episode_join", "length"]
    assert stats["order"][-1]["risks"] == ["unanswered"]
    assert stats["moved"] == 4
    for p in changed.highlights:
        assert p in saved.highlights


def test_small_or_invalid_shortlists_keep_original_order():
    e, timeline, ranking = setup_catalog()
    small = Ranking(highlights=ranking.highlights[:5])
    assert rank_for_screening(small, e, timeline) == (small, None)
    ranking.highlights[-1].anchor_id = "missing"
    assert rank_for_screening(ranking, e, timeline) == (ranking, None)


def test_model_receives_duration_and_crossing_hints_but_cannot_supply_a_cut():
    e, timeline, _ = setup_catalog()

    class Model:
        def ask(self, prompt, media, schema):
            assert schema is Shortlist and not media
            self.catalog = json.loads(prompt.splitlines()[-1])
            return schema.model_validate({"highlights": [
                dict(event_id="W0-S3", start_ms=0, end_ms=8000)]})

    model = Model()
    new = e.plan(2, timeline.ends, model, standalone=True)
    assert model.catalog[2]["seconds"] == 35 and model.catalog[2]["episode_join"] is True
    assert "episode_join" not in model.catalog[3]
    old = e.plan(2, timeline.ends, model)
    assert "seconds" not in model.catalog[2]
    assert new == old
    assert e.resolve(new.highlights[0]).span == Span(113000, 148000)
