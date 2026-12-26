from copy import deepcopy

import pytest

from scripts.plan_runs import plan, simulate


def fixture(*durations):
    return dict(pairs=[dict(id=str(i), after=dict(kind="fresh", selected=3, target=3, state="completed",
                         qa=dict(verified=True), analysis=dict(complete=True),
                         delivery=dict(wall_seconds=d, start_local=f"2026-01-01T08:00:0{i}+08:00")))
                       for i, d in enumerate(durations)])


def test_launch_order_and_fixed_duration_replay():
    ref = fixture(8, 5, 11)
    trial = fixture(6, 5, 7)
    result = plan(ref, 2, trial)
    assert result["original"]["simulated_seconds"] == 16
    assert result["recommended"]["order"] == ["2", "0", "1"]
    assert result["recommended"]["simulated_seconds"] == 13
    assert result["recommended"]["slots"][-1]["start_seconds"] == 8
    assert result["replay"]["original"]["simulated_seconds"] == 12
    assert result["replay"]["recommended"]["simulated_seconds"] == 11
    assert plan(ref, 1)["recommended"]["order"] == ["0", "1", "2"]
    assert plan(ref, 4)["recommended"]["order"] == ["0", "1", "2"]


def test_keep_better_original_order():
    result = plan(fixture(3, 2, 2, 3, 2), 2)
    assert result["original"]["simulated_seconds"] == 6
    assert result["original"] == result["recommended"]


@pytest.mark.parametrize("change", [dict(kind="offline"), dict(state="partial"), dict(selected=1),
                                     dict(qa=dict(verified=False)), dict(analysis=dict(complete=False))])
def test_skip_ineligible_history(change):
    ref = fixture(3, 5)
    ref["pairs"][0]["after"].update(change)
    with pytest.raises(ValueError):
        plan(ref, 2)


def test_invalid_runs():
    ref = fixture(1, 4)
    duplicated = deepcopy(ref)
    duplicated["pairs"][1]["id"] = "0"
    for item in (duplicated, fixture(), fixture(float("nan")), fixture(-1)):
        with pytest.raises(ValueError):
            plan(item, 2)
    with pytest.raises(ValueError):
        plan(ref, 2, fixture(1))
    with pytest.raises(ValueError):
        simulate(["0"], {"0":1}, 0)
