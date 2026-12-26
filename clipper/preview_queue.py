"""One local, speculative preview. The foreground owns all model and store writes."""
from concurrent.futures import ThreadPoolExecutor
from time import perf_counter


class PreviewQueue:
    def __init__(self, enabled):
        self.enabled = enabled
        self.pool = None
        self.pending = None
        self.future = None
        self.stats = dict(scheduled=0, used=0, discarded=0, failures=0, overlap_seconds=0.0,
                          media_prepared=0, media_failures=0, media_seconds=0.0)

    def offer(self, operation):
        self.pending = operation if self.enabled else None

    def start(self):
        """Called only once the current request body has been prepared."""
        if self.pending is None or self.future is not None:
            return
        operation, self.pending = self.pending, None

        def run():
            start = perf_counter()
            result = operation()
            return result, start, perf_counter()

        try:
            if self.pool is None:
                self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="preview")
            self.future = self.pool.submit(run)
            self.stats["scheduled"] += 1
        except Exception:
            # The regular selection path still owns this candidate.
            self.stats["failures"] += 1

    def take(self):
        self.pending = None
        if self.future is None:
            return None
        future, self.future = self.future, None
        needed = perf_counter()
        try:
            item, start, end = future.result()
        except Exception:
            self.stats["failures"] += 1
            return None
        self.stats["discarded"] += 1
        if item is not None:
            self.stats["overlap_seconds"] += max(0, min(needed, end)-start)
        return item

    def used(self):
        self.stats["used"] += 1
        self.stats["discarded"] -= 1

    def close(self):
        self.pending = None
        if self.pool is not None:
            if self.future is not None:
                self.future.cancel()
                self.stats["discarded"] += 1
            self.pool.shutdown(wait=True, cancel_futures=True)
            self.pool = self.future = None
