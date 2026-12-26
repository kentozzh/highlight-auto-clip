"""SQLite-backed queue, episode checkpoints and verified artifact publication."""

import hashlib
import json
import logging
import os
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from stat import S_ISREG
from typing import BinaryIO, get_args
from uuid import uuid4

from clipper.media import Variant
from clipper.cleanup import clean_media
from clipper.exports import clip_filename, drama_title

if os.name == "nt":
    import ctypes
    import msvcrt

    _file_info = ctypes.WinDLL("kernel32", use_last_error=True).GetFileInformationByHandleEx
    _file_info.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint)
    _file_info.restype = ctypes.c_int


_VARIANTS = frozenset(get_args(Variant))
_TERMINAL = ("completed", "partial", "failed")
_STATES = ("queued", "running", *_TERMINAL)


def _version(path: Path, stat) -> tuple:
    changed = stat.st_ctime_ns
    if os.name == "nt":
        # Python's Windows ctime is creation time. FILE_BASIC_INFO.ChangeTime
        # also changes on in-place rewrites that restore the original mtime.
        info = (ctypes.c_longlong * 5)()
        with path.open("rb") as stream:
            if _file_info(msvcrt.get_osfhandle(stream.fileno()), 0, info, ctypes.sizeof(info)):
                changed = info[3]
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, changed


@lru_cache(maxsize=512)
def _content_hash(path: Path, version: tuple) -> str:
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if _version(path, path.stat()) != version:
        raise OSError("Output changed during verification")
    return digest


def published_file(path: Path) -> dict:
    """Hash the finished export before taking the SQLite checkpoint lock."""
    path = Path(path)
    stat = path.stat()
    if not S_ISREG(stat.st_mode) or not stat.st_size:
        raise ValueError("Expected a non-empty output file")
    return dict(state="ready", path=str(path), sha256=_content_hash(path, _version(path, stat)),
                size_bytes=stat.st_size, mtime_ns=stat.st_mtime_ns)


@dataclass(frozen=True)
class EpisodeJob:
    id: str
    batch_id: str
    position: int
    source: Path
    workdir: Path
    variants: frozenset[Variant]
    highlight_count: int | None = None
    names: tuple[str, ...] = ()
    first_index: int = 1
    folder: str | None = None

    @property
    def sources(self) -> list[Path]:
        return [self.source, *(self.source.with_name(f"source-{i}.mp4")
                               for i in range(2, len(self.names) + 1))]


