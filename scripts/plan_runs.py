"""Plan the next launch order from a previous production.json, entirely offline."""
import argparse
from datetime import datetime
from heapq import heapify, heappop, heappush
import json
from math import isfinite
from pathlib import Path


def _read_runs(report):
    times, started = {}, {}
    for group in report["pairs"]:
        name, row = group["id"], group["after"]
        wall = row["delivery"]["wall_seconds"]
        if (not isinstance(name, str) or not name.strip() or name in times or row["kind"] != "fresh"
                or row["state"] != "completed" or row["selected"] != row["target"]
                or row.get("analysis", {}).get("complete") is False or not row["qa"]["verified"]
                or type(wall) not in (float, int) or not isfinite(wall) or wall <= 0):
            raise ValueError(f"Expected unique, completed, verified fresh runs, got {name!r}")
        times[name] = wall
        start = datetime.fromisoformat(row["delivery"]["start_local"])
        if start.utcoffset() is None:
            raise ValueError("Launch times must include a UTC offset")
        started[name] = start
    if not times:
        raise ValueError("No reference batches")
    return times, sorted(times, key=started.get)


def simulate(order, seconds, workers):
    """A free slot takes the next batch. Hold each batch's measured duration fixed."""
    if type(workers) is not int or workers < 1:
        raise ValueError("Workers must be positive")
    if not seconds or len(order) != len(seconds) or set(order) != set(seconds):
        raise ValueError("The order must contain every reference group exactly once")
    queue = [(0, i+1) for i in range(min(workers, len(order)))]
    heapify(queue)
    entries = []
    for name in order:
        start, slot = heappop(queue)
        finish = start + seconds[name]
        entries.append(dict(id=name, slot=slot, start_seconds=round(start, 3), finish_seconds=round(finish, 3)))
        heappush(queue, (finish, slot))
    return dict(order=order, slots=entries, simulated_seconds=round(max(queue)[0], 3))


def plan(reference, workers, observed=None):
    durations, initial = _read_runs(reference)
    longest = sorted(initial, key=durations.get, reverse=True)
    baseline = simulate(initial, durations, workers)
    proposal = simulate(longest, durations, workers)
    # Longest processing time first is a heuristic. Keep the original order
    # when it already finishes as early or earlier in this model.
    preferred = proposal if proposal["simulated_seconds"] < baseline["simulated_seconds"] else baseline
    result = dict(workers=workers, original=baseline, recommended=preferred,
                  note="离线排程估算。固定各组耗时，忽略启动间隔、资源竞争和模型波动，不修改服务队列。")
    if observed is not None:
        measured, actual = _read_runs(observed)
        result["replay"] = dict(original=simulate(initial, measured, workers),
                                recommended=simulate(preferred["order"], measured, workers),
                                actual_order=simulate(actual, measured, workers))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--observed", type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    try:
        reference = json.loads(args.reference.read_text(encoding="utf8"))
        observed = json.loads(args.observed.read_text(encoding="utf8")) if args.observed else None
        result = plan(reference, args.workers, observed)
        if args.out:
            with args.out.open("x", encoding="utf8") as stream:
                json.dump(result, stream, ensure_ascii=False, indent=2, allow_nan=False)
        print(json.dumps(result, ensure_ascii=False))
    except (KeyError, TypeError, ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
