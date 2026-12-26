"""Window-local HTTP read limits and existing retry accounting, entirely offline."""
import json

import httpx
import pytest

from clipper import model, runner
from clipper.narrative import Story
from clipper.selection import Ranking
from clipper.usage import BatchUsage


@pytest.fixture
def proxy(monkeypatch, tmp_path):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "offline")
    monkeypatch.delenv("QWEN_ANALYSIS_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("QWEN_RANKING_TIMEOUT_SECONDS", raising=False)
    monkeypatch.setattr(runner, "sleep", lambda _: None)
    monkeypatch.setattr(model, "_video", lambda path, *args: {"proxy": path.read_text()})
    path = tmp_path / "window.mp4"
    path.write_text("test")
    return path


def _simulate(monkeypatch, outcomes):
    calls = []
    events = iter(outcomes)

    def post(url, *, content, timeout, **kwargs):
        calls.append((timeout.read, b"".join(content)))
        event = next(events)
        if isinstance(event, Exception):
            raise event
        if event > timeout.read:
            raise httpx.ReadTimeout("slow")
        value = dict(characters=[], scenes=[], dialogue=[], highlights=[])
        return httpx.Response(200, request=httpx.Request("POST", "https://test.invalid"),
                              json={"choices": [{"message": {"content": json.dumps(value)}}],
                                    "usage": {"prompt_tokens": 90, "completion_tokens": 10}})

    monkeypatch.setattr(model.httpx, "post", post)
    return calls


def test_recovery_after_two_read_timeouts_preserves_media_and_metering(monkeypatch, proxy):
    calls = _simulate(monkeypatch, [200, 200, 83.5])
    client = model.QwenModel()
    with client.story_media_cache():
        assert runner._RetryingModel(client).ask("same", [proxy], Story).scenes == []
    assert [t for t, body in calls] == [180, 120, 120]
    assert len(set(body for t, body in calls)) == 1
    assert client.transfer.sent == 3 * len(calls[0][1])
    assert client.transfer.retries == 0
    totals = BatchUsage()
    totals.record("narrative/0", client.usage)
    usage = totals.snapshot()["analysis"]
    assert usage["media_prepared"] == 1 and usage["media_cache_hits"] == 2
    assert usage["requests"] == 3 and usage["retries"] == 2
    assert usage["timeouts"] == usage["analysis_read_timeouts"] == usage["shortened_reads"] == 2
    assert usage["metered_requests"] == 1 and usage["prompt_tokens"] == 90


def test_read_timeouts_do_not_expand_retry_budget(monkeypatch, proxy):
    calls = _simulate(monkeypatch, [200, 200, 200, 1])
    client = model.QwenModel()
    with client.story_media_cache(), pytest.raises(runner._RequestFailed):
        runner._RetryingModel(client).ask("story", [proxy], Story)
    assert [t for t, body in calls] == [180, 120, 120]
    assert client.usage["analysis_read_timeouts"] == 3
    assert client.usage["shortened_reads"] == client.usage["retries"] == 2


@pytest.mark.parametrize("seconds", ["10", "180", "240"])
def test_explicit_timeout_applies_to_every_attempt(monkeypatch, proxy, seconds):
    monkeypatch.setenv("QWEN_ANALYSIS_TIMEOUT_SECONDS", seconds)
    calls = _simulate(monkeypatch, [300, 1])
    client = model.QwenModel()
    with client.story_media_cache():
        runner._RetryingModel(client).ask("story", [proxy], Story)
    assert [t for t, body in calls] == [float(seconds)] * 2
    assert client.usage["analysis_read_timeouts"] == 1
    assert not client.usage.get("shortened_reads")


@pytest.mark.parametrize("error", [httpx.WriteTimeout, httpx.ConnectTimeout, httpx.ReadError])
def test_other_errors_do_not_change_the_read_limit(monkeypatch, proxy, error):
    calls = _simulate(monkeypatch, [error("failed"), 1])
    client = model.QwenModel()
    with client.story_media_cache():
        runner._RetryingModel(client).ask("story", [proxy], Story)
    assert [t for t, body in calls] == [180, 180]
    assert not client.usage.get("analysis_read_timeouts") and not client.usage.get("shortened_reads")
    assert client.transfer.retries == int(error is httpx.ReadError)


def test_only_identical_request_in_one_window_is_shortened(monkeypatch, proxy):
    calls = _simulate(monkeypatch, [200, 1, 1, 1, 1, 1])
    client = model.QwenModel()
    with client.story_media_cache():
        with pytest.raises(httpx.ReadTimeout):
            client.ask("story", [proxy], Story)
        client.ask("story", [proxy], Ranking)
        client.ask("other", [proxy], Story)
        client.ask("story", [proxy], Story)
        proxy.write_text("edit")
        client.ask("story", [proxy], Story)
    proxy.write_text("test")
    with client.story_media_cache():
        client.ask("story", [proxy], Story)
    assert [t for t, body in calls] == [180, 90, 180, 120, 180, 180]
    assert client.usage["shortened_reads"] == 1
