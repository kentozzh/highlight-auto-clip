"""Check local episode splice levels, timing and recovery of old renders."""
from array import array
import math

import pytest

from clipper import audio_joins, timeline
from clipper.media import Span, probe
from conftest import ffmpeg


def _pcm(before, after):
    return ((array("f", [before]) * 25600) + (array("f", [after]) * 25600)).tobytes()


def test_requires_persistent_level_drop_and_a_speech_free_tail(monkeypatch):
    pcm = _pcm(.2, .02)
    monkeypatch.setattr(audio_joins, "_speech", lambda *args: [Span(-430, -200)])
    assert audio_joins._measure(pcm) is None
    monkeypatch.setattr(audio_joins, "_speech", lambda *args: [Span(-80, 480)])
    assert audio_joins._measure(pcm) is None
    monkeypatch.setattr(audio_joins, "_speech", lambda *args: [Span(160, 500)])
    ramp = audio_joins._measure(pcm)
    assert 96 <= ramp.duration_ms <= 144 and 0 < ramp.end_gain < .25
    assert audio_joins._measure(_pcm(.1, .08)) is None
    assert audio_joins._measure(_pcm(.02, .2)) is None
    assert audio_joins._measure(_pcm(.001, 0)) is None
    assert audio_joins._measure(pcm[:-4]) is None
    # A loud earlier phrase already quiet at the cut does not need a ramp.
    fading = array("f", pcm)
    fading[24960:25600] = array("f", [.015]) * 640
    assert audio_joins._measure(fading.tobytes()) is None


def test_mode_override_and_non_candidate_shortcuts(monkeypatch, tmp_path):
    monkeypatch.setenv("CLIPPER_AUDIO_JOINS", "legacy")
    assert timeline.audio_join_mode() == "legacy"
    assert timeline.audio_join_mode("adaptive") == "adaptive"
    with pytest.raises(ValueError, match="CLIPPER_AUDIO_JOINS"):
        timeline.audio_join_mode("invalid")
    first = timeline.Track(number=1, start=0, end=5000, origin=0, audio=True, width=64, height=48)
    second = first.model_copy(update={"number": 2, "start": 5000, "end": 10000})
    left = (first, Span(0, 2000))
    sources = [tmp_path / "one", tmp_path / "two"]
    monkeypatch.setattr(audio_joins, "_identity", lambda _: pytest.fail("unexpected probe"))
    for right in [(first, Span(2200, 4500)), (second, Span(0, 1000)),
                  (second.model_copy(update={"audio": False}), Span(0, 2200))]:
        assert not audio_joins.outgoing_filter(sources, left, right)


def _samples(path):
    return array("f", ffmpeg("-i", str(path), "-map", "0:a:0", "-ac", "1",
                             "-ar", "48000", "-f", "f32le", "-"))


def _level(samples, begin, end):
    region = samples[begin * 48:end * 48]
    return 10 * math.log10(sum(x*x for x in region) / len(region))


def test_actual_aac_splice_reduces_drop_without_moving_audio_or_touching_suffix(tmp_path, monkeypatch):
    sources = [tmp_path / "loud.mp4", tmp_path / "soft.mp4"]
    for i, source in enumerate(sources):
        ffmpeg("-f", "lavfi", "-i", "color=s=64x48:r=25:d=3",
               "-f", "lavfi", "-i", f"sine=frequency={440 + 220*i}:sample_rate=48000:duration=3",
               "-af", f"volume={2 if not i else .35}", "-output_ts_offset", "2.5",
               "-c:v", "libx264", "-c:a", "aac", str(source))
    clock = timeline.index_sources(sources)
    spans = [Span(0, 2000), Span(3000, 5000)]
    monkeypatch.setenv("CLIPPER_AUDIO_JOINS", "adaptive")
    initial = audio_joins._plan.cache_info()
    baseline = timeline.render_edit(sources, clock, spans, tmp_path / "legacy.mp4", audio_joins="legacy")
    assert audio_joins._plan.cache_info() == initial
    edited = timeline.render_edit(sources, clock, spans, tmp_path / "edited.mp4")
    suffix = timeline.render_edit(sources, clock, spans, tmp_path / "suffix.mp4", variant="prefixed")
    final = audio_joins._plan.cache_info()
    assert final.misses == initial.misses + 1 and final.hits == initial.hits + 1
    assert probe(baseline).frame_pts_ms == probe(edited).frame_pts_ms
    assert probe(edited).duration_ms == 4000 and probe(suffix).duration_ms == 7000
    old, new, full = map(_samples, [baseline, edited, suffix])
    assert len(new) == len(old)
    for window in (40, 100):
        def drop(pcm):
            return _level(pcm, 2000-window, 2000) - _level(pcm, 2000, 2000+window)

        assert abs(drop(new)) < abs(drop(old)) - 3
    for start, end in [(1700, 1800), (2010, 2100), (2500, 2600)]:
        assert _level(new, start, end) == pytest.approx(_level(old, start, end), abs=.35)
    assert _level(full, 1940, 2000) == pytest.approx(_level(new, 1940, 2000), abs=.35)
    assert _level(full, 4030, 4100) == pytest.approx(_level(full, 4200, 4300), abs=.35)
    # A normal episode change without a deletion bypasses the analysis.
    timeline.render_edit(sources, clock, [Span(0, 6000)], tmp_path / "continuous.mp4")
    assert audio_joins._plan.cache_info() == final
