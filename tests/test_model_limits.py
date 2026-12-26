import json
import os
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import httpx
import pytest

from clipper import model, runner
from clipper.narrative import InvalidStoryEvidence, Story
from clipper.selection import Alternates, Ranking, Screening, Shortlist
from clipper.store import Store


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fake")
    monkeypatch.setenv("QWEN_MODEL", "primary")
    monkeypatch.delenv("QWEN_REVIEW_MODEL", raising=False)
    for stage in ("ANALYSIS", "RANKING", "REVIEW"):
        for setting in ("TIMEOUT_SECONDS", "MAX_TOKENS"):
            monkeypatch.delenv(f"QWEN_{stage}_{setting}", raising=False)
    monkeypatch.setattr(model.httpx, "post", lambda *a, **kw: pytest.fail("unexpected HTTP request"))


def reply(value, *, reason="stop", tokens=1):
    return httpx.Response(200, request=httpx.Request("POST", "https://model.invalid"),
                          json={"choices": [{"message": {"content": json.dumps(value)},
                                             "finish_reason": reason}],
                                "usage": {"total_tokens": tokens}})


def test_malformed_replies_have_separate_counters_without_recording_payloads(monkeypatch):
    client = model.QwenModel()
    broken = reply({}).json()
    broken["choices"][0]["message"]["content"] = '{"private":'
    result = reply(dict(highlights=[])).json()
    result["usage"].update(invalid_json=30, invalid_schema=40)
    responses = iter([broken, reply(dict(private="secret")).json(), result])
    monkeypatch.setattr(model.httpx, "post", lambda *a, **kw: httpx.Response(
        200, request=httpx.Request("POST", "https://model.invalid"), json=next(responses)))
    runner._RetryingModel(client).ask("test", [], Shortlist)
    assert client.usage["requests"] == 3 and client.usage["retries"] == 2
    assert client.usage["invalid_json"] == client.usage["invalid_schema"] == 1
    assert "private" not in str(client.usage) and "secret" not in str(client.usage)


def test_remote_usage_cannot_override_local_counters(monkeypatch):
    data = reply(dict(highlights=[])).json()
    data["usage"].update(timeouts=2, rate_limits=1, requests=99, retries=999,
                         prompt_tokens=3, completion_tokens=-4, total_tokens=5)
    monkeypatch.setattr(model.httpx, "post", lambda *a, **kw: httpx.Response(
        200, request=httpx.Request("POST", "https://model.invalid"), json=data))
    client = model.QwenModel()
    client.ask("test", [], Shortlist)
    assert client.usage["requests"] == 1
    assert client.usage["prompt_tokens"] == 3 and client.usage["total_tokens"] == 5
    assert not {"rate_limits", "timeouts", "retries", "completion_tokens"}.intersection(client.usage)


@pytest.mark.parametrize("prompt,completion,cached,metered,expected_cache", [
    (400, 50, 125, 1, 125),
    (400, 0, 400, 1, 400),
    (400, 50, 401, 1, None),
    (400, 50, True, 1, None),
    (400, 50, -1, 1, None),
    (400, 50, "10", 1, None),
    (0, 0, 0, 1, 0),
    (None, 50, 0, 0, None),
    (-3, 50, 0, 0, None),
    (True, 50, 0, 0, None),
    (400, -1, 4, 0, 4),
    (400, False, 4, 0, 4),
])
def test_token_coverage_and_cached_input_validation(monkeypatch, prompt, completion, cached, metered,
                                                     expected_cache):
    data = reply(dict(highlights=[])).json()
    data["usage"] = dict(prompt_tokens=prompt, completion_tokens=completion,
                         prompt_tokens_details={"cached_tokens": cached},
                         cached_tokens=999, metered_requests=999)
    monkeypatch.setattr(model.httpx, "post", lambda *a, **kw: httpx.Response(
        200, request=httpx.Request("POST", "https://model.invalid"), json=data))
    client = model.QwenModel()
    client.ask("test", [], Shortlist)
    assert client.usage.get("metered_requests", 0) == metered
    assert client.usage.get("cached_tokens") == expected_cache


