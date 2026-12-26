"""Run queued episodes through one bounded worker pool per service process."""

import logging
from collections.abc import Callable
from sqlite3 import Error as SQLiteError
from threading import Condition, Lock, Thread
from time import monotonic

from .store import EpisodeJob, Store

_LOG = logging.getLogger(__name__)
_SHUTDOWN_GRACE_SECONDS = 10
_CLEANUP_INTERVAL = 300


class Scheduler:
    def __init__(self, store: Store, run: Callable[[EpisodeJob], None], limit: int):
        if limit < 1:
            raise ValueError("Episode worker limit must be positive")
        self._store = store
        self._run = run
        self._limit = limit
        self._lifecycle = Lock()
        self._changed = Condition()
        self._workers: list[Thread] = []
        self._active_workers = 0
        self._owner = None
        self._stopping = False
        self._revision = 0

    def start(self) -> None:
        with self._lifecycle:
            if any(worker.is_alive() for worker in self._workers):
                if self._stopping:
                    raise RuntimeError("Episode workers are still stopping")
                return
            # Recovery would otherwise enqueue another instance's paid work.
            self._owner = self._store.acquire_queue_lock()
            with self._changed:
                self._workers = []
                try:
                    self._store.requeue_interrupted()
                    if self._store.auto_cleanup:
                        self._store.recover_cleanup()
                    self._stopping = False
                    for index in range(self._limit):
                        worker = Thread(target=self._work, args=(index == 0 and self._store.auto_cleanup,),
                                        name=f"episode-worker-{index + 1}", daemon=True)
                        worker.start()
                        self._workers.append(worker)
                        self._active_workers += 1
                except BaseException:
                    self._stopping = True
                    self._changed.notify_all()
                    if not self._active_workers:
                        self._owner.close()
                        self._owner = None
                    raise

    def notify(self) -> None:
        """Wake idle workers after a batch has been committed."""
        with self._changed:
            self._revision += 1
            self._changed.notify_all()

    def stop(self) -> bool:
        """Stop taking jobs. Return whether the active workers drained in time."""
        with self._lifecycle:
            with self._changed:
                self._stopping = True
                self._changed.notify_all()
            deadline = monotonic() + _SHUTDOWN_GRACE_SECONDS
            for worker in self._workers:
                worker.join(max(0, deadline - monotonic()))
            if any(worker.is_alive() for worker in self._workers):
                _LOG.warning("Episode workers are still running after the shutdown grace period")
                return False
            self._workers.clear()
            return True

    def _work(self, maintenance: bool) -> None:
        try:
            self._process_jobs(maintenance)
        finally:
            # A bounded stop can return before an active job finishes. Only
            # the last worker can safely hand the queue to another process.
            with self._changed:
                self._active_workers -= 1
                if not self._active_workers:
                    self._owner.close()
                    self._owner = None

    def _process_jobs(self, maintenance: bool) -> None:
        next_cleanup = monotonic() + _CLEANUP_INTERVAL
        while True:
            with self._changed:
                if self._stopping:
                    return
                revision = self._revision

            retry_after = None
            try:
                if maintenance and monotonic() >= next_cleanup:
                    next_cleanup = monotonic() + _CLEANUP_INTERVAL
                    self._store.retry_cleanup()
                job = self._store.claim_next()
            except SQLiteError:
                _LOG.exception("Could not claim an episode")
                job = None
                retry_after = 1

            with self._changed:
                if job is None:
                    if maintenance and retry_after is None:
                        retry_after = max(0, next_cleanup - monotonic())
                    self._changed.wait_for(
                        lambda: self._stopping or self._revision != revision, timeout=retry_after,
                    )
                    continue
                if self._stopping:
                    # Startup will recover a claim that raced with shutdown.
                    return

            try:
                self._run(job)
            except Exception as error:
                _LOG.exception("Episode worker failed for %s", job.id)
                try:
                    self._store.record(job.id, "result", {
                        "state": "failed", "error": str(error) or type(error).__name__,
                    })
                except SQLiteError:
                    _LOG.exception("Could not record failure for episode %s", job.id)
