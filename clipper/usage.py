"""Per-run model counters shared by the batch's window workers."""
from threading import Lock


_COUNTERS = (
    "requests", "response_ms", "prompt_tokens", "completion_tokens", "total_tokens",
    "metered_requests", "cached_tokens",
    "invalid_json", "invalid_schema",
    "retries", "retry_wait_ms", "timeouts", "rate_limits", "server_errors",
    "analysis_read_timeouts", "shortened_reads",
    "transport_errors", "truncated", "media_prepare_ms", "media_cache_hits", "media_prepared",
)


def estimate_cost(usage: dict, *, endpoint: str, model: str, review_model: str) -> dict | None:
    """List price of reported tokens only. Never infer prices for other routes."""
    if (endpoint != "https://dashscope.aliyuncs.com/compatible-mode/v1"
            or model != "qwen3.8-omni-flash" or review_model != model):
        return None
    # Beijing, CNY per million: https://help.aliyun.com/zh/model-studio/model-pricing
    rates = dict(input=0.8, cached=0.1, output=2.7)
    amounts = {}
    requests = metered = 0
    for phase, counts in usage.items():
        requests += counts.get("requests", 0)
        metered += counts.get("metered_requests", 0)
        prompt = counts.get("prompt_tokens", 0)
        cached = counts.get("cached_tokens", 0)
        output = counts.get("completion_tokens", 0)
        if not 0 <= cached <= prompt or output < 0:
            return None
        amounts[phase] = ((prompt - cached) * rates["input"] + cached * rates["cached"]
                          + output * rates["output"]) / 1_000_000
    if not metered or metered > requests:
        return None
    return dict(model=model, cny_per_million=rates, requests=requests, metered_requests=metered,
                estimated_cny=round(sum(amounts.values()), 7),
                phase_cny={phase: round(amount, 7) for phase, amount in amounts.items()})


class BatchUsage:
    def __init__(self):
        self._lock = Lock()
        self._phases = {phase: dict.fromkeys(_COUNTERS, 0) for phase in ("analysis", "ranking", "review")}

    def record(self, name: str, usage: dict) -> None:
        """Add a single stage's new deltas, excluding historical checkpoint usage."""
        if name.startswith("narrative/"):
            phase = "analysis"
        elif name in ("candidates", "reserves", "window_reserves"):
            phase = "ranking"
        elif name.startswith("review/"):
            phase = "review"
        else:
            return
        with self._lock:
            counts = self._phases[phase]
            for key in _COUNTERS:
                value = usage.get(key)
                if type(value) is int and value > 0:
                    counts[key] += value

    def snapshot(self) -> dict[str, dict[str, int]]:
        """Only include reported token counts. Concurrent response times are summed."""
        with self._lock:
            return {phase: counts.copy() for phase, counts in self._phases.items()}
