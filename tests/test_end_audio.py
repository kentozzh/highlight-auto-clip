"""Offline cases for guarded endings, level reserve and prefixed delivery."""
from array import array
import math
from subprocess import TimeoutExpired

import pytest

from clipper import end_audio, timeline
from clipper.media import Span, _tail_filter, export, probe
from conftest import ffmpeg


def _pcm(level=.1):
    return array("f", [level]) * ((3200 + 96) * 16)


class Detector:
    def __init__(self, onset=None):
        self.onset = onset

    def reset(self):
        self.at = -3200

    def process(self, frame):
        assert len(frame) == 512 * 4
        pos = self.at
        self.at += 32
        return .4 if pos == self.onset else 0.0


def test_tail_requires_sustained_energy_and_protects_even_a_single_voice_frame(monkeypatch):
    detector = Detector()
    monkeypatch.setattr(end_audio, "_detector", lambda: detector)
    bed = _pcm()
    assert 96 <= end_audio._measure(bed.tobytes()) <= 144
    assert end_audio._measure(_pcm(.7).tobytes()) == 144
    assert not end_audio._measure(_pcm(.01).tobytes())
    assert not end_audio._measure(bed.tobytes()[:-4])
    for onset in (-384, -224, -32, 0, 64):
        detector.onset = onset
        assert end_audio._measure(bed.tobytes()) == 0
    detector.onset = -1024
    assert end_audio._measure(bed.tobytes()) > 0
    for level, duration in ((.03, 40), (.001, 20), (.6, 100), (math.nan, 50)):
        samples = _pcm()
        samples[(3200-duration)*16:3200*16] = array("f", [level]) * (duration*16)
        assert end_audio._measure(samples.tobytes()) == 0


def _layout():
    return timeline.Timeline(ends=[8000, 16000], issues=[], subtitles=[], tracks=[
        timeline.Track(number=i+1, start=i*8000, end=(i+1)*8000, origin=120+i,
                       audio=True, width=64, height=48) for i in range(2)])


def test_last_retained_piece_cache_and_fallback(monkeypatch, tmp_path):
    tl = _layout()
    src = [tmp_path / "a", tmp_path / "b"]
    for p in src:
        p.write_bytes(b"audio")
    calls = []

    def audio(source, start, length):
        calls.append((source, start, length))
        return _pcm().tobytes()

    monkeypatch.setattr(end_audio, "_audio", audio)
    monkeypatch.setattr(end_audio, "_detector", Detector)
    for spans in ([Span(3000, 12000)], [Span(1000, 5000), Span(8500, 12000)]):
        assert end_audio.tail_fade_ms(src, tl, spans) >= 96
    assert calls == [(src[1], 121 + 4000 - 3200, 3296)]
    assert not end_audio.tail_fade_ms(src, tl, [Span(9000, 12000)])
    tl.tracks[-1].audio = False
    assert not end_audio.tail_fade_ms(src, tl, spans)
    tl.tracks[-1].audio = True
    src[1].write_bytes(b"replacement")
    assert end_audio.tail_fade_ms(src, tl, spans)
    assert len(calls) == 2

    def missing(*args):
        raise TimeoutExpired("ffmpeg", 1)

    monkeypatch.setattr(end_audio, "_audio", missing)
    assert not end_audio.tail_fade_ms(src, tl, [Span(8000, 13000)])


@pytest.mark.parametrize("peak,expected", [(0, 0), (2, 4), (5, 6)])
def test_extra_headroom_only_when_crossing_an_episode_and_restarting(monkeypatch, tmp_path, peak, expected):
    files = [tmp_path / "one", tmp_path / "two"]
    for p in files:
        p.write_bytes(b"test")
    monkeypatch.setattr(end_audio, "_peak_headroom", lambda *a: peak)
    tl = _layout()
    spans = (Span(4500, 13000),)
    assert end_audio.headroom_db(files, tl, spans, prefixed=True) == expected
    assert end_audio.headroom_db(files, tl, spans) == peak
    assert end_audio.headroom_db(files, tl, (Span(1000, 5000),), prefixed=True) == peak


