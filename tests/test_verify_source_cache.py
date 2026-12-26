from collections import Counter

import pytest

from scripts import verify_outputs as qa


def test_only_reference_work_is_reused_across_outputs(monkeypatch, tmp_path):
    source = tmp_path / "source.mp4"
    source.touch()
    clip = dict(first_episode=1, last_episode=1, start_ms=1000, end_ms=5000)
    stages = {"merge": {"data": {"ends": [6000]}}, "decision": {"data": {"highlights": [clip, clip]}}}
    report = dict(batch="test", count=2, stages=stages, variants=["highlight", "prefixed"])
    files = {}
    for rank in (1, 2):
        for variant in report["variants"]:
            path = tmp_path / f"{rank}-{variant}.mp4"
            stages[f"export/{rank}/{variant}"] = dict(path=str(path), state="ready", source=str(source))
            files[path] = 4 if variant == "highlight" else 10

    calls = []

    def index(path):
        calls.append(("index", path))
        return [(i * 1000, i * 1_000_000) for i in range(6)]

    def picture(key, pts, dimensions):
        calls.append(("picture", pts))
        return bytes(qa._PIXELS)

    def probe(path, *args):
        calls.append(("probe", path))
        timing = dict(start_time=0, duration=files[path])
        return {"streams": [
            dict(codec_type="video", codec_name="h264", width=32, height=32,
                 avg_frame_rate="1/1", nb_frames=files[path], **timing),
            dict(codec_type="audio", codec_name="aac", sample_rate=48000, channels=2, **timing),
        ]}

    def decode(path, audio, item):
        assert audio
        calls.append(("decode", path))
        item.update(decoded=True, decoded_frames=files[path])
        # Same source and same timestamps, but a corrupt frame at the last seam.
        raw = bytearray(files[path] * qa._PIXELS)
        if path.name == "2-prefixed.mp4":
            raw[4 * qa._PIXELS:5 * qa._PIXELS] = bytes([10]) * qa._PIXELS
        return raw

    for name, func in (("_index", index), ("_picture", picture), ("_probe", probe), ("_decode", decode)):
        monkeypatch.setattr(qa, name, func)

    results = []
    for workers in (1, 2):
        calls.clear()
        results.append(qa.verify(report, workers=workers, max_sample_mae=5))
        expected = [("index", source.resolve())]
        expected.extend(("picture", n * 1_000_000) for n in (0, 1, 3, 4, 5))
        expected.extend((name, path) for name in ("probe", "decode") for path in files)
        assert Counter(calls) == Counter(expected)
    serial, parallel = results
    assert serial == parallel
    assert serial["summary"]["source_frames_compared"] == 16
    assert serial["summary"]["prefix_boundaries_compared"] == 2
    assert serial["summary"]["passed"] == 3
    assert serial["outputs"][-1]["errors"] == ["source_sample_mismatch"]
    assert serial["outputs"][-1]["prefix_boundary"]["max_luma_mae"] == 10


def test_cache_distinguishes_source_changes_and_dimensions(monkeypatch, tmp_path):
    source = tmp_path / "source.mp4"
    source.touch()
    monkeypatch.setattr(qa, "_index", lambda path: [(0, 0)])
    calls = []

    def picture(key, pts, dimensions):
        calls.append((key, dimensions))
        if len(calls) == 3:
            source.write_bytes(b"changed mid-comparison")
        return bytes(qa._PIXELS)

    monkeypatch.setattr(qa, "_picture", picture)
    cache = qa._SourceCache()

    def compare(width):
        return qa._compare(source, [1000], [(0, 1000)], [], (width, 64), bytes(qa._PIXELS), cache)

    compare(32)
    compare(64)
    assert len(calls) == 2
    source.write_bytes(b"new")
    with pytest.raises(ValueError, match="changed during"):
        compare(64)
    compare(64)
    assert len(calls) == 4


@pytest.mark.parametrize("workers", [0, 3, True, 1.0])
def test_worker_limit(workers):
    with pytest.raises(ValueError, match="workers"):
        qa.verify({}, workers=workers)
