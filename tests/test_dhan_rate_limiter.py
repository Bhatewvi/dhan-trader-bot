import json
import multiprocessing
import os
import time
from http.client import IncompleteRead
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
import requests
from urllib3.exceptions import ProtocolError

import dhan_rate_limiter as limiter


class SharedClock:
    def __init__(self, value):
        self.value = value

    def monotonic(self):
        return self.value.value

    def time(self):
        return 1_700_000_000 + self.monotonic()

    def sleep(self, delay):
        if delay == 0.05:
            time.sleep(0.002)
        else:
            with self.value.get_lock():
                self.value.value += delay


def concurrent_worker(directory, url, clock, active, ready, start, results):
    os.environ["DHAN_SHARED_LOCK_DIR"] = directory
    limiter.time = SharedClock(clock)
    ready.put(True)
    if not start.wait(20):
        raise RuntimeError("Test callers did not start")
    for _ in range(2):
        def send():
            with active.get_lock():
                active.value += 1
                assert active.value == 1
            timestamp = clock.value
            time.sleep(0.01)
            with active.get_lock():
                active.value -= 1
            return timestamp
        results.put(limiter.paced_call(url, send))


@pytest.mark.parametrize(("path", "interval"), [
    ("/marketfeed/quote", 1.15), ("/optionchain/expirylist", 3.15),
])
def test_three_processes_serialize_and_share_exact_pacing(tmp_path, path, interval):
    ctx = multiprocessing.get_context("spawn")
    clock, active = ctx.Value("d", 100.0), ctx.Value("i", 0)
    ready, results, start = ctx.Queue(), ctx.Queue(), ctx.Event()
    processes = [
        ctx.Process(target=concurrent_worker, args=(
            str(tmp_path), "https://api.dhan.co/v2" + path,
            clock, active, ready, start, results,
        )) for _ in range(3)
    ]
    try:
        for process in processes:
            process.start()
        for _ in processes:
            assert ready.get(timeout=30)
        start.set()
        timestamps = sorted(results.get(timeout=30) for _ in range(6))
        for process in processes:
            process.join(15)
            assert process.exitcode == 0
        assert all(b - a >= interval - 1e-9 for a, b in zip(timestamps, timestamps[1:]))
        assert timestamps[-1] - timestamps[0] == pytest.approx(5 * interval)
        state = json.loads((tmp_path / "dhan_rate_state.json").read_text())
        assert state[limiter.endpoint_bucket(path)]["monotonic"] == pytest.approx(timestamps[-1])
        assert active.value == 0
    finally:
        for process in processes:
            if process.pid is not None:
                if process.is_alive():
                    process.terminate()
                process.join(5)
        ready.close()
        results.close()


@pytest.fixture
def clock(monkeypatch):
    value = SimpleNamespace(now=100.0, sleeps=[])

    def sleep(delay):
        value.sleeps.append(delay)
        value.now += delay

    monkeypatch.setattr(limiter, "time", SimpleNamespace(
        monotonic=lambda: value.now, time=lambda: 1_700_000_000 + value.now, sleep=sleep,
    ))
    monkeypatch.setattr(limiter.random, "uniform", lambda *_: 0.0)
    return value


@pytest.mark.parametrize(("path", "interval"), [
    ("/marketfeed/ltp", 1.15), ("/marketfeed/ohlc", 1.15),
    ("/optionchain", 3.15), ("/charts/intraday", 0.25),
    ("/charts/historical", 0.25), ("/orders/123", 0.15),
])
def test_spacing_includes_response_time_and_failed_calls(clock, path, interval):
    starts = []

    def send():
        starts.append(clock.now)
        clock.now += 0.7
        if len(starts) == 1:
            raise requests.ConnectionError("simulated failure")

    with pytest.raises(requests.ConnectionError):
        limiter.paced_call(path, send)
    limiter.paced_call(path, send)
    assert starts[1] - starts[0] >= 0.7 + interval - 1e-9


