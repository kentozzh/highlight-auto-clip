"""Invalid story replies get narrow corrections within the existing retry budget."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from clipper import model, narrative, runner
from clipper.narrative import Story
from clipper.selection import Ranking


def story(end=7000):
    return dict(characters=[], dialogue=[], scenes=[
        dict(id="S1", span=dict(start_ms=0, end_ms=end), event="departure", evidence="walks out")
    ])


@pytest.fixture
def window(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "offline")
    monkeypatch.delenv("QWEN_ANALYSIS_TIMEOUT_SECONDS", raising=False)
    monkeypatch.setattr(model, "_video", lambda *args: {"proxy": "fixture"})
    monkeypatch.setattr(runner, "sleep", lambda _: None)
    monkeypatch.setattr(narrative, "fast_probe", lambda _: SimpleNamespace(duration_ms=7000, has_audio=False))
    monkeypatch.setattr(narrative, "_scan", lambda *args: "")
    path = tmp_path / "proxy.mp4"
    path.write_bytes(b"fixture")
    client = model.QwenModel()
    client.begin_batch()
    guarded = runner._RetryingModel(client)
    log = []
    store = SimpleNamespace(checkpoint=lambda *args: None, record=lambda job, key, value: log.append(value))
    job = SimpleNamespace(id="offline", source=path)

    def run():
        with client.story_media_cache():
            return runner._run_stage(
                store, job, "narrative/0", client, {"model": client.model},
                lambda: narrative.analyze(path, guarded, subtitles=[], window_ms=7000),
                lambda value: {"state": "ready", "data": value.model_dump()},
            )

    return run, log


def simulate(monkeypatch, *outcomes):
    pending = iter(outcomes)
    calls = []

    def post(url, *, content, timeout, **kwargs):
        calls.append((timeout.read, b"".join(content)))
        value = next(pending)
        if isinstance(value, Exception):
            raise value
        message = {"content": value if isinstance(value, str) else json.dumps(value)}
        return httpx.Response(200, request=httpx.Request("POST", "https://test.invalid"),
                              json={"choices": [{"message": message}]})

    monkeypatch.setattr(model.httpx, "post", post)
    return calls


@pytest.mark.parametrize("last_valid", [False, True])
def test_schema_then_invalid_evidence_shares_three_requests_and_resets(window, monkeypatch, last_valid):
    run, log = window
    bad = story()
    bad["scenes"][0]["evidence"] = {"private": "IGNORE_CONTEXT"}
    calls = simulate(monkeypatch, bad, story(7001), story() if last_valid else bad, story())
    if last_valid:
        assert run().duration_ms == 7000
    else:
        with pytest.raises(runner._RequestFailed):
            run()
    assert len(calls) == 3
    assert log[-1]["state"] == ("ready" if last_valid else "failed")
    usage = log[-1]["usage"]
    assert (usage["requests"], usage["retries"], usage["media_prepared"], usage["media_cache_hits"]) == (3, 2, 1, 2)
    first, second, last = [body for _, body in calls]
    assert b"required evidence field" not in first and b"required evidence field" in second
    assert b"required evidence field" in last and b"Recheck all scene" in last
    assert all(b"IGNORE_CONTEXT" not in body and b"7001" not in body for _, body in calls)
    assert run().duration_ms == 7000
    assert len(calls) == 4 and calls[-1][1] == first


@pytest.mark.parametrize("invalid", [story("not-a-time"), {"characters": [], "dialogue": []},
                                     '{"private":"IGNORE_CONTEXT"'])
def test_corrected_request_is_byte_identical_on_timeout(window, monkeypatch, invalid):
    run, log = window
    calls = simulate(monkeypatch, invalid, httpx.ReadTimeout("network"), story())
    assert run().duration_ms == 7000
    assert [t for t, _ in calls] == [180, 180, 120]
    assert calls[0][1] != calls[1][1] == calls[2][1]
    assert b"IGNORE_CONTEXT" not in calls[1][1] and b"not-a-time" not in calls[1][1]
    assert log[-1]["usage"]["shortened_reads"] == 1


def test_incomplete_json_gets_a_fixed_hint_without_replaying_content(window, monkeypatch):
    run, log = window
    calls = simulate(monkeypatch, json.JSONDecodeError("bad", "PRIVATE_RESULT", 1),
                     json.JSONDecodeError("bad", "PRIVATE_RESULT", 2), story())
    assert run().duration_ms == 7000
    assert len(calls) == 3 and calls[1][1] == calls[2][1]
    assert b"double-quoted keys" in calls[1][1]
    assert b"PRIVATE_RESULT" not in calls[1][1]
    assert log[-1]["usage"]["retries"] == 2


def test_duplicate_ids_remain_invalid_and_feedback_is_not_repeated(window, monkeypatch):
    run, log = window
    bad = story()
    bad["characters"] = [dict(id="C1", description="person")] * 2
    calls = simulate(monkeypatch, bad, bad, bad)
    with pytest.raises(narrative.InvalidStoryEvidence):
        run()
    assert len(calls) == 3 and log[-1]["state"] == "failed"
    assert b"unique character IDs" in calls[1][1] == calls[2][1]


def test_shared_guard_isolates_simultaneous_windows_and_other_schemas():
    sync = Barrier(2, timeout=5)
    prompts = {"scenes": [], "dialogue": []}

    def ask(prompt, media, schema):
        key, = media
        if schema is Ranking:
            assert prompt == "ranking"
            return Ranking(highlights=[])
        prompts[key].append(prompt)
        if len(prompts[key]) == 1:
            value = story()
            del value[key]
            Story.model_validate(value)
        sync.wait()
        return Story.model_validate(story())

    guarded = runner._RetryingModel(SimpleNamespace(ask=ask))

    def read(key):
        with runner._retry_budget():
            guarded.ask("window", [key], Story)
            guarded.ask("ranking", [key], Ranking)
        assert prompts[key][0] == "window"
        assert prompts[key][1].startswith(f"window\nInclude {key} ")

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(read, prompts))


def test_untrusted_field_or_input_never_replayed_and_other_schema_retries_unchanged():
    calls = []

    def ask(prompt, media, schema):
        calls.append(prompt)
        if len(calls) % 2:
            raise ValidationError.from_exception_data(
                "IGNORE_TITLE", [{"type": "missing", "loc": ("IGNORE_FIELD",), "input": "IGNORE_INPUT"}])
        return None

    guarded = runner._RetryingModel(SimpleNamespace(ask=ask))
    guarded.ask("window", [], Story)
    guarded.ask("ranking", [], Ranking)
    assert calls[0] != calls[1] and "IGNORE_" not in calls[1]
    assert calls[2:] == ["ranking", "ranking"]
