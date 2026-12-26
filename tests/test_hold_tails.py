import hashlib
import json

import pytest

from clipper.media import Span, export
from clipper.timeline import index_sources
from conftest import ffmpeg
from scripts.hold_tails import prepare, _audio_hash
from scripts.verify_outputs import verify


def test_guarded_end_preserves_audio_and_episode_restart(tmp_path):
    source = tmp_path / "source.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=c=gray:s=64x48:r=25:d=3",
           "-f", "lavfi", "-i", "sine=frequency=390:duration=3:sample_rate=48000",
           "-vf", "drawbox=c=white:t=fill:enable='gte(n,40)'",
           "-c:v", "libx264", "-c:a", "aac", str(source))
    span = Span(200, 1720)
    layout = index_sources([source]).model_dump()
    clip = dict(first_episode=1, last_episode=1, start_ms=200, end_ms=1720, title="test")
    stages = {"merge": dict(data=layout), "decision": dict(data={"highlights": [clip]})}
    variants = ["highlight", "prefixed"]
    originals = {}
    for mode in variants:
        path = export(source, [span], mode, tmp_path / f"{mode}.mp4", prefer_nvenc=False)
        originals[path] = path.read_bytes()
        stages[f"export/1/{mode}"] = dict(source=str(source), path=str(path), state="ready")
    report = dict(batch="test", count=1, sha256=[hashlib.sha256(source.read_bytes()).hexdigest()],
                  stages=stages, variants=variants)
    audit = verify(report)
    assert audit["outputs"][0]["short_tail_frames"] == 3
    dest = tmp_path / "drafts"
    reviewed = prepare(report, audit, dest)
    assert reviewed["summary"]["passed"] == 2 and reviewed["summary"]["short_tails"] == 0
    assert reviewed["summary"]["prefix_boundaries_compared"] == 1
    assert reviewed["outputs"][1]["prefix_boundary"]["at_ms"] == 1520
    for row, before in zip(reviewed["outputs"], audit["outputs"], strict=True):
        assert row["decoded_frames"] == before["decoded_frames"] - 3
        assert row["expected_ms"] == before["expected_ms"]
        assert _audio_hash(row["path"]) == _audio_hash(before["path"])
    assert all(path.read_bytes() == data for path, data in originals.items())
    draft = json.loads((dest / "drafts.json").read_text(encoding="utf8"))
    assert draft["screening"] == "unreviewed"
    assert "review" not in draft["stages"]["decision"]["data"]["highlights"][0]
    with pytest.raises(FileExistsError):
        prepare(report, audit, dest)
    with pytest.raises(ValueError, match="different batch"):
        prepare(report, {**audit, "batch": "other"}, dest)


@pytest.mark.parametrize("hold", [-1, 1, 90, 121, True])
def test_invalid_or_unaligned_picture_hold_rejected(marked_episode, tmp_path, hold):
    with pytest.raises(ValueError, match="hold"):
        export(marked_episode, [Span(0, 1500)], "highlight", tmp_path / "bad.mp4", tail_hold_ms=hold)
