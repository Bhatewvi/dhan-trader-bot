from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pandas as pd
import pytest
import requests

import paper_live
import transport_breaker
import dhan_rate_limiter


def test_transport_breaker_backoff_and_single_half_open_probe(monkeypatch, caplog):
    caplog.set_level("INFO", logger="scalping_bot")
    clock = [100.0]
    monkeypatch.setattr(transport_breaker.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(transport_breaker.random, "uniform", lambda *_: 0.0)
    breaker = transport_breaker.TransportBreaker()
    for _ in range(3):
        assert breaker.allow_request()
        breaker.record_failure()
    assert breaker.state == "OPEN"
    assert breaker.retry_at == 115.0
    assert not breaker.allow_request()
    clock[0] = 115.0
    with ThreadPoolExecutor(max_workers=8) as executor:
        assert sum(executor.map(lambda _: breaker.allow_request(), range(8))) == 1
    breaker.record_failure()
    assert breaker.retry_at == 145.0
    clock[0] = 145.0
    assert breaker.allow_request()
    breaker.record_failure()
    assert breaker.retry_at == 205.0
    clock[0] = 205.0
    assert breaker.allow_request()
    breaker.record_success()
    assert breaker.state == "CLOSED"
    assert breaker.failures == 0
    assert "status=DEGRADED state=OPEN" in caplog.text
    assert "status=RECOVERED state=CLOSED" in caplog.text


def test_transport_cycle_opens_circuit_without_request_level_retry(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(transport_breaker.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(transport_breaker.random, "uniform", lambda *_: 0.0)
    monkeypatch.setattr(paper_live.time, "sleep", Mock())
    bot = paper_live.PaperLive(Mock(), pd.DataFrame(), "2", tmp_path / "report.json")
    failed = Mock(return_value={
        "status": "failure", "remarks": "Dhan transport unavailable after 3 attempts",
    })
    for _ in range(3):
        with pytest.raises(paper_live.DhanTransientDataError):
            bot.request_data("data", failed)
    assert failed.call_count == 3
    with pytest.raises(paper_live.CircuitOpenError):
        bot.request_data("data", failed)
    quote = Mock(return_value={"status": "success", "data": {}})
    bot.request_data("quote", quote)
    assert bot._api_circuit_breaker.state == "OPEN"
    clock[0] = 115.0
    bot.request_data("data", quote)
    bot.client.dhan_http.session.reset.assert_called_once()
    assert bot._api_circuit_breaker.state == "CLOSED"


def test_session_reset_replaces_and_closes_http_session(monkeypatch):
    first, second = Mock(), Mock()
    monkeypatch.setattr(dhan_rate_limiter.requests, "Session", Mock(side_effect=[first, second]))
    session = dhan_rate_limiter.PacedSession()
    session.reset()
    first.close.assert_called_once()
    assert session.session is second


def test_failed_session_reset_reopens_circuit(tmp_path, monkeypatch):
    monkeypatch.setattr(transport_breaker.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(transport_breaker.random, "uniform", lambda *_: 0.0)
    bot = paper_live.PaperLive(Mock(), pd.DataFrame(), "2", tmp_path / "report.json")
    bot._api_circuit_breaker.state = "OPEN"
    bot._api_circuit_breaker.failures = 3
    bot._api_circuit_breaker.retry_at = 100.0
    bot.client.dhan_http.session.reset.side_effect = ValueError("reset failed")
    with pytest.raises(ValueError, match="reset failed"):
        bot.request_data("data", Mock())
    assert bot._api_circuit_breaker.state == "OPEN"
    assert bot._api_circuit_breaker.retry_at == 130.0


@pytest.mark.parametrize("error", [requests.ConnectionError("reset"), ValueError("invalid")])
def test_failed_half_open_probe_reopens_circuit(tmp_path, monkeypatch, error):
    monkeypatch.setattr(transport_breaker.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(transport_breaker.random, "uniform", lambda *_: 0.0)
    bot = paper_live.PaperLive(Mock(), pd.DataFrame(), "2", tmp_path / "report.json")
    bot._api_circuit_breaker.state = "OPEN"
    bot._api_circuit_breaker.failures = 3
    bot._api_circuit_breaker.retry_at = 100.0
    with pytest.raises(type(error)):
        bot.request_data("data", Mock(side_effect=error))
    assert bot._api_circuit_breaker.state == "OPEN"
    assert bot._api_circuit_breaker.retry_at == 130.0