def test_metered_counts_include_truncated_replies_and_exclude_partial_usage(monkeypatch):
    data = reply(dict(highlights=[]), reason="length").json()
    data["usage"] = dict(prompt_tokens=120, completion_tokens=40, prompt_tokens_details={"cached_tokens": 75})
    complete = reply(dict(highlights=[])).json()
    complete["usage"].update(prompt_tokens=200, completion_tokens=5, prompt_tokens_details=None)
    responses = iter([httpx.Response(200, request=httpx.Request("POST", "https://model.invalid"), json=d)
                      for d in (data, complete, reply(dict(highlights=[])).json())])
    monkeypatch.setattr(model.httpx, "post", lambda *a, **kw: next(responses))
    client = model.QwenModel()
    runner._RetryingModel(client).ask("first", [], Shortlist)
    client.ask("second", [], Shortlist)
    assert client.usage["requests"] == 3
    assert client.usage["metered_requests"] == 2
    assert client.usage["prompt_tokens"] == 320 and client.usage["completion_tokens"] == 45
    assert client.usage["cached_tokens"] == 75


def test_limits_and_review_routing(monkeypatch):
    settings = []

    def post(url, headers, content, timeout):
        data = json.loads(b"".join(content))
        settings.append((data["model"], data["max_tokens"], timeout.read))
        return reply(dict(characters=[], scenes=[], dialogue=[], highlights=[], event_ids=[], title="转折",
                          matches_event=True, missing_payoff=False, broken_speech=False,
                          misleading=False, missing_referent=False, abrupt_audio=False,
                          requires_backstory=False, opening=5, conflict=5, ending=4, comment="ok"))

    monkeypatch.setattr(model.httpx, "post", post)
    client = model.QwenModel()
    assert client.review_model == client.model
    schemas = (Story, Shortlist, Alternates, Ranking, Screening)
    for schema in schemas:
        client.ask("test", [], schema)
    assert settings == [("primary", 12288, 180)] + [("primary", 8192, 90)] * 3 + [("primary", 1024, 60)]
    settings.clear()
    monkeypatch.setenv("QWEN_REVIEW_MODEL", "review")
    monkeypatch.setenv("QWEN_REVIEW_TIMEOUT_SECONDS", "35.5")
    monkeypatch.setenv("QWEN_RANKING_MAX_TOKENS", "4096")
    monkeypatch.setenv("QWEN_ANALYSIS_TIMEOUT_SECONDS", "240")
    client = model.QwenModel()
    for schema in schemas:
        client.ask("test", [], schema)
    assert settings == [("primary", 12288, 240)] + [("primary", 4096, 90)] * 3 + [("review", 1024, 35.5)]
    with client.review_context(True):
        client.ask("complex", [], Screening)
    client.ask("ordinary", [], Screening)
    assert settings[-2:] == [("primary", 1024, 35.5), ("review", 1024, 35.5)]


@pytest.mark.parametrize("key,value", [("TIMEOUT_SECONDS", "nan"), ("TIMEOUT_SECONDS", "0"),
                                       ("MAX_TOKENS", "-10")])
def test_nonpositive_or_unbounded_limits_rejected(monkeypatch, key, value):
    monkeypatch.setenv("QWEN_ANALYSIS_" + key, value)
    with pytest.raises(ValueError):
        model.QwenModel()


def test_retry_after_and_timeout_charged_to_stage(monkeypatch, caplog, tmp_path):
    responses = iter([httpx.Response(429, headers={"Retry-After": "4"},
                                     request=httpx.Request("POST", "https://model.invalid")),
                      httpx.ReadTimeout("slow"), reply({"highlights": []})])
    waits = []

    def post(*a, **kw):
        response = next(responses)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(model.httpx, "post", post)
    monkeypatch.setattr(runner, "sleep", waits.append)
    monkeypatch.setattr(runner, "uniform", lambda *a: 0)
    client = model.QwenModel()
    store = Store(tmp_path)
    store.create_batch([("a", BytesIO(b"A"))], {"highlight"}, 1)
    job = store.claim_next()
    runner._run_stage(store, job, "candidates", client, {"model": client.model},
                      lambda: runner._RetryingModel(client).ask("test", [], Ranking),
                      lambda _: {"state": "ready"})
    saved = store.checkpoint(job.id, "candidates")
    usage = saved["usage"]
    assert saved["attempts"] == 1
    assert usage["requests"] == 3 and usage["retries"] == 2
    assert usage["rate_limits"] == usage["timeouts"] == 1
    assert usage["retry_wait_ms"] == 6000 and waits == [4, 2]
    assert "HTTP 429" in caplog.text and "ReadTimeout" in caplog.text
    assert client.transfer.retries == 0


