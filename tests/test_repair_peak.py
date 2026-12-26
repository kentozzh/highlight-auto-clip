import pytest

from scripts.repair_peak import _level, _PEAK


def output(value):
    return dict(passed=True, decoded=True, errors=[], true_peak_dbtp=value,
                warnings=[_PEAK] if value >= 0 else [])


def test_both_versions_use_the_larger_measured_peak():
    assert _level(2, dict(highlight=output(.8), prefixed=output(.8))) == 4
    assert _level(0, dict(highlight=output(-3), prefixed=output(1.2))) == 3
    assert _level(1, dict(highlight=output(0), prefixed=output(-2))) == 2


@pytest.mark.parametrize("change", [
    dict(passed=False), dict(decoded=False), dict(errors=["decode"]), dict(warnings=[]),
    dict(warnings=[_PEAK, "black_tail"]), dict(true_peak_dbtp=float("nan")),
    dict(true_peak_dbtp=None), dict(true_peak_dbtp=False),
])
def test_never_mask_a_different_failure(change):
    with pytest.raises(ValueError):
        _level(1, dict(highlight=dict(output(.1), **change), prefixed=output(-3)))


def test_no_unnecessary_or_excessive_attenuation():
    with pytest.raises(ValueError):
        _level(3, dict(highlight=output(-2), prefixed=output(-.1)))
    with pytest.raises(ValueError):
        _level(6, dict(highlight=output(0), prefixed=output(-.1)))
    with pytest.raises(ValueError):
        _level(2, dict(prefixed=output(1)))
