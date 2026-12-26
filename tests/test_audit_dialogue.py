import hashlib
import json

import pytest

from clipper.media import Span
from scripts import audit_dialogue as audit


def test_count_lines_individually_but_duration_only_once():
    result = audit.metrics(
        [Span(-20, 50), Span(30, 70), Span(80, 130), Span(120, 180)],
        [Span(-10, 30), Span(20, 60), Span(90, 120)], 100)
    assert result["line_count"] == 4 and result["lines_without_speech"] == 1
    assert result["out_of_bounds_lines"] == 3
    assert result["dialogue_ms"] == 90 and result["speech_ms"] == result["overlap_ms"] == 70
    assert result["precision"] == pytest.approx(7 / 9)
    assert result["recall"] == 1 and result["f1"] == pytest.approx(.875)


def test_touching_endpoints_silence_and_invalid_intervals():
    assert audit.metrics([Span(0, 10)], [Span(10, 20)], 20)["lines_without_speech"] == 1
    assert audit.metrics([], [], 100)["f1"] == 0
    with pytest.raises(ValueError):
        audit.metrics([Span(10, 10)], [], 100)
    with pytest.raises(ValueError):
        audit.metrics([], [], 100, float("inf"))


def test_verify_inputs_then_decode_only_requested_pieces_once(tmp_path, monkeypatch):
    sources = [tmp_path / "source.mp4", tmp_path / "source-2.mp4"]
    for i, source in enumerate(sources):
        source.write_bytes(bytes([i]))
    tracks = [dict(number=i+1, start=i*500, end=(i+1)*500, origin=160, audio=i == 0, width=64, height=48)
              for i in range(2)]
    report = dict(batch="test", names=["one", "two"],
                  sha256=[hashlib.sha256(p.read_bytes()).hexdigest() for p in sources],
                  stages={
                      "merge": dict(source=str(sources[0]), data=dict(ends=[500, 1000], tracks=tracks,
                                                                      subtitles=[], issues=[])),
                      "narrative/250": dict(state="ready", data=dict(
                          duration_ms=500, characters=[], shots=[], scenes=[], dialogue=[
                              dict(span=dict(start_ms=10, end_ms=20), speaker="A", text="hello")])),
                  })
    path = tmp_path / "input.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    calls = []

    def audio(source, start, length):
        calls.append((source, start, length))
        return b"x" * length * 64

    def speech(detector, pcm, offset):
        assert offset == 0 and pcm == b"x" * 16000 + bytes(16000)
        return [Span(100, 200)]

    monkeypatch.setattr(audit, "_audio", audio)
    monkeypatch.setattr(audit, "_detector", object)
    monkeypatch.setattr(audit, "_speech", speech)
    result = audit.audit(path, 250, 10)
    assert result["before"]["recall"] == 0 and result["after"]["f1"] == 1
    sources[1].write_bytes(b"changed")
    with pytest.raises(ValueError, match="SHA-256"):
        audit.audit(path, 250, 10)
    assert calls == [(sources[0], 410, 250)]