def test_truncation_and_invalid_evidence_share_one_retry_budget(monkeypatch, tmp_path):
    responses = iter([reply({}, reason="length"), reply({"highlights": []}), reply({}, reason="length")])
    monkeypatch.setattr(model.httpx, "post", lambda *a, **kw: next(responses))
    client = model.QwenModel()
    store = Store(tmp_path)
    store.create_batch([("a", BytesIO(b"A"))], {"highlight"}, 1)
    job = store.claim_next()

    def plan():
        runner._RetryingModel(client).ask("test", [], Ranking)
        raise InvalidStoryEvidence("empty plan")

    with pytest.raises(runner._RequestFailed, match="max_tokens"):
        runner._run_stage(store, job, "candidates", client, {"model": client.model}, plan, dict)
    saved = store.checkpoint(job.id, "candidates")
    assert saved["attempts"] == 2 and saved["state"] == "failed"
    assert saved["usage"]["requests"] == saved["usage"]["total_tokens"] == 3
    assert saved["usage"]["truncated"] == saved["usage"]["retries"] == 2


def test_worker_usage_isolated_and_previous_context_restored(monkeypatch):
    barrier = Barrier(2)
    client = model.QwenModel()
    client.begin_batch()
    shared = client.transfer

    def post(*a, content, **kw):
        payload = json.loads(b"".join(content))
        text = payload["messages"][0]["content"][-1]["text"]
        barrier.wait(timeout=10)
        return reply({"highlights": []}, tokens=int(text[0]))

    def worker(n):
        previous = client.transfer
        client.record_retry(0)
        with pytest.raises(RuntimeError, match="test"):
            with client.window_context(shared):
                assert client.transfer is shared and not client.usage
                client.ask(str(n), [], Ranking)
                assert client.usage["total_tokens"] == n
                client.transfer.disconnected()
                raise RuntimeError("test")
        assert client.transfer is previous and previous.sent == 0
        assert client.usage == {"retries": 1, "retry_wait_ms": 0}

    monkeypatch.setattr(model.httpx, "post", post)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(worker, (3, 7)))
    assert not client.usage and client.transfer is shared
    assert shared.sent > 0 and shared.retries == 2
    assert json.loads(json.dumps(vars(shared))) == vars(shared)


def test_transfer_paces_multiple_uploads_on_a_single_clock(monkeypatch):
    waits = []
    monkeypatch.setattr(model, "perf_counter", lambda: 0.0)
    monkeypatch.setattr(model, "sleep", waits.append)
    transfer = model.Transfer()
    transfer.limit = 1_000_000
    first = transfer.chunks(bytes(10_000))
    second = transfer.chunks(bytes(20_000))
    assert len(next(first)) == 10_000 and len(next(second)) == 20_000
    assert not list(first) and not list(second)
    assert waits == pytest.approx([0.01, 0.03])
    assert transfer.sent == 30_000


def test_two_batches_do_not_share_window_retry_caps(monkeypatch):
    client = model.QwenModel()
    barrier = Barrier(2)
    monkeypatch.setattr(runner, "sleep", lambda _: None)

    def worker(failed):
        client.begin_batch()
        batch = client.transfer
        batch.rate = 5_000_000
        for _ in range(3):
            with client.window_context(batch):
                barrier.wait(timeout=5)
                if failed:
                    assert runner._retry(client, "Story", httpx.ReadError("disconnected"), 0)
                    assert client.usage["retries"] == 1
        assert not client.usage
        before = client.transfer.snapshot()
        client.begin_batch()
        assert client.transfer.retries == client.transfer.limit == 0
        return before

    with ThreadPoolExecutor(2) as pool:
        capped, normal = pool.map(worker, (True, False))
    assert capped["limit"] == 4_000_000 and capped["retries"] == 3
    assert normal["limit"] == normal["retries"] == 0