class Store:
    def __init__(self, root: Path, *, auto_cleanup: bool = False):
        # Offline regression tools keep their input fixtures for replay.
        self.auto_cleanup = auto_cleanup
        self.root = root.resolve()
        self.finished_root = (self.root.parent if self.root.name == "jobs" else self.root) / "成片"
        self.root.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS batches (
                    id TEXT PRIMARY KEY,
                    variants TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS episodes (
                    id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL REFERENCES batches(id),
                    position INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'queued',
                    stage TEXT,
                    labels TEXT NOT NULL DEFAULT '[]',
                    error TEXT,
                    UNIQUE (batch_id, position)
                );
                CREATE TABLE IF NOT EXISTS ranked_batches (
                    batch_id TEXT PRIMARY KEY REFERENCES batches(id),
                    highlight_count INTEGER NOT NULL,
                    names TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS checkpoints (
                    job_id TEXT NOT NULL REFERENCES episodes(id),
                    stage TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    PRIMARY KEY (job_id, stage)
                );
                CREATE TABLE IF NOT EXISTS submissions (
                    batch_id TEXT PRIMARY KEY REFERENCES batches(id),
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    first_index INTEGER NOT NULL,
                    folder TEXT UNIQUE COLLATE NOCASE,
                    signature TEXT
                );
                CREATE INDEX IF NOT EXISTS by_signature ON submissions(signature);
                CREATE TABLE IF NOT EXISTS media_cleanup (
                    batch_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL CHECK(status IN ('uploading','pending','cleaned'))
                );
                CREATE INDEX IF NOT EXISTS by_cleanup_status ON media_cleanup(status);
            """)

    def recover_cleanup(self):
        """Only the queue owner may recover uploads, before accepting requests."""
        with self._connect() as db:
            db.execute("UPDATE media_cleanup SET status='pending' WHERE status='uploading'")
            db.execute("""
                INSERT OR IGNORE INTO media_cleanup
                SELECT batch_id, 'pending' FROM episodes GROUP BY batch_id
                HAVING min(state IN ('completed','partial','failed')) = 1
            """)
        self.retry_cleanup()

    def retry_cleanup(self):
        with self._connect() as db:
            pending = db.execute("SELECT batch_id FROM media_cleanup WHERE status='pending'").fetchall()
        for row in pending:
            self._clean_batch(row[0])

    def _clean_batch(self, batch_id):
        try:
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if not db.execute("SELECT 1 FROM media_cleanup WHERE batch_id=? AND status='pending'",
                                  (batch_id,)).fetchone():
                    return
                jobs = db.execute("SELECT id, state FROM episodes WHERE batch_id=?", (batch_id,)).fetchall()
                if any(job["state"] not in _TERMINAL for job in jobs):
                    return
                exports = db.execute("""
                    SELECT payload FROM checkpoints JOIN episodes ON job_id=episodes.id
                    WHERE batch_id=? AND checkpoints.stage LIKE 'export/%'
                """, (batch_id,))
                if clean_media(self.root, batch_id, {job["id"] for job in jobs}, [r[0] for r in exports]):
                    if jobs:
                        db.execute("UPDATE media_cleanup SET status='cleaned' WHERE batch_id=?", (batch_id,))
                    else:
                        db.execute("DELETE FROM media_cleanup WHERE batch_id=?", (batch_id,))
        except Exception:
            # A locked file must never turn a completed export into a failed job.
            logging.getLogger(__name__).exception("Media cleanup pending for %s", batch_id)

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.root / "jobs.sqlite3", timeout=30)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            with db:
                yield db
        finally:
            db.close()

    def _episode_dir(self, batch_id: str, job_id: str) -> Path:
        return self.root / batch_id / job_id

    def acquire_queue_lock(self) -> sqlite3.Connection:
        """Hold exclusive recovery rights until close() or process exit.

        The reservation is on a separate file, so claims and checkpoints can
        still commit normally. A leftover file never implies a live owner.
        """
        owner = sqlite3.connect(self.root / "queue-lock.sqlite3", timeout=0, check_same_thread=False)
        try:
            owner.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as error:
            owner.close()
            if getattr(error, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise RuntimeError(
                    f"任务目录 {self.root} 已有服务在运行，请等待原服务退出或使用其他任务目录。"
                ) from error
            raise
        return owner

    def _folder(self, db, title):
        folder = title
        number = 1
        while (self.finished_root / folder).exists() or db.execute(
            "SELECT 1 FROM submissions WHERE folder=?", (folder,)
        ).fetchone():
            number += 1
            folder = f"{title}（第{number}批）"
        return folder

    def create_batch(self, files: list[tuple[str, BinaryIO | Iterator[bytes]]], variants: set[Variant],
                     highlight_count: int | None = None, *, first_index: int = 1,
                     force: bool = True, config: str = "") -> str:
        if not files or not variants or not variants <= _VARIANTS:
            raise ValueError("Supply at least one file and one supported output variant")

        if highlight_count is not None and (type(highlight_count) is not int or highlight_count < 1):
            raise ValueError("高光数量须为正整数")
        if type(first_index) is not int or first_index < 0 or first_index + len(files) > 2**53:
            raise ValueError("起始集号无效")
        batch_id = uuid4().hex
        batch_dir = self.root / batch_id
        if self.auto_cleanup:
            with self._connect() as db:
                db.execute("INSERT INTO media_cleanup VALUES (?, 'uploading')", (batch_id,))
        batch_dir.mkdir()
        episodes = []
        hashes = []
        try:
            for position, (name, stream) in enumerate(files):
                if highlight_count is None or position == 0:
                    job_id = uuid4().hex
                    directory = self._episode_dir(batch_id, job_id)
                    (directory / "work").mkdir(parents=True)
                    episodes.append((job_id, batch_id, position, name))
                    filename = "source.mp4"
                else:
                    filename = f"source-{position + 1}.mp4"
                with (directory / filename).open("wb") as source:
                    digest = hashlib.sha256()
                    blocks = iter(lambda: stream.read(1024 * 1024), b"") if hasattr(stream, "read") else stream
                    for block in blocks:
                        source.write(block)
                        digest.update(block)
                    hashes.append(digest.hexdigest())

            names = [name for name, _ in files]
            signature = hashlib.sha256(json.dumps([
                names, hashes, sorted(variants), highlight_count, first_index, config
            ]).encode()).hexdigest()
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("DELETE FROM media_cleanup WHERE batch_id=?", (batch_id,))
                if not force and highlight_count is not None:
                    match = db.execute("""
                        SELECT submissions.batch_id FROM submissions JOIN episodes USING(batch_id)
                        WHERE signature=? AND state IN ('queued','running','completed','partial')
                        ORDER BY submissions.rowid DESC LIMIT 1
                    """, (signature,)).fetchone()
                    if match:
                        existing = self._snapshot(match[0], *self._batch_data(db, match[0]))
                        if not existing["retryable"] and (
                            not existing["cleanup_status"] or existing["state"] == "completed"
                        ):
                            shutil.rmtree(batch_dir)
                            return match[0]
                db.execute("INSERT INTO batches VALUES (?, ?)", (batch_id, json.dumps(sorted(variants))))
                folder = self._folder(db, drama_title(names[0])) if highlight_count else None
                db.execute("INSERT INTO submissions(batch_id, first_index, folder, signature) VALUES(?,?,?,?)",
                           (batch_id, first_index, folder, signature))
                if highlight_count is not None:
                    db.execute("INSERT INTO ranked_batches VALUES (?, ?, ?)",
                               (batch_id, highlight_count, json.dumps(names)))
                db.executemany(
                    "INSERT INTO episodes (id, batch_id, position, name) VALUES (?, ?, ?, ?)", episodes
                )
        except BaseException:
            if self.auto_cleanup:
                with self._connect() as db:
                    db.execute("UPDATE media_cleanup SET status='pending' WHERE batch_id=? AND status='uploading'",
                               (batch_id,))
                self._clean_batch(batch_id)
            else:
                shutil.rmtree(batch_dir)
            raise
        return batch_id

    def claim_next(self) -> EpisodeJob | None:
        while job := self._claim_next():
            try:
                # An interrupted cleanup or disk move can remove all exports
                # together. Recreate only the work folder, never the inputs.
                job.workdir.mkdir(exist_ok=True)
            except OSError as error:
                self.record(job.id, "result", {
                    "state": "failed", "retryable": True,
                    "error": f"无法创建成片目录（{type(error).__name__}），请检查磁盘空间和目录权限。",
                })
                continue
            return job
        return None

    def _claim_next(self) -> EpisodeJob | None:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""
                SELECT episodes.*, batches.variants, ranked_batches.highlight_count, ranked_batches.names,
                       COALESCE(submissions.first_index, 1) AS first_index, submissions.folder
                FROM episodes JOIN batches ON batches.id = episodes.batch_id
                LEFT JOIN ranked_batches ON ranked_batches.batch_id = batches.id
                LEFT JOIN submissions ON submissions.batch_id = batches.id
                WHERE episodes.state = 'queued' ORDER BY episodes.rowid LIMIT 1
            """).fetchone()
            if row is None:
                return None
            db.execute("UPDATE episodes SET state = 'running' WHERE id = ?", (row["id"],))

        directory = self._episode_dir(row["batch_id"], row["id"])
        return EpisodeJob(
            row["id"], row["batch_id"], row["position"],
            directory / "source.mp4", directory / "work", frozenset(json.loads(row["variants"])),
            row["highlight_count"], tuple(json.loads(row["names"] or "[]")),
            row["first_index"], row["folder"],
        )

    def deliver(self, job: EpisodeJob, staged: Path, item: dict, rank: int, variant: Variant,
                multiple: bool, previous: str | None = None) -> Path:
        """Install verified renders in the assigned folder. Old queues retain their original layout."""
        if not job.folder or staged.parent != job.workdir or staged.resolve(strict=True) != staged:
            raise ValueError("无效的导出来源")
        folder = self.finished_root / job.folder
        if folder.parent != self.finished_root or folder.resolve() != folder:
            raise ValueError("无效的成片目录")
        folder.mkdir(parents=True, exist_ok=True)
        filename = clip_filename(drama_title(job.names[0]), job.first_index, len(job.names), item, rank,
                                 variant, multiple=multiple, dual=len(job.variants) > 1)
        target = folder / filename
        if target.resolve() != target:
            raise ValueError("无效的成片路径")
        if previous == str(target) and target.is_file():
            # Keep the previous bytes when explicitly repairing a damaged export.
            target.rename(job.workdir / f"previous-{uuid4().hex}.mp4")
        try:
            if os.name == "nt":
                return staged.rename(target)
            os.link(staged, target)
        except FileExistsError:
            # A crash may have installed the file just before its checkpoint committed.
            if not target.is_file() or target.resolve() != target or (
                published_file(staged)["sha256"] != published_file(target)["sha256"]
            ):
                raise FileExistsError(f"成片目录已有同名文件，请移走后重试：{filename}") from None
        staged.unlink()
        return target

    def requeue_interrupted(self) -> int:
        with self._connect() as db:
            return db.execute("UPDATE episodes SET state = 'queued' WHERE state = 'running'").rowcount

    def record(self, job_id: str, stage: str, data: dict) -> None:
        """Save a checkpoint and reflect its stage, labels or result in the episode row.

        For exports the caller verifies media before recording state 'ready' and its path.
        """
        cleanup_batch = None
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""
                SELECT episodes.batch_id, batches.variants, submissions.folder
                FROM episodes JOIN batches ON batches.id = episodes.batch_id
                LEFT JOIN submissions ON submissions.batch_id = batches.id
                WHERE episodes.id = ?
            """, (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)

            if stage.startswith("export/"):
                variant = stage.rsplit("/", 1)[1]
                if variant not in json.loads(row["variants"]):
                    raise ValueError(f"Output variant {variant!r} was not selected")
                if data.get("state") not in {"running", "ready", "failed"}:
                    raise ValueError("Invalid export state")
                if data["state"] == "ready":
                    output = self._output_file(row["batch_id"], job_id, data.get("path"), row["folder"])
                    if output is None:
                        raise ValueError("Ready output must be in the job's own work or delivery directory")
                    path, fingerprint = output
                    if "sha256" in data and (data.get("size_bytes"), data.get("mtime_ns")) != tuple(fingerprint[2:4]):
                        raise ValueError("Export changed before publication")
                    data = {**data, "path": str(path), "file_fingerprint": fingerprint}

            if stage == "result":
                state = data.get("state")
                if state not in _TERMINAL:
                    raise ValueError("Invalid terminal episode state")
                db.execute("UPDATE episodes SET state = ?, error = ? WHERE id = ?", (state, data.get("error"), job_id))
                if self.auto_cleanup and not db.execute("""
                    SELECT 1 FROM episodes WHERE batch_id=? AND state NOT IN ('completed','partial','failed')
                """, (row["batch_id"],)).fetchone():
                    cleanup_batch = row["batch_id"]
                    db.execute("INSERT OR REPLACE INTO media_cleanup VALUES (?, 'pending')", (cleanup_batch,))
            if stage == "decision" and "labels" in data:
                db.execute("UPDATE episodes SET labels = ? WHERE id = ?", (json.dumps(data["labels"]), job_id))

            db.execute("UPDATE episodes SET stage = ? WHERE id = ?", (stage, job_id))
            db.execute("""
                INSERT INTO checkpoints VALUES (?, ?, ?)
                ON CONFLICT(job_id, stage) DO UPDATE SET payload = excluded.payload
            """, (job_id, stage, json.dumps(data)))
        # Commit the terminal state before deleting anything needed for crash recovery.
        if cleanup_batch:
            self._clean_batch(cleanup_batch)

    def checkpoint(self, job_id: str, stage: str) -> dict | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT payload FROM checkpoints WHERE job_id = ? AND stage = ?", (job_id, stage)
            ).fetchone()
        return json.loads(row["payload"]) if row is not None else None

    def _output_file(
        self, batch_id: str, job_id: str, value: str | None, folder: str | None
    ) -> tuple[Path, list[int]] | None:
        if not value:
            return None
        workdir = self._episode_dir(batch_id, job_id) / "work"
        try:
            path = Path(value).resolve(strict=True)
            if not path.is_relative_to(workdir):
                if (not folder or path.parent != self.finished_root / folder
                        or path.parent.parent != self.finished_root or path.suffix != ".mp4"
                        or path != Path(value)):
                    return None
            metadata = path.stat()
            if S_ISREG(metadata.st_mode) and metadata.st_size:
                return path, [
                    metadata.st_dev, metadata.st_ino, metadata.st_size,
                    metadata.st_mtime_ns, metadata.st_ctime_ns,
                ]
        except (OSError, RuntimeError, ValueError):
            pass
        return None

    def _published_output_path(self, batch_id: str, job_id: str, payload: dict, folder: str | None) -> Path | None:
        output = self._output_file(batch_id, job_id, payload.get("path"), folder)
        if output is not None:
            path, fingerprint = output
            if "sha256" not in payload:
                return path if fingerprint == payload.get("file_fingerprint") else None
            if payload.get("size_bytes") != fingerprint[2]:
                return None
            try:
                if _content_hash(path, _version(path, path.stat())) == payload["sha256"]:
                    return path
            except OSError:
                # A busy, deleted or concurrently replaced file is not ready.
                return None
        return None

    def ready_output(self, job_id: str, variant: Variant, rank: int | None = None) -> Path | None:
        stage = f"export/{variant}" if rank is None else f"export/{rank}/{variant}"
        with self._connect() as db:
            row = db.execute("""
                SELECT episodes.batch_id, checkpoints.payload, submissions.folder
                FROM checkpoints JOIN episodes ON episodes.id = checkpoints.job_id
                LEFT JOIN submissions ON submissions.batch_id = episodes.batch_id
                WHERE checkpoints.job_id = ? AND checkpoints.stage = ?
            """, (job_id, stage)).fetchone()
        if row is None:
            return None
        payload = json.loads(row["payload"])
        if payload["state"] == "ready":
            return self._published_output_path(row["batch_id"], job_id, payload, row["folder"])
        return None

    def clear_ranked_outputs(self, job_id: str) -> None:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            # When a new ranking replaces an old one, retire only this job's tracked MP4s.
            for row in db.execute("""
                SELECT batch_id, folder, payload FROM checkpoints JOIN episodes ON job_id=episodes.id
                JOIN submissions USING(batch_id) WHERE job_id=? AND checkpoints.stage LIKE 'export/%'
            """, (job_id,)):
                path = json.loads(row["payload"]).get("path")
                if path and row["folder"] and Path(path).parent == self.finished_root / row["folder"]:
                    output = self._output_file(row["batch_id"], job_id, path, row["folder"])
                    if output:
                        work = self._episode_dir(row["batch_id"], job_id) / "work"
                        output[0].rename(work / f"previous-{uuid4().hex}.mp4")
            db.execute("DELETE FROM checkpoints WHERE job_id = ? AND "
                       "(stage = 'decision' OR stage LIKE 'export/%')", (job_id,))

    def retry(self, batch_id: str) -> bool:
        """Requeue a recoverable ranked job once, retaining its verified checkpoints."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = self._snapshot(batch_id, *self._batch_data(db, batch_id))
            if not snapshot.get("retryable"):
                return False
            db.execute("UPDATE episodes SET state = 'queued', stage = NULL, error = NULL WHERE id = ?",
                       (snapshot["job_id"],))
            return True

    def history(self, limit: int, offset: int) -> dict:
        with self._connect() as db:
            db.execute("BEGIN")
            total = db.execute("SELECT count(*) FROM batches").fetchone()[0]
            ids = db.execute("SELECT id FROM batches ORDER BY rowid DESC LIMIT ? OFFSET ?",
                             (limit, offset)).fetchall()
        records = []
        for row in ids:
            data = self.snapshot(row[0])
            sources = data.get("sources") or [ep["name"] for ep in data["episodes"]]
            info = {key: data.get(key) for key in ("title", "created_at", "first_index", "folder",
                    "state", "counts", "ready_count", "output_count", "highlight_count", "error", "cleanup_status")}
            downloads = [dict(rank=rank, variant=variant, url=out["download_path"], filename=out.get("filename"))
                         for rank, entry in enumerate(data.get("highlights", data.get("episodes", [])), 1)
                         for variant, out in entry["outputs"].items() if out["download_path"]]
            records.append(dict(info, batch_id=row[0], count=len(sources), first_filename=sources[0],
                                timings=data.get("timings", {}), downloads=downloads))
        return dict(total=total, batches=records)

    def snapshot(self, batch_id: str) -> dict:
        with self._connect() as db:
            db.execute("BEGIN")
            data = self._batch_data(db, batch_id)
        # Ordinary status polling needn't hold a database lock during file checks.
        return self._snapshot(batch_id, *data)

    def _batch_data(self, db: sqlite3.Connection, batch_id: str):
        batch = db.execute("""
            SELECT variants, created_at, COALESCE(first_index, 1) AS first_index, folder, status AS cleanup_status
            FROM batches LEFT JOIN submissions ON submissions.batch_id=id
            LEFT JOIN media_cleanup ON media_cleanup.batch_id=id WHERE id=?
        """, (batch_id,)).fetchone()
        if batch is None:
            raise KeyError(batch_id)
        ranked = db.execute("SELECT * FROM ranked_batches WHERE batch_id = ?", (batch_id,)).fetchone()
        rows = db.execute(
            "SELECT * FROM episodes WHERE batch_id = ? ORDER BY position", (batch_id,)
        ).fetchall()
        checkpoints = {
            (row["job_id"], row["stage"]): json.loads(row["payload"])
            for row in db.execute("""
                SELECT checkpoints.* FROM checkpoints JOIN episodes ON episodes.id = checkpoints.job_id
                WHERE episodes.batch_id = ? AND (checkpoints.stage LIKE 'export/%'
                    OR checkpoints.stage IN ('decision', 'result'))
            """, (batch_id,))
        }

        return batch, ranked, rows, checkpoints

    def _snapshot(self, batch_id, batch, ranked, rows, checkpoints) -> dict:
        variants = json.loads(batch["variants"])
        metadata = dict(created_at=batch["created_at"], first_index=batch["first_index"],
                        cleanup_status=batch["cleanup_status"],
                        folder=batch["folder"], title=drama_title(rows[0]["name"]))
        counts = dict.fromkeys(_STATES, 0)

        def output_states(job, rank=None):
            job_id = job["id"]
            outputs = {}
            for variant in variants:
                key = variant if rank is None else f"{rank}/{variant}"
                output = checkpoints.get((job_id, f"export/{key}"), {})
                state = output.get("state", "queued")
                download_path = None
                if state == "ready":
                    if self._published_output_path(batch_id, job_id, output, batch["folder"]) is None:
                        state = "failed"
                        output = {"error": "成片文件已丢失或发生变化"}
                    else:
                        download_path = f"/episodes/{job_id}/outputs/{key}"
                elif rank is not None and job["state"] in _TERMINAL and state in {"queued", "running"}:
                    state = "failed"
                    output = {"error": "该版本未完成导出"}
                outputs[variant] = {"state": state, "error": output.get("error"), "download_path": download_path}
                if download_path and batch["folder"]:
                    outputs[variant]["filename"] = Path(output["path"]).name
            return outputs

        if ranked:
            job = rows[0]
            decision = checkpoints.get((job["id"], "decision"), {}).get("data", {})
            result = checkpoints.get((job["id"], "result"), {})
            issues = decision.get("issues", [])
            highlights = []
            for rank, item in enumerate(decision.get("highlights", []), 1):
                highlights.append({**item, "rank": rank, "outputs": output_states(job, rank)})
            ready = sum(output["state"] == "ready" for item in highlights for output in item["outputs"].values())
            total = len(highlights) * len(variants)
            state = job["state"]
            retryable = False
            if state in _TERMINAL:
                # Previously verified files can disappear after the worker finishes.
                if ready < total:
                    state = "partial" if ready else "failed"
                    retryable = True
                elif state != "completed":
                    legacy_failure = bool(issues) or (state == "failed" and not decision.get("shortage_reason"))
                    retryable = result.get("retryable", legacy_failure)
                    if ready:
                        state = "partial"
            counts[state] = 1
            return {**metadata, "id": batch_id, "job_id": job["id"], "variants": variants, "counts": counts,
                    "highlight_count": ranked["highlight_count"], "sources": json.loads(ranked["names"]),
                    "ready_count": ready, "output_count": total, "retryable": retryable and not batch["cleanup_status"],
                    "issues": issues,
                    "timings": result.get("timings", {}) if state in _TERMINAL else {},
                    "highlights": highlights, "state": state, "stage": job["stage"], "error": job["error"]}
        episodes = []
        for row in rows:
            job_id = row["id"]
            counts[row["state"]] += 1
            episodes.append({
                "id": job_id,
                "name": row["name"],
                "state": row["state"],
                "stage": row["stage"],
                "labels": json.loads(row["labels"]),
                "outputs": output_states(row),
                "error": row["error"],
            })
        return {**metadata, "id": batch_id, "variants": variants, "counts": counts, "episodes": episodes}
