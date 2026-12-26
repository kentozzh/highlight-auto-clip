import pytest

from scripts.compare_quality import _compare_cut


def _clip(start=2000, end=10000, added=0):
    return dict(event_ids=["e1"], anchor_id="d2", restored_ms=added,
                spans=[dict(start_ms=start, end_ms=5000), dict(start_ms=6000, end_ms=end)],
                duration_ms=end-start-1000)


def test_compare_counts_changes_to_both_ends_only():
    assert _compare_cut(_clip(), _clip(start=1000, end=9880, added=1000)) == (1000, 120)


@pytest.mark.parametrize("issue", ["start", "boundary", "anchor", "duration", "ending"])
def test_comparison_refuses_unaccounted_changes(issue):
    after = _clip()
    if issue == "start":
        after = _clip(start=1500)
    elif issue == "ending":
        after = _clip(end=9500)
    elif issue == "boundary":
        after["spans"][0]["end_ms"] += 200
        after["spans"][1]["start_ms"] += 200
    elif issue == "anchor":
        after["anchor_id"] = "different"
    else:
        after["duration_ms"] += 1
    with pytest.raises(ValueError):
        _compare_cut(_clip(), after)
