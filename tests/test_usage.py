import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from clipper.usage import BatchUsage, estimate_cost


def test_price_is_limited_to_known_route_and_reported_tokens(monkeypatch):
    from clipper.model import QwenModel
    model = "qwen3.8-omni-flash"
    route = dict(endpoint="https://dashscope.aliyuncs.com/compatible-mode/v1",
                 model=model, review_model=model)
    usage = BatchUsage()
    assert estimate_cost(usage.snapshot(), **route) is None
    usage.record("review/a", dict(requests=1, timeouts=1))
    assert estimate_cost(usage.snapshot(), **route) is None
    usage.record("narrative/0", dict(requests=1, metered_requests=1, prompt_tokens=100_000,
                                     cached_tokens=20_000, completion_tokens=10_000))
    usage.record("review/b", dict(requests=1, metered_requests=1, prompt_tokens=50_000,
                                  completion_tokens=1_000))
    current = usage.snapshot()
    cost = estimate_cost(current, **route)
    assert cost["requests"] == 3 and cost["metered_requests"] == 2
    assert cost["phase_cny"] == {"analysis": 0.093, "ranking": 0, "review": 0.0427}
    assert cost["estimated_cny"] == 0.1357
    for key in route:
        assert estimate_cost(current, **{**route, key: "other"}) is None
    monkeypatch.setenv("DASHSCOPE_API_KEY", "offline")
    monkeypatch.setenv("DASHSCOPE_BASE_URL", route["endpoint"])
    monkeypatch.setenv("QWEN_MODEL", model)
    monkeypatch.setenv("QWEN_REVIEW_MODEL", model)
    assert QwenModel().estimate_cost(current) == cost
    current["analysis"]["cached_tokens"] = 100_001
    assert estimate_cost(current, **route) is None


def test_model_usage_aggregates_only_new_deltas_by_phase():
    usage = BatchUsage()
    usage.record("narrative/0", {"requests": 2, "response_ms": 230, "retries": 1,
                                 "total_tokens": 80, "prompt_tokens": 50, "completion_tokens": 30})
    usage.record("narrative/240000", {"requests": 1, "response_ms": 95, "total_tokens": 25})
    usage.record("candidates", {"requests": 1, "total_tokens": 75})
    usage.record("reserves", {"requests": 1, "total_tokens": 23})
    usage.record("review/abc", {"requests": 3, "timeouts": 1, "rate_limits": 1, "retries": 2,
                                "retry_wait_ms": 6000, "media_cache_hits": 2,
                                "media_prepared": 1, "media_prepare_ms": 290})
    usage.record("review/def", {"requests": 3, "server_errors": 1, "transport_errors": 1, "truncated": 1})
    result = usage.snapshot()
    assert set(result) == {"analysis", "ranking", "review"}
    analysis = result["analysis"]
    assert analysis["requests"] == 3 and analysis["response_ms"] == 325
    assert analysis["total_tokens"] == 105 and analysis["retries"] == 1
    assert analysis["prompt_tokens"] == 50 and analysis["completion_tokens"] == 30
    assert result["ranking"]["requests"] == 2 and result["ranking"]["total_tokens"] == 98
    review = result["review"]
    assert review["requests"] == 6 and review["total_tokens"] == 0
    assert all(review[k] == 1 for k in ("timeouts", "rate_limits", "server_errors", "transport_errors", "truncated"))
    assert review["retries"] == review["media_cache_hits"] == 2
    assert review["retry_wait_ms"] == 6000
    assert review["media_prepared"] == 1 and review["media_prepare_ms"] == 290


def test_snapshot_is_detached_and_filters_unrelated_or_invalid_metrics():
    usage = BatchUsage()
    empty = usage.snapshot()
    for stage in ("merge", "result", "decision", "export/1/highlight", "reviewer/abc", "narrative"):
        usage.record(stage, {"requests": 1})
    usage.record("review/private", {"requests": True, "retries": -2, "response_ms": float("nan"),
                                    "total_tokens": "42", "prompt_tokens": None, "unknown": 99,
                                    "error": "private", "details": {"prompt_tokens": 30}})
    assert json.loads(json.dumps(usage.snapshot(), allow_nan=False)) == empty
    usage.record("review/private", {"requests": 1})
    copy = usage.snapshot()
    copy["review"]["requests"] = 500
    assert usage.snapshot()["review"]["requests"] == 1
    assert BatchUsage().snapshot() == empty


def test_parallel_window_updates_are_atomic():
    usage = BatchUsage()
    ready = Barrier(4)

    def record(i):
        ready.wait(timeout=10)
        for _ in range(100):
            usage.record(f"narrative/{i}", {"requests": 1, "total_tokens": 7})
            current = usage.snapshot()["analysis"]
            assert current["total_tokens"] == 7 * current["requests"]

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(record, range(4)))
    assert usage.snapshot()["analysis"]["requests"] == 400