def test_chain_pacing_is_per_underlying_and_expiry(monkeypatch, tmp_path, clock):
    monkeypatch.setenv("DHAN_SHARED_LOCK_DIR", str(tmp_path))
    session = Mock()
    session.request.return_value = response()
    monkeypatch.setattr(limiter.requests, "Session", Mock(return_value=session))
    paced = limiter.PacedSession()
    url = "https://api.dhan.co/v2/optionchain"
    first = {"UnderlyingScrip": 51, "UnderlyingSeg": "IDX_I", "Expiry": "2026-12-03"}
    other_expiry = {**first, "Expiry": "2026-12-10"}

    paced.post(url, data=json.dumps(first))
    paced.post(url, data=json.dumps(other_expiry))
    assert not clock.sleeps
    paced.post(url, data=json.dumps(first))

    assert clock.sleeps == [limiter.INTERVALS["chain"]]
    state = json.loads((tmp_path / "dhan_rate_state.json").read_text())
    assert set(state) == {
        "chain:IDX_I:51:2026-12-03", "chain:IDX_I:51:2026-12-10",
    }


def test_pacing_wait_releases_shared_locks(clock):
    limiter.paced_call("/optionchain", lambda: None)
    original_sleep = limiter.time.sleep
    other_endpoint_calls = []

    def checked_sleep(delay):
        if delay >= limiter.INTERVALS["chain"]:
            assert not limiter._THREAD_LOCK.locked()
            limiter.paced_call(
                "/charts/intraday", lambda: other_endpoint_calls.append(clock.now)
            )
        original_sleep(delay)

    limiter.time.sleep = checked_sleep
    try:
        limiter.paced_call("/optionchain", lambda: None)
    finally:
        limiter.time.sleep = original_sleep

    assert len(other_endpoint_calls) == 1


def response(status=200):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(
        {} if status == 200 else {"errorCode": "DH-906", "errorMessage": "Invalid Token"}
    ).encode()
    return result


@pytest.mark.parametrize("error", [
    ConnectionResetError(10054, "simulated reset"),
    requests.ConnectionError("simulated reset"), ProtocolError("simulated reset"),
    requests.exceptions.ChunkedEncodingError("simulated partial response"),
    IncompleteRead(b"partial"),
])
def test_reset_replaces_sessions_and_recovers_with_two_retries(monkeypatch, clock, error):
    import auth

    first, second = Mock(), Mock()
    first.request.side_effect = second.request.side_effect = error
    healthy = Mock()
    healthy.request.return_value = response()
    factory = Mock(side_effect=[first, second, healthy])
    monkeypatch.setattr(limiter.requests, "Session", factory)
    login = Mock(side_effect=AssertionError("Network recovery must not log in"))
    monkeypatch.setattr(auth, "generate_fresh_token", login)
    session = limiter.PacedSession()
    assert session.post("https://api.dhan.co/v2/marketfeed/quote").status_code == 200
    assert factory.call_count == 3
    first.close.assert_called_once()
    second.close.assert_called_once()
    healthy.close.assert_not_called()
    assert 0.5 in clock.sleeps and 1.5 in clock.sleeps
    login.assert_not_called()


def test_transport_backoff_does_not_hold_shared_lock(monkeypatch, clock):
    first, healthy = Mock(), Mock()
    first.request.side_effect = requests.ConnectionError("reset")
    healthy.request.return_value = response()
    monkeypatch.setattr(limiter.requests, "Session", Mock(side_effect=[first, healthy]))
    original_sleep = limiter.time.sleep

    def checked_sleep(delay):
        if delay == 0.5:
            assert not limiter._THREAD_LOCK.locked()
            limiter.paced_call("/charts/intraday", lambda: None)
        original_sleep(delay)

    monkeypatch.setattr(limiter.time, "sleep", checked_sleep)
    assert limiter.PacedSession().post("https://api.dhan.co/v2/marketfeed/quote").status_code == 200


@pytest.mark.parametrize(("method", "path", "attempts"), [
    ("POST", "/marketfeed/quote", 3), ("POST", "/orders", 1),
    ("PUT", "/orders/123", 1), ("DELETE", "/orders/123", 1),
    ("GET", "/RenewToken", 1),
])
def test_retry_limit_and_no_ambiguous_order_or_login_replay(monkeypatch, clock, method, path, attempts):
    sessions = []

    def factory():
        session = Mock()
        session.request.side_effect = ConnectionResetError(10054, "simulated reset")
        sessions.append(session)
        return session

    monkeypatch.setattr(limiter.requests, "Session", factory)
    with pytest.raises(requests.ConnectionError, match="Dhan transport unavailable"):
        limiter.PacedSession().request(method, "https://api.dhan.co/v2" + path)
    assert sum(session.request.call_count for session in sessions) == attempts