def test_broken_upload_accounted_before_retry_even_if_http_keeps_iterator(monkeypatch):
    now = 0.0
    client = model.QwenModel()
    held = []
    monkeypatch.setattr(model, "perf_counter", lambda: now)
    monkeypatch.setattr(runner, "sleep", lambda _: None)

    def interrupted(*args, content, **kwargs):
        nonlocal now
        held.append(content)
        next(content)
        now += .01
        next(content)
        now += .01
        # The second chunk is in doubt. Only the first was fully consumed.
        raise httpx.WriteError("upload interrupted")

    monkeypatch.setattr(model.httpx, "post", interrupted)
    with pytest.raises(runner._RequestFailed):
        runner._RetryingModel(client).ask("x" * 160000, [], Ranking)
    assert len(held) == 3
    assert client.transfer.retries == 2
    assert client.transfer.sent == 3 * 65536
    assert client.transfer.rate == pytest.approx(65536 / .02)
    assert all(not list(body) for body in held)
    assert client.usage["transport_errors"] == 3


def test_oversized_preview_skips_direct_upload_probe(tmp_path, monkeypatch):
    src = tmp_path / "large.mp4"
    src.write_bytes(bytes(100_001))
    probes = []

    def fast(path):
        probes.append(path)
        return SimpleNamespace(duration_ms=2000, has_audio=False)

    def encode(cmd, **kw):
        assert "fps=6" in cmd[cmd.index("-vf") + 1]
        assert cmd[cmd.index("-preset") + 1] == "veryfast"
        Path(cmd[-1]).write_bytes(b"proxy")

    monkeypatch.setattr(model, "_probe", lambda *a: pytest.fail("duplicate stream probe"))
    monkeypatch.setattr(model, "fast_probe", fast)
    monkeypatch.setattr(model.subprocess, "run", encode)
    part = model._video(src, tmp_path, 0, 100_000)
    assert probes == [src] and part["video_url"]["url"].endswith(",cHJveHk=")


@pytest.fixture
def preview(tmp_path, monkeypatch):
    source = tmp_path / "preview.mp4"
    source.write_bytes(b"clip")
    prepared, sent = [], []

    def video(path, directory, index, budget):
        prepared.append((path.read_bytes(), budget))
        return {"type": "video_url", "video_url": {"url": str(len(prepared))}}

    def post(*args, content, **kwargs):
        sent.append(b"".join(content))
        return reply(dict(title="复核", matches_event=True, missing_payoff=False,
                          broken_speech=False, misleading=False, missing_referent=False, abrupt_audio=False,
                          requires_backstory=False, opening=4, conflict=5, ending=4, comment="ok", highlights=[]))

    monkeypatch.setattr(model, "_video", video)
    monkeypatch.setattr(model.httpx, "post", post)
    return model.QwenModel(), source, prepared, sent


