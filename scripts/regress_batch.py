"""Repeat a stored ranked batch in an independent directory, without touching the baseline."""
import argparse
from contextlib import ExitStack, closing
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from threading import Lock
from time import perf_counter
from uuid import uuid4

from clipper.batch import Batch, run_batch
from clipper.model import QwenModel
from clipper.runner import _error_text
from clipper.store import Store


def read(root, batch):
    with closing(sqlite3.connect((root / "jobs.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT episodes.id, names, highlight_count, variants FROM episodes "
                         "JOIN batches ON episodes.batch_id=batches.id "
                         "JOIN ranked_batches ON batches.id=ranked_batches.batch_id "
                         "WHERE batches.id=?", (batch,)).fetchone()
        if not row:
            raise ValueError("No such ranked batch")
        stages = {k: json.loads(v) for k, v in db.execute(
            "SELECT stage,payload FROM checkpoints WHERE job_id=? ORDER BY rowid", (row[0],))}
    return dict(batch=batch, job=row[0], names=json.loads(row[1]), count=row[2],
                variants=json.loads(row[3]), stages=stages,
                seconds=sum(value.get("elapsed_seconds", 0) for value in stages.values()))


def save(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", required=True, help="allow billed model calls")
    parser.add_argument("--baseline", type=Path, default=Path("jobs"))
    parser.add_argument("--batch", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--variants", nargs="+", choices=("highlight", "prefixed"),
                        help="Override the reference output types on a fresh run")
    parser.add_argument("--reuse-analysis", type=Path, help="reuse matching regression window checkpoints")
    args = parser.parse_args()
    root, dest = args.baseline.resolve(), args.output.resolve()
    if dest == root or root in dest.parents or dest in root.parents:
        parser.error("Use an independent output directory")
    if args.resume and args.reuse_analysis:
        parser.error("Use either --resume or --reuse-analysis")
    if args.resume and args.variants:
        parser.error("A resumed run retains its original variants")
    old = read(root, args.batch)
    model = QwenModel()
    dest.mkdir(parents=True, exist_ok=args.resume)
    directory = root / args.batch / old["job"]
    paths = [directory / ("source.mp4" if n == 1 else f"source-{n}.mp4")
             for n in range(1, len(old["names"])+1)]
    old["sha256"] = [hashlib.sha256(p.read_bytes()).hexdigest() for p in paths]

    event_lock = Lock()
    run_id = uuid4().hex

    class LoggingStore(Store):
        start = perf_counter()

        def record(self, job_id, stage, data):
            super().record(job_id, stage, data)
            # The checkpoint is authoritative. A failed diagnostic write must
            # never turn an already paid, successful answer into a retry.
            with event_lock:
                event = dict(run_id=run_id, seconds=round(perf_counter()-self.start, 3),
                             stage=stage, state=data["state"], transfer=model.transfer.snapshot(),
                             checkpoint_usage=data.get("usage", {}))
                try:
                    with (dest / "events.jsonl").open("a", encoding="utf-8") as stream:
                        stream.write(json.dumps(event) + "\n")
                    print(event["seconds"], stage, data["state"],
                          str(data.get("error") or "")[:240], "transfer", event["transfer"], flush=True)
                except OSError as exc:
                    try:
                        print(f"Failed to log {stage}: {exc}", file=sys.stderr)
                    except OSError:
                        pass

    store = LoggingStore(dest / "jobs")
    with closing(store.acquire_queue_lock()):
        _execute(parser, args, old, paths, dest, model, store, run_id)


def _execute(parser, args, old, paths, dest, model, store, run_id):
    if args.resume:
        saved = json.loads((dest / "before.json").read_text(encoding="utf-8"))
        if saved["batch"] != args.batch or saved["sha256"] != old["sha256"]:
            parser.error("Baseline changed")
        batch = (dest / "id.txt").read_text().strip()
        db_uri = (dest / "jobs" / "jobs.sqlite3").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(db_uri, uri=True)) as db:
            if db.execute("SELECT id FROM batches LIMIT 2").fetchall() != [(batch,)]:
                parser.error("Resume requires the original single-batch regression directory")
        store.requeue_interrupted()
        store.retry(batch)
    else:
        save(dest / "before.json", old)
        with ExitStack() as handles:
            streams = [(n, handles.enter_context(p.open("rb"))) for n, p in zip(old["names"], paths, strict=True)]
            batch = store.create_batch(streams, set(args.variants or old["variants"]), old["count"])
        (dest / "id.txt").write_text(batch, encoding="ascii")
    job = store.claim_next()
    if not job or job.batch_id != batch:
        parser.error("No matching job to run")
    if [hashlib.sha256(p.read_bytes()).hexdigest() for p in job.sources] != old["sha256"]:
        raise ValueError("Regression media differ from the originals")
    print("Verified", len(paths), "files. Batch", batch, "model", model.model, flush=True)
    store.start = perf_counter()
    reused = []
    if args.reuse_analysis:
        prior = json.loads(args.reuse_analysis.read_text(encoding="utf-8"))
        if prior.get("sha256") != old["sha256"] or prior.get("names") != old["names"]:
            parser.error("Cached analysis belongs to different media")
        expected = Batch(job, store, model).context
        for name, saved in prior["stages"].items():
            if name != "merge" and not name.startswith(("narrative/", "window_plan/")):
                continue
            ctx = saved.get("context", {})
            if saved["state"] != "ready" or any(ctx.get(k) != v for k, v in expected.items() if k != "inputs"):
                continue
            store.record(job.id, name, {**saved, "source": str(job.source),
                                        "context": {**ctx, **expected}, "reused_from": prior["batch"]})
            reused.append(name)
    try:
        run_batch(job, store, model)
    except Exception as exc:
        store.record(job.id, "result", {"state": "failed", "error": _error_text(exc), "retryable": True})
        raise
    finally:
        elapsed = perf_counter()-store.start
        result = read(dest / "jobs", batch)
        result.update(snapshot=store.snapshot(batch), run_id=run_id, wall_seconds=elapsed, resumed=args.resume,
                      sha256=old["sha256"], transfer=model.transfer.snapshot(), reused=reused)
        if args.resume and (dest / "after.json").exists():
            previous = json.loads((dest / "after.json").read_text(encoding="utf-8"))
            result["previous_wall_seconds"] = previous.get("previous_wall_seconds", []) + [previous["wall_seconds"]]
        save(dest / "after.json", result)
    if result["snapshot"]["state"] != "completed":
        raise SystemExit(2)


if __name__ == "__main__":
    main()
