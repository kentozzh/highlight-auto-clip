"""Explicit opt-in paid integration, through the production HTTP entry points."""
import json
import os
import sqlite3
import subprocess
import time
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlparse

import pytest
from fastapi.testclient import TestClient

from clipper.model import QwenModel
from clipper.web import create_app


def test_live_episode_batch(tmp_path):
    supplied = os.getenv("CLIPPER_SAMPLE_DIR")
    if not supplied or not os.getenv("DASHSCOPE_API_KEY"):
        pytest.skip("Set CLIPPER_SAMPLE_DIR and DASHSCOPE_API_KEY for paid integration")
    folder = Path(supplied).resolve()
    if not folder.is_dir():
        pytest.skip("The explicitly supplied sample directory is unavailable")
    inputs = sorted(p for p in folder.iterdir() if p.is_file() and not p.is_symlink()
                    and p.resolve().parent == folder and p.suffix.lower() == ".mp4")
    if not inputs:
        pytest.skip("No MP4 in the explicitly supplied sample directory")
    dest = Path(os.getenv("CLIPPER_LIVE_OUTPUT_DIR") or tmp_path / "outputs")
    dest.mkdir(parents=True, exist_ok=True)
    adapter = QwenModel()
    app = create_app(tmp_path / "jobs", adapter)
    variants = ["highlight", "prefixed"]
    with TestClient(app) as client, ExitStack() as stack:
        files = [("files", (p.name, stack.enter_context(p.open("rb")), "video/mp4")) for p in inputs]
        batch = client.post("/batches", files=files, data={"variants": variants, "highlight_count": len(inputs)})
        batch.raise_for_status()
        batch_id = batch.json()["id"]
        report = dest / f"{batch_id}-metrics.json"
        deadline = time.monotonic() + 3600 * max(1, len(inputs))
        while time.monotonic() < deadline:
            state = client.get(f"/batches/{batch_id}").json()
            if not (state["counts"]["queued"] or state["counts"]["running"]):
                break
            time.sleep(2)
        job_id = state["job_id"]
        merge = app.state.store.checkpoint(job_id, "merge") or {}
        ends = merge.get("data", {}).get("ends", [])
        duration = ends[-1] if ends else 0
        record = {"sources": [str(p) for p in inputs], "batch": state, "downloads": []}
        for item in state["highlights"]:
            for variant, output in item["outputs"].items():
                rank = item["rank"]
                if output["download_path"]:
                    response = client.get(output["download_path"])
                    response.raise_for_status()
                    path = dest / f"{batch_id}-{rank}-{variant}.mp4"
                    path.write_bytes(response.content)
                    record["downloads"].append(str(path))
        # Include rejected previews, repairs and isolated failed windows too.
        with sqlite3.connect(tmp_path / "jobs" / "jobs.sqlite3") as db:
            checkpoints = {s: json.loads(payload) for s, payload in db.execute(
                "SELECT stage,payload FROM checkpoints WHERE job_id=?", (job_id,))}
        usage = Counter()
        for stage in checkpoints.values():
            usage.update(stage.get("usage", {}))
        record.update(stages=checkpoints, usage=dict(usage),
                      wall_seconds=state.get("timings", {}).get("wall_seconds"),
                      seconds=sum(s.get("elapsed_seconds", 0) for s in checkpoints.values()))
        host = urlparse(os.getenv("DASHSCOPE_BASE_URL", "https://dashscope.aliyuncs.com")).hostname
        if (host == "dashscope.aliyuncs.com" and adapter.model == adapter.review_model == "qwen3.8-omni-flash"
                and {"prompt_tokens", "completion_tokens"} <= usage.keys()):
            record["estimated_cny"] = (usage["prompt_tokens"] * .8 + usage["completion_tokens"] * 2.7) / 1e6
        report.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        print(report)
        assert state["state"] == "completed", state
        assert len(state["highlights"]) == len(inputs)
        assert len(record["downloads"]) == len(inputs) * len(variants)
        for item in state["highlights"]:
            assert 0 <= item["start_ms"] < item["end_ms"] <= duration
            assert item["event_ids"] and item["anchor_id"]
            review = item["review"]
            assert review["matches_event"] and not review["broken_speech"] and not review["missing_payoff"]
            check = item["title_check"]
            assert check["original"] == review["title"].strip()
            assert check["title"] == item["title"] and item["title"].strip()
            assert check["changed"] == (item["title"] != check["original"])
            if check["needs_review"]:
                assert "标题待核对" in item["labels"]
        events = [e for item in state["highlights"] for e in item["event_ids"]]
        assert len(set(events)) == len(events)
        for path in record["downloads"]:
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", path,
                            "-f", "null", "-"], check=True)