def test_true_peak_cache_covers_prefix_but_never_other_skipped_audio(monkeypatch, tmp_path):
    src = [tmp_path / "a", tmp_path / "b"]
    for p in src:
        p.write_bytes(b"fixture")
    calls = []

    def reserve(path, origin, part):
        calls.append((path, origin, part))
        return 3 if part.end_ms == 8000 else 2

    monkeypatch.setattr(end_audio, "_peak_headroom", reserve)
    tl = _layout()
    cuts = [Span(500, 2000), Span(3000, 4100), Span(8200, 12500)]
    for _ in range(2):
        assert end_audio.headroom_db(src, tl, cuts, prefixed=True) == 3
    assert calls == [(src[0], 120, Span(0, 8000)), (src[0], 120, cuts[0]),
                     (src[0], 120, cuts[1]), (src[1], 121, Span(200, 4500))]
    assert end_audio.headroom_db(src, tl, cuts) == 2
    assert len(calls) == 4
    src[1].write_bytes(b"new")

    def failed(*args):
        raise ValueError("missing peak")

    monkeypatch.setattr(end_audio, "_peak_headroom", failed)
    assert end_audio.headroom_db(src, tl, cuts, prefixed=True) == 3
    assert end_audio.headroom_db(src, tl, cuts[-1:]) == 0


@pytest.mark.parametrize("episode,cut,expected", [(2, 5, 5), (5, 2, 5), (2, None, 2), (None, 5, 5)])
def test_full_episode_cannot_mask_a_louder_restarted_cut(monkeypatch, tmp_path, episode, cut, expected):
    source = tmp_path / "audio"
    source.write_bytes(b"fixture")

    def reserve(path, origin, part):
        level = episode if part == Span(0, 8000) else cut
        if level is None:
            raise ValueError("missing peak")
        return level

    monkeypatch.setattr(end_audio, "_peak_headroom", reserve)
    assert end_audio.headroom_db([source], _layout(), (Span(1200, 6000),), prefixed=True) == expected


@pytest.mark.parametrize("value", [-1, True, 10.5, 145, 999])
def test_invalid_release_never_reaches_encoder(value):
    with pytest.raises(ValueError):
        _tail_filter(Span(20, 820), value, True)
    with pytest.raises(ValueError):
        _tail_filter(Span(20, 120), 110, True)
    with pytest.raises(ValueError):
        _tail_filter(Span(20, 320), 110, False)


def _samples(path):
    return array("f", ffmpeg("-i", str(path), "-map", "0:a:0", "-ac", "1",
                             "-ar", "48000", "-f", "f32le", "-"))


def _level(samples, begin, end):
    region = samples[begin * 48:end * 48]
    return 10 * math.log10(sum(x*x for x in region) / len(region))


@pytest.mark.parametrize("cross_episode", [False, True])
@pytest.mark.parametrize("release", [120, 640])
def test_fade_keeps_media_clock_and_does_not_continue_into_full_episode(tmp_path, cross_episode, release):
    source = tmp_path / "tone.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=s=64x48:r=25:d=5",
           "-f", "lavfi", "-i", "sine=frequency=530:sample_rate=48000:duration=5",
           "-c:v", "libx264", "-c:a", "aac", "-output_ts_offset", "1.5", str(source))
    sources = [source, source]
    tl = timeline.index_sources(sources)
    spans = [Span(300, 1300), Span(5400, 9400)] if cross_episode else [Span(0, 4000)]

    def render(variant, fade):
        path = tmp_path / f"{variant}-{fade}.mp4"
        return timeline.render_edit(sources, tl, spans, path, variant=variant,
                                    attenuation_db=1, tail_fade_ms=fade)

    a = render("highlight", 0)
    b = render("highlight", release)
    full = render("prefixed", release)
    before, after, joined = map(_samples, (a, b, full))
    assert probe(a).frame_pts_ms == probe(b).frame_pts_ms
    end = probe(a).duration_ms
    assert probe(full).duration_ms == end + 5000
    assert len(before) == len(after)
    for pos in (0, 940, end - 800):
        assert _level(after, pos, pos+80) == pytest.approx(_level(before, pos, pos+80), abs=.3)
    for result in (after, joined):
        assert _level(result, end-40, end) < _level(before, end-40, end) - 12
        if release == 640:
            assert _level(result, end-200, end-120) < _level(before, end-200, end-120) - 10
    for pos in (end + 35, end + 4700, end + 4940):
        assert _level(joined, pos, pos+60) == pytest.approx(_level(before, 2000, 2060), abs=.5)
    if not cross_episode:
        held = export(source, spans, "prefixed", tmp_path / "held.mp4", tail_hold_ms=80,
                      tail_fade_ms=release, attenuation_db=1)
        assert probe(held).duration_ms == end + 5000
        assert _samples(held) == joined
