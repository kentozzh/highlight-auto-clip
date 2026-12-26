import httpx
import pytest

from clipper import runner
from clipper.model import Transfer


@pytest.mark.parametrize("rate,limits", [
    (10_000_000, [8_000_000, 6_400_000]),
    (2_200_000, [1_760_000, 1_408_000]),
    (1_300_000, [1_040_000, 1_000_000]),
    (1_100_000, [1_000_000, 1_000_000]),
    (1_000_000, [0, 0]),
    (800_000, [0, 0]),
])
def test_per_batch_disconnect_budget(rate, limits):
    transfer = Transfer()
    transfer.rate = rate
    for limit in limits:
        before = transfer.limit
        transfer.disconnected()
        transfer.disconnected()
        assert transfer.limit == before
        transfer.disconnected()
        assert transfer.limit == limit
    assert transfer.retries == 6 and transfer.streak == 0
    assert Transfer().retries == 0


def test_only_transport_disconnect_retries_count(monkeypatch):
    class Adapter:
        transfer = Transfer()

        def ask(self, *args):
            error = next(attempts)
            if error:
                raise error
            return "ok"

    monkeypatch.setattr(runner, "sleep", lambda seconds: None)
    client = Adapter()
    attempts = iter([httpx.ReadError("disconnected"), httpx.HTTPStatusError(
        "busy", request=httpx.Request("POST", "https://example.invalid"), response=httpx.Response(429)), None])
    assert runner._RetryingModel(client).ask("prompt", [], object) == "ok"
    assert client.transfer.retries == 1


def test_recovery_restarts_from_the_last_retry_and_preserves_original_limit(monkeypatch):
    now = 0.0
    monkeypatch.setattr("clipper.model.perf_counter", lambda: now)
    t = Transfer()
    t.limit, t.rate = 6_000_000, 5_000_000
    for _ in range(6):
        t.disconnected()
    assert t.limit == 3_200_000
    now = 299
    t.disconnected()
    now = 598
    assert t.snapshot()["limit"] == 3_200_000
    now = 599
    assert t.snapshot()["limit"] == 4_000_000
    assert t.streak == 0
    now = 899
    assert t.snapshot()["limit"] == 6_000_000
    now += 1800
    assert t.snapshot()["limit"] == 6_000_000
    assert t.recoveries == t.reductions == 2 and t.retries == 7


def test_idle_task_recovers_all_quiet_steps_before_next_chunk(monkeypatch):
    now = 0.0
    monkeypatch.setattr("clipper.model.perf_counter", lambda: now)
    monkeypatch.setattr("clipper.model.sleep", lambda s: pytest.fail("unexpected throttling"))
    t = Transfer()
    t.rate = 1_300_000
    for _ in range(9):
        t.disconnected()
    assert t.limit == 1_000_000 and t.reductions == 2
    now = 600
    assert b"".join(t.chunks(b"ok")) == b"ok"
    assert t.limit == 0 and t.recoveries == 2


def test_retry_after_a_quiet_interval_starts_a_new_streak(monkeypatch):
    now = 0.0
    monkeypatch.setattr("clipper.model.perf_counter", lambda: now)
    t = Transfer()
    t.rate = 8_000_000
    for _ in range(5):
        t.disconnected()
    now = 300
    t.disconnected()
    assert t.limit == 0 and t.streak == 1


def test_overlapping_uploads_share_bandwidth_and_exclude_idle_time(monkeypatch):
    now = 0.0
    monkeypatch.setattr("clipper.model.perf_counter", lambda: now)
    transfer = Transfer()
    a = transfer.chunks(bytes(2_000_000))
    b = transfer.chunks(bytes(2_000_000))
    next(a)
    now = .25
    next(b)
    now = .5
    list(a)
    now = 1
    list(b)
    assert transfer.sent == 4_000_000
    assert transfer.seconds == 1.25
    assert transfer.active_seconds == 1
    # A later small text request must not replace the batch's measurements.
    now = 121
    c = transfer.chunks(bytes(1_000))
    next(c)
    now += .001
    list(c)
    for _ in range(3):
        transfer.disconnected()
    assert transfer.active_seconds == pytest.approx(1.001)
    assert transfer.rate == pytest.approx(4_001_000 / 1.001)
    assert transfer.limit == pytest.approx(transfer.rate * .8)


def test_slow_actual_speed_prevents_another_reduction(monkeypatch):
    now = 0.0
    monkeypatch.setattr("clipper.model.perf_counter", lambda: now)
    monkeypatch.setattr("clipper.model.sleep", lambda _: None)
    transfer = Transfer()
    transfer.rate = 10_000_000
    for _ in range(3):
        transfer.disconnected()
    upload = transfer.chunks(bytes(800_000))
    next(upload)
    now = 1.0
    list(upload)
    for _ in range(3):
        transfer.disconnected()
    assert transfer.limit == 8_000_000 and transfer.reductions == 1
    assert transfer.rate == 800_000 and transfer.streak == 0
