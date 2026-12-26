"""Compare one recorded dialogue clock with the original audio, entirely offline.

Precision is the fraction of dialogue time containing detected speech. Recall
is the fraction of speech covered by dialogue. Neither verifies spoken words.
"""
import argparse
import json
import math
from pathlib import Path

from clipper.media import Span
from clipper.narrative import Narrative
from clipper.speech import _FRAME_BYTES, _FRAME_MS, _audio, _detector, _speech
from scripts.benchmark_windows import inputs


def _union(intervals):
    merged = []
    for a, b in sorted(intervals):
        if b <= a:
            continue
        if merged and a <= merged[-1][1]:
            a, end = merged.pop()
            b = max(end, b)
        merged.append((a, b))
    return merged


def metrics(lines, runs, duration, factor=1):
    """Measure half-open unions in window milliseconds, keeping a separate per-line count."""
    if duration <= 0 or not math.isfinite(factor) or factor <= 0:
        raise ValueError("Duration and factor must be positive and finite")
    if any(s.start_ms >= s.end_ms for s in lines):
        raise ValueError("Invalid dialogue interval")
    scaled = [(round(s.start_ms * factor), round(s.end_ms * factor)) for s in lines]
    speech = _union((max(0, s.start_ms), min(duration, s.end_ms)) for s in runs)
    dialogue = _union((max(0, a), min(duration, b)) for a, b in scaled)

    def covered(a, b):
        return sum(max(0, min(b, end) - max(a, start)) for start, end in speech)

    voiced = sum(b - a for a, b in speech)
    spoken = sum(b - a for a, b in dialogue)
    shared = sum(covered(a, b) for a, b in dialogue)
    return dict(line_count=len(scaled), lines_without_speech=sum(not covered(a, b) for a, b in scaled),
                out_of_bounds_lines=sum(a < 0 or b > duration for a, b in scaled),
                dialogue_ms=spoken, speech_ms=voiced, overlap_ms=shared,
                precision=shared / spoken if spoken else 0,
                recall=shared / voiced if voiced else 0,
                f1=2 * shared / (spoken + voiced) if spoken + voiced else 0)


def audit(path, offset_ms, factor):
    report, sources, timeline = inputs(path)  # Verify the ordered source SHA-256s before decoding.
    stage = report["stages"].get(f"narrative/{offset_ms}")
    if not stage or stage.get("state") != "ready":
        raise ValueError("No completed narrative at the requested offset")
    record = Narrative.model_validate(stage["data"])
    duration = record.duration_ms
    if not math.isfinite(factor) or factor <= 0:
        raise ValueError("Factor must be positive and finite")
    pieces = timeline.pieces(Span(offset_ms, offset_ms + duration))
    pcm = bytearray()
    bytes_per_ms = _FRAME_BYTES // _FRAME_MS
    for track, cut in pieces:
        length = cut.end_ms - cut.start_ms
        size = length * bytes_per_ms
        if track.audio:
            data = _audio(sources[track.number - 1], track.origin + cut.start_ms, length)
            if len(data) != size:
                raise ValueError(f"Incomplete audio for episode {track.number}")
            pcm.extend(data)
        else:
            pcm.extend(bytes(size))
    if len(pcm) != duration * bytes_per_ms:
        raise ValueError("Source pieces do not cover the requested window")
    runs = _speech(_detector(), bytes(pcm), 0)
    lines = [line.span for line in record.dialogue]
    return dict(batch=report["batch"], verified_inputs=len(sources),
                episodes=[track.number for track, _ in pieces], offset_ms=offset_ms,
                duration_ms=duration, factor=factor,
                scope="Original-audio VAD only. Recall measures speech coverage, not transcript accuracy.",
                before=metrics(lines, runs, duration), after=metrics(lines, runs, duration, factor))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--offset-ms", type=int, required=True)
    parser.add_argument("--factor", type=float, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.out.exists() or args.out.suffix.lower() != ".json":
        parser.error("--out must be a new JSON file")
    result = audit(args.report, args.offset_ms, args.factor)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("x", encoding="utf-8") as output:
        json.dump(result, output, ensure_ascii=False, indent=2, allow_nan=False)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