@pytest.mark.parametrize("change", [None, "bytes", "budget", "path"])
def test_review_prefetch_rechecks_content_and_never_sends_from_worker(preview, monkeypatch, change):
    client, src, prepared, sent = preview
    with ThreadPoolExecutor(1) as pool:
        entry = pool.submit(client.prefetch_review_media, src).result(timeout=5)
    assert not sent and not client.usage and len(prepared) == 1
    if change == "bytes":
        modified = src.stat().st_mtime_ns
        src.write_bytes(b"edit")
        os.utime(src, ns=(modified, modified))
    elif change == "budget":
        monkeypatch.setattr(model, "_INLINE_BYTES", model._INLINE_BYTES // 2)
    elif change == "path":
        src = src.rename(src.with_name("fixed.mp4"))
    ready = []
    with client.review_media_cache(prepared=entry, on_ready=lambda: ready.append(len(sent))):
        client.ask("review", [src], Screening)
        client.ask("review", [src], Screening)
    assert ready == [0] and len(sent) == 2 and sent[0] == sent[1]
    assert len(prepared) == (2 if change else 1)
    assert client.usage["media_cache_hits"] == (1 if change else 2)
    assert prepared[-1] == (src.read_bytes(), model._INLINE_BYTES)


def test_review_retry_reuses_bytes_but_counts_both_uploads(preview, monkeypatch):
    client, src, prepared, sent = preview
    post = model.httpx.post

    def interrupted_once(*args, **kwargs):
        response = post(*args, **kwargs)
        if len(sent) == 1:
            raise httpx.RemoteProtocolError("connection interrupted")
        return response

    monkeypatch.setattr(model.httpx, "post", interrupted_once)
    monkeypatch.setattr(runner, "sleep", lambda _: None)
    ready = []
    with client.review_media_cache(on_ready=lambda: ready.append(len(sent))):
        result = runner._RetryingModel(client).ask("review", [src], Screening)
    assert ready == [0]
    assert result.accepted and len(prepared) == 1
    assert len(sent) == 2 and sent[0] == sent[1]
    assert client.transfer.sent == sum(map(len, sent))
    assert client.transfer.retries == 1
    assert client.usage["requests"] == 2 and client.usage["retries"] == 1
    assert client.usage["media_cache_hits"] == client.usage["media_prepared"] == 1
    assert client.usage["media_prepare_ms"] >= 0
    assert all(type(v) is int for v in client.usage.values())


def test_review_cache_checks_content_and_budget_and_keeps_only_one_entry(preview, monkeypatch):
    client, src, prepared, _ = preview
    budget = model._INLINE_BYTES
    with client.review_media_cache():
        client.ask("review", [src], Screening)
        modified = src.stat().st_mtime_ns
        src.write_bytes(b"edit")
        os.utime(src, ns=(modified, modified))
        client.ask("review", [src], Screening)
        monkeypatch.setattr(model, "_INLINE_BYTES", budget // 2)
        client.ask("review", [src], Screening)
        monkeypatch.setattr(model, "_INLINE_BYTES", budget)
        client.ask("review", [src], Screening)
    assert prepared == [(b"clip", budget), (b"edit", budget),
                        (b"edit", budget // 2), (b"edit", budget)]


def test_media_cache_is_local_to_one_screening_stage_and_thread(preview):
    client, src, prepared, _ = preview
    with pytest.raises(RuntimeError, match="finished"):
        with client.review_media_cache():
            client.ask("review", [src], Screening)
            with ThreadPoolExecutor(1) as pool:
                pool.submit(client.ask, "review", [src], Screening).result(timeout=10)
            client.ask("rank", [src], Ranking)
            with client.window_context(client.transfer):
                client.ask("review", [src], Screening)
            assert len(prepared) == 4
            client.ask("review", [src], Screening)
            assert len(prepared) == 4
            raise RuntimeError("finished")
    with client.review_media_cache():
        client.ask("review", [src], Screening)
    client.ask("review", [src], Screening)
    assert len(prepared) == 6 and client.usage["media_cache_hits"] == 1


def test_preview_changed_during_preparation_is_never_uploaded(preview, monkeypatch):
    client, src, _, sent = preview
    video = model._video

    def replace(*args):
        part = video(*args)
        src.write_bytes(b"different preview")
        return part

    monkeypatch.setattr(model, "_video", replace)
    ready = []
    with client.review_media_cache(on_ready=lambda: ready.append("ready")):
        with pytest.raises(ValueError, match="Preview changed"):
            client.ask("review", [src], Screening)
        assert not sent and not ready
        monkeypatch.setattr(model, "_video", video)
        client.ask("review", [src], Screening)
    assert ready == ["ready"] and len(sent) == 1 and client.usage["media_prepared"] == 1


def test_prefetch_once_after_serialization_before_http_and_outside_request_timing(preview, monkeypatch):
    client, src, _, sent = preview
    events = []
    clock = [0.0]
    original = model.json.dumps

    def dumps(obj, **kw):
        result = original(obj, **kw)
        if isinstance(obj, dict) and "messages" in obj:
            events.append("body")
        return result

    def ready():
        events.append(("ready", len(sent)))
        clock[0] += 20

    monkeypatch.setattr(model, "perf_counter", lambda: clock[0])
    monkeypatch.setattr(model.json, "dumps", dumps)
    with client.review_media_cache(on_ready=ready):
        client.ask("rank", [], Ranking)
        with client.review_media_cache(on_ready=lambda: events.append("nested")):
            client.ask("review", [src], Screening)
        client.ask("review", [src], Screening)
        client.ask("review", [src], Screening)
    client.ask("review", [src], Screening)
    assert events == ["body", "body", "nested", "body", ("ready", 2), "body", "body"]
    assert client.usage["response_ms"] == 0 and client.usage["media_prepare_ms"] == 0


def test_prefetch_failure_does_not_abort_screening_or_leak_details(preview, caplog):
    client, src, _, sent = preview

    def unavailable():
        raise RuntimeError("private path")

    with client.review_media_cache(on_ready=unavailable):
        assert client.ask("review", [src], Screening).accepted
    assert len(sent) == 1 and "private path" not in caplog.text
