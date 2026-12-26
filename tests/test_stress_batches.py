import json

import pytest

from scripts.stress_batches import _verify_frames, stress


def test_offline_queue_and_restart(tmp_path):
    root = tmp_path / "run"
    results = stress(root, batches=2)
    assert json.loads((root / "stress.json").read_text(encoding="utf-8")) == results
    assert results["cloud_calls"] == 0
    for key, peak in (("serial", 1), ("parallel", 2)):
        run = results[key]
        assert run["peak"] == peak and run["completed"] == 2
        assert run["verified_exports"] == 4 and len({r["batch"] for r in run["jobs"]}) == 2
        assert len({digest for row in run["hashes"] for digest in row.values()}) == 4
    assert results["identical_exports"]
    recovery = results["recovery"]
    assert recovery["calls_including_interruption"] == {"Story": 1, "Shortlist": 1, "Screening": 2}
    assert recovery["cached_windows"] == 1 and recovery["repair_model_calls"] == 0
    assert recovery["intact_export_unchanged"] and recovery["repaired_bytes_identical"]


def test_fixture_rejects_wrong_batch_wrong_variant_or_truncation(tmp_path, monkeypatch):
    frames = bytes([24]*24 + [234]*24)
    path = tmp_path / "mock.mp4"
    path.write_bytes(b"fixture")
    monkeypatch.setattr("scripts.stress_batches._ffmpeg", lambda *args: frames)
    _verify_frames(path, 0, "highlight")
    with pytest.raises(ValueError, match="mixed-up"):
        _verify_frames(path, 1, "highlight")
    with pytest.raises(ValueError, match="frame count"):
        _verify_frames(path, 0, "prefixed")
    frames = frames[:-4]
    with pytest.raises(ValueError, match="frame count"):
        _verify_frames(path, 0, "highlight")


def test_stress_requires_a_fresh_directory(tmp_path):
    with pytest.raises(FileExistsError):
        stress(tmp_path)
    with pytest.raises(ValueError, match="two and eight"):
        stress(tmp_path / "unavailable", batches=1)
