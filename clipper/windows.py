"""Bound concurrency within one batch and keep source order on reassembly."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import os

def recovery_cut(window, ends):
    """Prefer a real episode boundary in the middle half of a long failed window."""
    start, end = window.start_ms, window.end_ms
    midpoint = (start+end)//2
    margin = max(60_000, (end-start)//4)
    return min((t for t in ends if start+margin <= t <= end-margin),
               key=lambda t: abs(t-midpoint), default=midpoint)


def worker_count(model):
    # Custom adapters can opt in by isolating per-thread usage and accepting
    # the parent transfer budget. Never assume a third-party adapter is safe.
    if not callable(getattr(model, "window_context", None)):
        return 1
    try:
        workers = int(os.getenv("CLIPPER_WINDOW_WORKERS", "3"))
    except ValueError:
        raise ValueError("CLIPPER_WINDOW_WORKERS must be an integer from 1 to 4") from None
    if not 1 <= workers <= 4:
        raise ValueError("CLIPPER_WINDOW_WORKERS must be an integer from 1 to 4")
    return workers


def map_windows(model, windows, read, workers):
    """Keep only the configured number in flight, even for very long batches."""
    if workers <= 1 or len(windows) <= 1:
        return [read(window) for window in windows]
    transfer = model.transfer

    def process(window):
        with model.window_context(transfer):
            return read(window)

    values = [None] * len(windows)
    remaining = iter(enumerate(windows))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="story") as pool:
        pending = {}
        while True:
            while len(pending) < workers:
                item = next(remaining, None)
                if item is None:
                    break
                i, window = item
                pending[pool.submit(process, window)] = i
            if not pending:
                return values
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                values[pending.pop(future)] = future.result()