def test_http_400_is_not_a_transport_retry_or_login(monkeypatch, clock):
    import auth
    import paper_live

    transport = paper_live.PaperMarketDataHTTP("test-client", "test-token")
    send = Mock(return_value=response(400))
    reset = Mock(side_effect=AssertionError("HTTP 400 must not reset the session"))
    login = Mock(side_effect=AssertionError("Transport must not log in"))
    monkeypatch.setattr(transport.session.session, "request", send)
    monkeypatch.setattr(transport.session, "_new_session", reset)
    monkeypatch.setattr(auth, "generate_fresh_token", login)
    with pytest.raises(paper_live.DhanDataAuthError):
        paper_live.response_data(transport.post("/marketfeed/quote", {"NSE_FNO": [123]}))
    send.assert_called_once()
    reset.assert_not_called()
    login.assert_not_called()


def test_corrupt_state_blocks_requests_and_releases_lock(monkeypatch, tmp_path, clock):
    monkeypatch.setenv("DHAN_SHARED_LOCK_DIR", str(tmp_path))
    state = tmp_path / "dhan_rate_state.json"
    state.write_text('{"quote": {"monotonic": true, "epoch": 1}}')
    send = Mock()
    with pytest.raises(RuntimeError, match="requests blocked"):
        limiter.paced_call("/marketfeed/quote", send)
    send.assert_not_called()
    state.unlink()
    limiter.paced_call("/marketfeed/quote", send)
    send.assert_called_once()


def test_blank_directory_uses_shared_user_default(monkeypatch, tmp_path, clock):
    monkeypatch.setenv("DHAN_SHARED_LOCK_DIR", "")
    monkeypatch.setattr(limiter.Path, "home", lambda: tmp_path)
    limiter.paced_call("/orders", lambda: None)
    assert (tmp_path / ".dhan_trader_bot" / "dhan_api.lock").is_file()
    monkeypatch.setenv("DHAN_SHARED_LOCK_DIR", "relative-directory")
    with pytest.raises(ValueError, match="absolute"):
        limiter.paced_call("/orders", lambda: None)


def test_context_factory_routes_paper_data_without_enabling_orders(monkeypatch, tmp_path, clock):
    import auth
    import config
    import pandas as pd
    import paper_live
    from dhanhq import dhanhq

    auth.save_credentials(auth.DhanCredentials("test-client", "test-token", expiry="2999-01-01"))
    client = dhanhq(config.get_dhan_context())
    assert isinstance(client.dhan_http, limiter.PacedDhanHTTP)
    send = Mock(return_value=response())
    monkeypatch.setattr(client.dhan_http.session.session, "request", send)
    client.place_order = Mock(side_effect=AssertionError("Paper must not place orders"))
    bot = paper_live.PaperLive(client, pd.DataFrame(), "2", tmp_path / "report.json")
    assert bot.request_data("quote", client.quote_data, {"NSE_FNO": [123]}) == {}
    assert bot.report["live_orders_enabled"] is False
    assert config.TRADING_MODE == "PAPER" and config.PAPER_TRADING is True
    client.place_order.assert_not_called()


def test_queued_login_keeps_65_seconds_from_actual_http_attempt(monkeypatch, clock):
    import auth

    monkeypatch.setattr(auth, "time", limiter.time)
    monkeypatch.setenv("DHAN_CLIENT_ID", "test-client")
    monkeypatch.setenv("DHAN_PIN", "123456")
    monkeypatch.setenv("DHAN_TOTP_CODE", "123456")
    monkeypatch.setattr(auth, "verify_profile", Mock(return_value={}))
    raw = Mock(status=200)
    raw.read.return_value = b'{"accessToken":"test-token"}'
    opened = MagicMock()
    opened.__enter__.return_value = raw
    opener = Mock(return_value=opened)
    monkeypatch.setattr(auth, "urlopen", opener)
    limiter.paced_call("/profile", lambda: None)
    auth.generate_fresh_token()
    assert clock.now == pytest.approx(100.15)
    clock.now = 165.0
    with pytest.raises(auth.AutoLoginCooldownError):
        auth.generate_fresh_token()
    opener.assert_called_once()
