import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, time as clock_time, timedelta
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pytest
import requests

from paper_live import (
    IST, PaperLive, completed_candles, executable_quote, existing_session,
    option_lot_size, select_future, session_lock, session_window,
    blended_tranche_average, pyramid_profit_eligible,
    evaluate_spread_depth,
)
import paper_live
import config
from models import OptionType
from order_manager import OrderManager
from utils import CircuitBreaker, Throttle, calculate_atm_strike, get_strike_range
from utils import option_expiry_context


NOW = datetime(2026, 11, 30, 9, 32, tzinfo=IST)


@pytest.mark.parametrize(
    ("side", "quote", "expected"),
    [
        (None, {}, "NO_SIGNAL"),
        ("CE", {"ask": 100.0}, "REJECT_INVALID_BOOK"),
        ("PE", {"bid": 0.0, "ask": 1.0}, "REJECT_INVALID_BOOK"),
        ("CE", {"bid": 100.0, "ask": 99.0}, "REJECT_INVALID_BOOK"),
        (
            "CE",
            {"bid": 100.0, "ask": 100.1, "quote_age_s": 31.0},
            "REJECT_STALE_QUOTE",
        ),
        (
            "CE",
            {
                "bid": 100.0, "ask": 101.0, "spread_points": 1.0,
                "spread_bps": 99.5, "max_spread_bps": 25.0,
                "quote_age_s": 0.0,
            },
            "REJECT_SPREAD",
        ),
        (
            "CE",
            {
                "bid": 100.0, "ask": 100.1, "quote_age_s": 0.0,
                "depth_qty": 9, "min_depth_qty": 10,
                "depth_gating_active": True,
            },
            "REJECT_DEPTH",
        ),
        (
            "PE",
            {
                "bid": 100.0, "ask": 100.1, "quote_age_s": 30.0,
                "max_quote_age_s": 30.0, "depth_qty": 10,
                "min_depth_qty": 10, "depth_gating_active": True,
            },
            "ALLOW",
        ),
    ],
)
def test_spread_depth_state_machine(side, quote, expected):
    assert evaluate_spread_depth(side, **quote) == expected


@pytest.mark.parametrize(
    ("expiry", "reference_date", "expected"),
    [
        ("2026-11-30", NOW.date(), {
            "dte": 0, "is_expiry_day": True, "expiry_weekday": "Monday",
        }),
        ("2026-12-01", NOW.date(), {
            "dte": 1, "is_expiry_day": False, "expiry_weekday": "Tuesday",
        }),
        (None, NOW.date(), {
            "dte": "NOT_OBSERVED", "is_expiry_day": "NOT_OBSERVED",
            "expiry_weekday": "NOT_OBSERVED",
        }),
    ],
)
def test_option_expiry_context(expiry, reference_date, expected):
    assert option_expiry_context(expiry, reference_date) == expected


@pytest.mark.parametrize(("index_symbol", "hour", "minute", "expected"), [
    ("NIFTY", 11, 0, False),
    ("NIFTY", 11, 1, True),
    ("SENSEX", 11, 23, True),
    ("NIFTY", 11, 30, True),
    ("NIFTY", 13, 30, False),
    ("BANKNIFTY", 11, 23, False),
    ("FINNIFTY", 11, 23, False),
])
def test_weekly_entry_cutoff_scope_and_boundaries(
    index_symbol, hour, minute, expected
):
    now = NOW.replace(hour=hour, minute=minute)
    assert paper_live.weekly_option_entry_cutoff_active(index_symbol, now) is expected


def test_transient_circuit_breaker_opens_half_opens_and_recovers(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(paper_live.time, "monotonic", lambda: clock[0])
    breaker = CircuitBreaker(failure_threshold=1, base_delay=2, max_delay=3, jitter=1)

    assert breaker.state == "CLOSED"
    assert breaker.allow_request()
    breaker.record_failure()
    assert breaker.state == "OPEN"
    assert 2 <= breaker.retry_at <= 3
    assert not breaker.allow_request()

    clock[0] = breaker.retry_at
    assert breaker.allow_request()
    assert breaker.state == "HALF_OPEN"
    breaker.record_success()
    assert breaker.state == "CLOSED"


@pytest.fixture(autouse=True)
def paper_clock(monkeypatch):
    class SessionDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz is not None else NOW.replace(tzinfo=None)

    monkeypatch.setattr(paper_live, "datetime", SessionDatetime)
    monkeypatch.setattr(sys.modules[__name__], "datetime", SessionDatetime)


@pytest.mark.parametrize(("status", "body", "error_type", "detail"), [
    (502, b"<html>private upstream response</html>",
     paper_live.DhanTransientDataError, "HTTP 502"),
    (429, b"", paper_live.DhanRateLimitError, "HTTP 429"),
    (200, b"", paper_live.DhanTransientDataError, "NON_JSON_RESPONSE"),
    (200, b"[]", paper_live.DhanTransientDataError, "INVALID_RESPONSE"),
    (401, b'{"errorCode":"DH-901","errorMessage":"private token"}',
     paper_live.DhanDataAuthError, "rejected the market-data token"),
    (403, b"<html>private response</html>", RuntimeError, "access permissions"),
])
def test_http_failures_preserve_safe_diagnostics(status, body, error_type, detail, caplog):
    transport = paper_live.PaperMarketDataHTTP("test-client", "test-token")
    response = requests.Response()
    response.status_code = status
    response._content = body
    result = transport._parse_response(response)
    with pytest.raises(error_type, match=detail) as caught:
        paper_live.response_data(result)
    assert "private" not in str(caught.value)
    assert "Expecting value" not in caplog.text


def test_http_success_preserves_sdk_payload_shape():
    transport = paper_live.PaperMarketDataHTTP("test-client", "test-token")
    response = requests.Response()
    response.status_code = 200
    response._content = b'{"data":{"NSE_FNO":{"123":{"last_price":100}}}}'
    assert paper_live.response_data(transport._parse_response(response)) == {
        "data": {"NSE_FNO": {"123": {"last_price": 100}}}
    }


@pytest.mark.parametrize(("status", "code", "message", "token_error"), [
    (400, "DH-906", "Invalid Token", True),
    (400, "DH-906", "Invalid access token.", True),
    (400, "DH-906", "Incorrect order request", False),
    (400, "DH-905", "Invalid instrument", False),
    (401, "DH-901", "Authentication failed", True),
    (403, "DH-902", "Data subscription required", False),
])
def test_token_rejections_are_distinct_from_parameter_and_permission_errors(
    status, code, message, token_error
):
    transport = paper_live.PaperMarketDataHTTP("client", "token")
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps({
        "errorCode": code, "errorMessage": message,
    }).encode()
    with pytest.raises(RuntimeError) as caught:
        paper_live.response_data(transport._parse_response(response))
    assert isinstance(caught.value, paper_live.DhanDataAuthError) == token_error
    assert message not in str(caught.value)


@pytest.mark.parametrize("use_saved_token", [False, True])
def test_data_token_recovery_retries_bound_method_with_new_transport(
    tmp_path, monkeypatch, use_saved_token
):
    from auth import DhanCredentials
    import auth
    from dhanhq import DhanContext, dhanhq

    client = dhanhq(DhanContext("client", "old-token"))
    old_transport = Mock(client_id="client", access_token="old-token")
    old_transport.post.return_value = {
        "status": "failure", "http_status": 400,
        "remarks": {"error_code": "DH-906", "error_message": "Invalid Token"},
    }
    client.dhan_http = old_transport
    client.place_order = Mock()
    fresh = DhanCredentials("client", "new-token")
    new_transport = Mock(client_id="client", access_token="new-token")
    new_transport.post.return_value = {"status": "success", "data": historical()}
    factory = Mock(return_value=new_transport)
    recover = Mock(return_value=fresh)
    monkeypatch.setattr(auth, "load_credentials", lambda: fresh if use_saved_token else None)
    monkeypatch.setattr(auth, "generate_fresh_token", recover)
    monkeypatch.setenv("DHAN_PIN", "123456")
    monkeypatch.setenv("DHAN_TOTP_CODE", "123456")
    monkeypatch.setattr(paper_live, "PaperMarketDataHTTP", factory)
    monkeypatch.setattr(paper_live.time, "sleep", Mock())
    bot = PaperLive(client, pd.DataFrame(), "2", tmp_path / "report.json")
    result = bot.request_data(
        "data", client.intraday_minute_data, "2", "NSE_FNO", "FUTIDX",
        "2026-11-30", "2026-12-01",
    )
    assert result == historical()
    factory.assert_called_once_with("client", "new-token")
    assert recover.call_count == (0 if use_saved_token else 1)
    assert old_transport.post.call_args == new_transport.post.call_args
    old_transport.session.close.assert_called_once()
    client.place_order.assert_not_called()


@pytest.mark.parametrize("recovery_fails", [False, True])
def test_repeated_token_rejections_do_not_loop_or_hammer_login(
    tmp_path, monkeypatch, recovery_fails
):
    from auth import DhanCredentials, NonRetryableAuthError
    import auth

    client = Mock()
    client.dhan_http.client_id = "client"
    client.dhan_http.access_token = "old-token"
    rejected = {
        "status": "failure", "http_status": 400,
        "remarks": {"error_code": "DH-906", "error_message": "Invalid Token"},
    }
    method = Mock(return_value=rejected)
    recover = Mock(return_value=DhanCredentials("client", "new-token"))
    if recovery_fails:
        recover.side_effect = NonRetryableAuthError("PIN/TOTP rejected")
    monkeypatch.setattr(auth, "load_credentials", lambda: None)
    monkeypatch.setattr(auth, "_generate_fresh_token", recover)
    monkeypatch.setenv("DHAN_PIN", "123456")
    monkeypatch.setenv("DHAN_TOTP_CODE", "123456")
    monkeypatch.setattr(paper_live, "PaperMarketDataHTTP", Mock(return_value=Mock(
        client_id="client", access_token="new-token",
    )))
    monkeypatch.setattr(paper_live.time, "monotonic", lambda: 10.0)
    monkeypatch.setattr(paper_live.time, "sleep", Mock())
    bot = PaperLive(client, pd.DataFrame(), "2", tmp_path / "report.json")
    for _ in range(2):
        with pytest.raises(paper_live.DhanDataAuthError):
            bot.request_data("data", method)
    assert recover.call_count == 1
    assert method.call_count == (1 if recovery_fails else 2)
    client.place_order.assert_not_called()


def test_temporary_market_data_failure_retries_but_access_failure_does_not(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(paper_live.time, "sleep", Mock())
    bot = PaperLive(Mock(), pd.DataFrame(), "2", tmp_path / "report.json")
    unavailable = {"status": "failure", "http_status": 503}
    method = Mock(side_effect=[unavailable, {"status": "success", "data": {}}])
    assert bot.request_data("data", method) == {}
    assert method.call_count == 2
    method = Mock(return_value=unavailable)
    with pytest.raises(paper_live.DhanTransientDataError, match="data request:.*HTTP 503"):
        bot.request_data("data", method)
    assert method.call_count == 3
    method = Mock(return_value={"status": "failure", "http_status": 403})
    with pytest.raises(RuntimeError, match="quote request:.*HTTP 403"):
        bot.request_data("quote", method)
    assert method.call_count == 1
    assert bot.position is None
    bot.client.place_order.assert_not_called()


@pytest.fixture(autouse=True)
def default_paper_controls(monkeypatch):
    """Pin opt-in controls to their defaults so a local .env cannot leak into tests."""
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz is not None else NOW.replace(tzinfo=None)

    monkeypatch.setattr(paper_live, "datetime", FrozenDatetime)
    monkeypatch.setattr(sys.modules[__name__], "datetime", FrozenDatetime)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_STOP_COOLDOWN_SECONDS", 0)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_MAX_CONSECUTIVE_LOSSES", 0)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_MAX_SPREAD_BPS", 0)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_MAX_SPREAD_POINTS", 0)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_LOSS_COOLDOWN_SECONDS", 0)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_EXIT_PRIORITY", False)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_WEEKLY_ENTRY_CUTOFF_IST", clock_time(11, 0))
    monkeypatch.setattr(paper_live, "PAPER_LIVE_ITM_STEPS", 0)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_ENTRY_START_TIME", None)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_ENTRY_END_TIME", None)
    monkeypatch.setattr(
        paper_live, "PAPER_LIVE_TRADING_WINDOWS", ((clock_time(0, 0), clock_time(23, 59)),)
    )
    monkeypatch.setattr(paper_live, "PAPER_LIVE_REQUIRE_SIGNAL_TRANSITION", False)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_ATR_STOP_MULTIPLIER", 0)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_ATR_TARGET_MULTIPLIER", 0)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_STEP_TRAIL_ENABLED", True)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_TRAILING_ACTIVATION_POINTS", 25.0)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_TRAILING_STEP_POINTS", 5.0)
    monkeypatch.setattr(paper_live, "NUM_LOTS", 2)
    monkeypatch.setattr(paper_live, "INDEX_SYMBOL", "BANKNIFTY")


def set_paper_time(monkeypatch, instant):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    monkeypatch.setattr(paper_live, "datetime", FixedDatetime)
    monkeypatch.setattr(sys.modules[__name__], "datetime", FixedDatetime)


def historical(count=18):
    start = NOW.replace(hour=9, minute=15)
    return {
        "timestamp": [int((start + timedelta(minutes=i)).timestamp()) for i in range(count)],
        "open": [100.0] * count,
        "high": [102.0] * count,
        "low": [99.0] * count,
        "close": [101.0] * count,
        "volume": [20.0] * count,
    }


def quote(now, bid=100, ask=101, quantity=60):
    return {"data": {"NSE_FNO": {"123": {
        "last_trade_time": now.strftime("%d/%m/%Y %H:%M:%S"),
        "depth": {
            "buy": [{"price": bid, "quantity": quantity}],
            "sell": [{"price": ask, "quantity": quantity}],
        },
    }}}}


def test_completed_candles_exclude_current_and_require_full_session():
    frame = completed_candles(historical(), NOW)
    assert len(frame) == 17
    assert frame.index[-1] == NOW - timedelta(minutes=1)
    data = historical()
    for values in data.values():
        del values[3]
    with pytest.raises(ValueError, match="gaps"):
        completed_candles(data, NOW)


def test_quote_requires_recent_trade_and_sufficient_displayed_liquidity():
    assert executable_quote(quote(NOW), "123", 60, NOW)[:2] == (100, 101)
    assert executable_quote(quote(NOW - timedelta(seconds=30)), "123", 60, NOW)[:2] == (100, 101)
    with pytest.raises(ValueError, match="stale"):
        executable_quote(quote(NOW - timedelta(seconds=31)), "123", 60, NOW)
    with pytest.raises(ValueError, match="liquidity"):
        executable_quote(quote(NOW, quantity=30), "123", 60, NOW)
    with pytest.raises(ValueError, match="crossed"):
        executable_quote(quote(NOW, bid=102, ask=101), "123", 60, NOW)


def test_quote_simulates_fills_across_multiple_depth_levels():
    payload = quote(NOW, bid=100, ask=101, quantity=30)
    depth = payload["data"]["NSE_FNO"]["123"]["depth"]
    depth["buy"].append({"price": 99, "quantity": 30})
    depth["sell"].append({"price": 102, "quantity": 30})
    bid, ask, _ = executable_quote(payload, "123", 60, NOW)
    assert bid == 99.5
    assert ask == 101.5


def test_exit_requires_only_sell_side_depth_for_full_quantity():
    payload = quote(NOW, quantity=60)
    payload["data"]["NSE_FNO"]["123"]["depth"]["sell"][0]["quantity"] = 1
    bid, _, _ = executable_quote(payload, "123", 60, NOW, "sell")
    assert bid == 100
    with pytest.raises(ValueError, match="liquidity"):
        executable_quote(payload, "123", 60, NOW, "buy")


def test_point_spread_cap_is_inclusive_and_never_blocks_exits(monkeypatch):
    payload = quote(NOW, bid=100, ask=101)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_MAX_SPREAD_POINTS", 1)
    executable_quote(payload, "123", 60, NOW, "buy")
    monkeypatch.setattr(paper_live, "PAPER_LIVE_MAX_SPREAD_POINTS", 0.99)
    with pytest.raises(paper_live.QuoteRejection, match="point limit") as error:
        executable_quote(payload, "123", 60, NOW, "buy")
    assert error.value.reason == "SPREAD_POINTS_LIMIT"
    executable_quote(payload, "123", 60, NOW, "sell")


def test_index_loss_cooldown_blocks_before_api_and_survives_resume(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(paper_live, "PAPER_LIVE_LOSS_COOLDOWN_SECONDS", 600)
    bot = PaperLive(Mock(), pd.DataFrame(), "2", tmp_path / "report.json")
    bot.report["closed_trades"] = [{
        "security_id": "other-strike", "gross_pnl": -5, "exit_reason": "MAX_HOLD",
        "exit_time": (NOW - timedelta(seconds=599)).isoformat(),
    }]
    bot.persist()
    resumed = PaperLive(bot.client, bot.master, "2", bot.report_path, json.loads(bot.report_path.read_text()))
    assert resumed.loss_cooling_down(NOW)
    with caplog.at_level("INFO", logger="scalping_bot"):
        resumed.maybe_enter(LONG_SIGNAL, NOW)
    assert "reason=LOSS_COOLDOWN_ACTIVE" in caplog.text
    assert "remaining_seconds=1" in caplog.text
    bot.client.expiry_list.assert_not_called()
    bot.client.option_chain.assert_not_called()
    assert not resumed.loss_cooling_down(NOW + timedelta(seconds=1))
    resumed.report["closed_trades"][0]["exit_time"] = (NOW + timedelta(seconds=1)).isoformat()
    with pytest.raises(ValueError, match="loss exit time"):
        resumed.loss_cooling_down(NOW)


def test_zero_loss_cooldown_preserves_entry_after_a_loss(tmp_path):
    bot = make_entry_bot(tmp_path)
    bot.report["closed_trades"] = [{
        "security_id": "other-strike", "gross_pnl": -5, "exit_reason": "MAX_HOLD",
        "exit_time": (NOW - timedelta(seconds=1)).isoformat(),
    }]
    bot.maybe_enter(LONG_SIGNAL, NOW)
    assert bot.position is not None
    assert bot.report["live_orders_enabled"] is False
    bot.client.place_order.assert_not_called()


def test_loss_cooldown_expiry_allows_entry_at_boundary(tmp_path, monkeypatch):
    monkeypatch.setattr(paper_live, "PAPER_LIVE_LOSS_COOLDOWN_SECONDS", 600)
    bot = make_entry_bot(tmp_path)
    bot.report["closed_trades"] = [{
        "security_id": "other-strike", "gross_pnl": -5, "exit_reason": "MAX_HOLD",
        "exit_time": (NOW - timedelta(seconds=599)).isoformat(),
    }]
    bot.maybe_enter(LONG_SIGNAL, NOW)
    assert bot.position is None
    bot.client.expiry_list.assert_not_called()

    target = NOW + timedelta(seconds=1)
    set_paper_time(monkeypatch, target)
    bot.maybe_enter(LONG_SIGNAL, target)
    assert bot.position is not None
    assert bot.report["live_orders_enabled"] is False
    bot.client.place_order.assert_not_called()


@pytest.mark.parametrize(("hour", "minute", "allowed"), [
    (9, 31, True),
    (11, 0, True),
    (11, 1, False),
    (11, 23, False),
    (11, 30, False),
])
def test_weekly_cutoff_blocks_new_positions_after_1100(
    tmp_path, monkeypatch, caplog, hour, minute, allowed
):
    target = NOW.replace(hour=hour, minute=minute, second=0, microsecond=0)
    set_paper_time(monkeypatch, target)
    monkeypatch.setattr(paper_live, "INDEX_SYMBOL", "NIFTY")
    bot = make_entry_bot(tmp_path)

    with caplog.at_level("INFO", logger="scalping_bot"):
        bot.maybe_enter(LONG_SIGNAL, target)

    if allowed:
        assert bot.position is not None
        assert bot.client.expiry_list.called
    else:
        assert bot.position is None
        assert "reason=WEEKLY_ENTRY_CUTOFF_1100_IST" in caplog.text
        bot.client.expiry_list.assert_not_called()
        bot.client.option_chain.assert_not_called()
        bot.client.quote_data.assert_not_called()
    assert bot.report["live_orders_enabled"] is False
    bot.client.place_order.assert_not_called()


def test_weekly_cutoff_rechecked_after_quote_before_open(tmp_path, monkeypatch, caplog):
    before = NOW.replace(hour=10, minute=59, second=59, microsecond=0)
    after = NOW.replace(hour=11, minute=0, second=1, microsecond=0)
    set_paper_time(monkeypatch, before)
    monkeypatch.setattr(paper_live, "INDEX_SYMBOL", "NIFTY")
    bot = make_entry_bot(tmp_path)
    original_quote = bot.quote

    def quote_then_advance(*args, **kwargs):
        result = original_quote(*args, **kwargs)
        set_paper_time(monkeypatch, after)
        return result

    bot.quote = quote_then_advance
    with caplog.at_level("INFO", logger="scalping_bot"):
        bot.maybe_enter(LONG_SIGNAL, before)

    assert bot.position is None
    assert "reason=WEEKLY_ENTRY_CUTOFF_1100_IST" in caplog.text
    assert bot.client.quote_data.call_count == 1
    assert bot.report["live_orders_enabled"] is False
    bot.client.place_order.assert_not_called()


def test_weekly_cutoff_blocks_scale_ins_but_keeps_protective_exits(
    step_trail_bot, monkeypatch, caplog
):
    bot = step_trail_bot
    target = NOW.replace(hour=11, minute=23)
    set_paper_time(monkeypatch, target)
    monkeypatch.setattr(paper_live, "INDEX_SYMBOL", "NIFTY")
    monkeypatch.setattr(paper_live, "PAPER_LIVE_PYRAMID_ENABLED", True)
    bot.client.quote_data.reset_mock()
    with caplog.at_level("INFO", logger="scalping_bot"):
        bot.maybe_pyramid()
    bot.client.quote_data.assert_not_called()
    assert "reason=WEEKLY_ENTRY_CUTOFF_1100_IST" in caplog.text

    set_exit_bid(bot, -paper_live.STOP_LOSS_POINTS - 1, target)
    bot.maybe_exit()
    assert bot.position is None
    assert bot.report["closed_trades"][-1]["exit_reason"] == "STOP_LOSS"
    assert bot.report["live_orders_enabled"] is False


def test_exit_priority_avoids_chart_calls_but_preserves_stops(step_trail_bot, monkeypatch):
    bot = step_trail_bot
    monkeypatch.setattr(paper_live, "PAPER_LIVE_EXIT_PRIORITY", True)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_PYRAMID_ENABLED", True)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_MAX_SPREAD_POINTS", 0.01)
    bot.client.intraday_minute_data.reset_mock()
    bot.client.quote_data.reset_mock()
    bot.maybe_pyramid()
    bot.client.quote_data.assert_not_called()
    bot.candles(NOW)
    bot.client.intraday_minute_data.assert_not_called()
    bot.position["state"] = "EXIT_PENDING"
    bot.client.expiry_list.reset_mock()
    bot.client.option_chain.reset_mock()
    bot.maybe_enter(LONG_SIGNAL, NOW)
    bot.maybe_pyramid()
    bot.client.expiry_list.assert_not_called()
    bot.client.option_chain.assert_not_called()
    bot.client.quote_data.assert_not_called()
    set_exit_bid(bot, -paper_live.STOP_LOSS_POINTS - 1)
    bot.maybe_exit()
    assert bot.position is None
    assert bot.report["closed_trades"][-1]["exit_reason"] == "STOP_LOSS"
    bot.client.quote_data.assert_called_once()


def test_loss_cooldown_does_not_block_protective_exit(step_trail_bot, monkeypatch):
    bot = step_trail_bot
    monkeypatch.setattr(paper_live, "PAPER_LIVE_LOSS_COOLDOWN_SECONDS", 600)
    bot.report["closed_trades"] = [{
        "security_id": "other-strike", "gross_pnl": -5, "exit_reason": "MAX_HOLD",
        "exit_time": (NOW - timedelta(seconds=1)).isoformat(),
    }]
    set_exit_bid(bot, -paper_live.STOP_LOSS_POINTS - 1)
    bot.maybe_exit()
    assert bot.position is None
    assert bot.report["closed_trades"][-1]["exit_reason"] == "STOP_LOSS"


@pytest.mark.parametrize("available", [True, False])
def test_optin_itm_entry_uses_chain_and_records_indicators(tmp_path, monkeypatch, available):
    monkeypatch.setattr(paper_live, "PAPER_LIVE_ITM_STEPS", 1)
    bot = make_entry_bot(tmp_path)
    if available:
        bot.master.loc[0, "SEM_STRIKE_PRICE"] = "63900"
        bot.client.option_chain.return_value["data"]["data"]["oc"] = {
            "63900": {"ce": {"security_id": 123}},
            "64000": {"ce": {"security_id": 456}},
        }
    bot.maybe_enter(LONG_SIGNAL, NOW)
    if available:
        assert bot.position["strike"] == 63900
        assert bot.position["security_id"] == "123"
        assert bot.position["strike_selection"]["itm_steps"] == 1
        assert bot.position["entry_indicators"] == LONG_SIGNAL
    else:
        assert bot.position is None
        bot.client.quote_data.assert_not_called()
    bot.client.place_order.assert_not_called()


@pytest.mark.parametrize(("side", "expected"), [("ce", "90"), ("pe", "110")])
def test_itm_selector_moves_in_correct_direction(side, expected):
    chain = {str(strike): {"ce": {"security_id": strike}, "pe": {"security_id": strike}}
             for strike in (90, 100, 110)}
    assert paper_live.select_option_strike(chain, 100, side, 0) == "100"
    assert paper_live.select_option_strike(chain, 100, side, 1) == expected


def test_spread_filter_applies_to_entries_not_protective_exits(monkeypatch):
    payload = quote(NOW, bid=100, ask=101)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_MAX_SPREAD_BPS", 99)
    with pytest.raises(ValueError, match="spread"):
        executable_quote(payload, "123", 60, NOW, "buy")
    assert executable_quote(payload, "123", 60, NOW, "sell")[0] == 100
    monkeypatch.setattr(paper_live, "PAPER_LIVE_MAX_SPREAD_BPS", 100)
    assert executable_quote(payload, "123", 60, NOW, "buy")[1] == 101
    monkeypatch.setattr(paper_live, "PAPER_LIVE_MAX_SPREAD_BPS", 0)
    assert executable_quote(payload, "123", 60, NOW, "buy")[1] == 101


@pytest.mark.parametrize(("kind", "reason", "age"), [
    ("stale", "LTT_STALE", 31),
    ("future", "LTT_FUTURE", -1),
    ("missing", "LTT_MISSING", "UNVERIFIED"),
    ("invalid", "LTT_INVALID", "UNVERIFIED"),
])
def test_ltt_rejections_include_observed_quote_context(kind, reason, age):
    observed = NOW + timedelta(seconds=1) if kind == "future" else NOW - timedelta(seconds=31)
    payload = quote(observed)
    item = payload["data"]["NSE_FNO"]["123"]
    if kind == "missing":
        del item["last_trade_time"]
    if kind == "invalid":
        item["last_trade_time"] = "untrusted-value-that-must-not-be-logged"
    with pytest.raises(paper_live.QuoteRejection) as caught:
        executable_quote(payload, "123", 60, NOW, "buy")
    error = caught.value
    assert error.reason == reason
    assert error.context["security_id"] == "123"
    assert error.context["order_side"] == "buy"
    assert error.context["local_time_ist"] == NOW.isoformat()
    assert error.context["ltt_age_seconds"] == age
    expected_future = 1 if kind == "future" else 0 if kind == "stale" else "UNVERIFIED"
    assert error.context["future_delta_seconds"] == expected_future
    expected_ltt = (
        "MISSING" if kind == "missing" else
        "UNVERIFIED" if kind == "invalid" else observed.isoformat()
    )
    assert error.context["observed_ltt"] == expected_ltt
    assert error.context["bid"] == 100
    assert error.context["ask"] == 101
    assert error.context["spread_points"] == 1
    assert error.context["spread_bps"] == pytest.approx(99.5025)
    assert error.context["max_spread_bps"] == 0
    assert error.context["max_ltt_age_seconds"] == 30
    assert "untrusted-value" not in json.dumps(error.context)
    assert "untrusted-value" not in json.dumps(error.context)


def test_protective_exit_tolerates_bounded_future_ltt_skew(monkeypatch):
    monkeypatch.setattr(paper_live, "PAPER_LIVE_EXIT_FUTURE_TOLERANCE_SECONDS", 2.0)
    skewed = quote(NOW + timedelta(seconds=1))
    assert executable_quote(skewed, "123", 60, NOW, "sell", protective_exit=True)[0] == 100
    with pytest.raises(paper_live.QuoteRejection) as caught:
        executable_quote(skewed, "123", 60, NOW, "sell")
    assert caught.value.reason == "LTT_FUTURE"
    with pytest.raises(paper_live.QuoteRejection) as caught:
        executable_quote(quote(NOW + timedelta(seconds=3)), "123", 60, NOW, "sell",
                         protective_exit=True)
    assert caught.value.context["min_ltt_age_seconds"] == -2.0


def test_spread_rejection_includes_ltt_age_and_spread_limit(monkeypatch):
    monkeypatch.setattr(paper_live, "PAPER_LIVE_MAX_SPREAD_BPS", 25)
    with pytest.raises(paper_live.QuoteRejection, match="spread") as caught:
        executable_quote(quote(NOW), "123", 60, NOW, "buy")
    error = caught.value
    assert error.reason == "SPREAD_LIMIT"
    assert error.context["security_id"] == "123"
    assert error.context["observed_ltt"] == NOW.isoformat()
    assert error.context["local_time_ist"] == NOW.isoformat()
    assert error.context["ltt_age_seconds"] == 0
    assert error.context["spread_points"] == 1
    assert error.context["spread_bps"] == pytest.approx(99.5025)
    assert error.context["max_spread_bps"] == 25


def test_stale_rejection_labels_missing_depth_without_fabricated_prices():
    payload = quote(NOW - timedelta(seconds=31))
    payload["data"]["NSE_FNO"]["123"]["depth"] = {}
    with pytest.raises(paper_live.QuoteRejection) as caught:
        executable_quote(payload, "123", 60, NOW, "buy")
    assert caught.value.context["bid"] == "NOT_OBSERVED"
    assert caught.value.context["ask"] == "NOT_OBSERVED"
    assert caught.value.context["spread_points"] == "UNVERIFIED"
    assert caught.value.context["spread_bps"] == "UNVERIFIED"


def test_entry_rejection_logs_structured_context_without_changing_guards(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(paper_live, "PAPER_LIVE_MAX_SPREAD_BPS", 25)
    bot = make_entry_bot(tmp_path)
    original_report = bot.report_path.read_bytes()
    guard_names = (
        "TRADING_MODE", "PAPER_TRADING", "LIVE_TRADING_MODE", "ALLOW_LIVE_ORDERS",
        "LIVE_FEED_VALIDATED", "LIVE_ORDER_GUARD_VALIDATED",
    )
    original_guards = {name: getattr(config, name) for name in guard_names}
    with pytest.raises(ValueError, match="spread"):
        bot.maybe_enter(LONG_SIGNAL, NOW)
    records = [record for record in caplog.records if "PAPER_QUOTE_REJECTED " in record.message]
    assert len(records) == 1
    context = json.loads(records[0].message.split("PAPER_QUOTE_REJECTED ", 1)[1])
    assert context["security_id"] == "123"
    assert context["option_side"] == "CE"
    assert context["strike"] == 64000
    assert context["reason"] == "SPREAD_LIMIT"
    assert context["ltt_age_seconds"] >= 0
    assert context["max_spread_bps"] == 25
    assert context["suppressed_repeats"] == 0
    assert {name: getattr(config, name) for name in guard_names} == original_guards
    assert bot.position is None
    assert bot.report["live_orders_enabled"] is False
    assert bot.report_path.read_bytes() != original_report
    assert bot.report["market_regime"]["spread_depth_decision"] == "REJECT_SPREAD"
    assert bot.report["market_regime"]["quote_rejection"]["spread_bps"] > 25
    bot.client.place_order.assert_not_called()


def test_quote_rejection_logs_are_throttled_but_each_quote_still_rejected(
    tmp_path, monkeypatch, caplog
):
    bot = PaperLive(Mock(), pd.DataFrame(), "2", tmp_path / "report.json")
    bot.request_data = Mock(return_value=quote(NOW - timedelta(seconds=31)))
    elapsed = [0]
    monkeypatch.setattr(paper_live.time, "monotonic", lambda: elapsed[0])

    def reject():
        with pytest.raises(paper_live.QuoteRejection):
            bot.quote("123", 60, "buy")

    reject()
    elapsed[0] = 15
    reject()
    elapsed[0] = 30
    reject()
    records = [record for record in caplog.records if "PAPER_QUOTE_REJECTED " in record.message]
    assert len(records) == 1
    elapsed[0] = 60
    reject()
    records = [record for record in caplog.records if "PAPER_QUOTE_REJECTED " in record.message]
    assert len(records) == 2
    context = json.loads(records[-1].message.split("PAPER_QUOTE_REJECTED ", 1)[1])
    assert context["suppressed_repeats"] == 2
    assert bot.request_data.call_count == 4
    assert context["option_side"] == "NOT_OBSERVED"
    assert context["strike"] == "NOT_OBSERVED"
    bot.request_data.return_value = quote(datetime.now(IST) + timedelta(seconds=5))
    reject()
    records = [record for record in caplog.records if "PAPER_QUOTE_REJECTED " in record.message]
    assert len(records) == 3
    assert json.loads(records[-1].message.split("PAPER_QUOTE_REJECTED ", 1)[1])["reason"] == "LTT_FUTURE"
    assert bot.position is None
    bot.client.place_order.assert_not_called()


@pytest.mark.parametrize(("name", "value", "integer"), [
    ("PAPER_LIVE_STOP_COOLDOWN_SECONDS", "-1", True),
    ("PAPER_LIVE_MAX_CONSECUTIVE_LOSSES", "1.5", True),
    ("PAPER_LIVE_MAX_SPREAD_BPS", "nan", False),
    ("PAPER_LIVE_MAX_SPREAD_POINTS", "-1", False),
    ("PAPER_LIVE_LOSS_COOLDOWN_SECONDS", "1.5", True),
])
def test_new_numeric_settings_reject_invalid_values(monkeypatch, name, value, integer):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name):
        config._paper_nonnegative(name, integer)


@pytest.mark.parametrize("value", ["9:30", "24:00", "09:30:01"])
def test_entry_time_setting_rejects_invalid_values(monkeypatch, value):
    monkeypatch.setenv("PAPER_LIVE_ENTRY_START_TIME", value)
    with pytest.raises(ValueError, match="PAPER_LIVE_ENTRY_START_TIME"):
        config._paper_entry_time("PAPER_LIVE_ENTRY_START_TIME")


def test_atr_multipliers_must_be_enabled_together(monkeypatch):
    monkeypatch.setenv("PAPER_LIVE_ATR_STOP_MULTIPLIER", "1.5")
    monkeypatch.setenv("PAPER_LIVE_ATR_TARGET_MULTIPLIER", "0")
    with pytest.raises(ValueError, match="enabled together"):
        config._paper_atr_multipliers()
    monkeypatch.setenv("PAPER_LIVE_ATR_TARGET_MULTIPLIER", "3")
    assert config._paper_atr_multipliers() == (1.5, 3.0)


def test_paper_live_trailing_settings_require_valid_positive_steps(monkeypatch):
    monkeypatch.setenv("PAPER_LIVE_TRAILING_ACTIVATION_POINTS", "25")
    monkeypatch.setenv("PAPER_LIVE_TRAILING_STEP_POINTS", "5")
    assert config._paper_live_trailing_settings() == (25.0, 5.0)

    monkeypatch.setenv("PAPER_LIVE_TRAILING_ACTIVATION_POINTS", "0")
    with pytest.raises(ValueError, match="activation and step"):
        config._paper_live_trailing_settings()

    monkeypatch.setenv("PAPER_LIVE_TRAILING_ACTIVATION_POINTS", "4")
    monkeypatch.setenv("PAPER_LIVE_TRAILING_STEP_POINTS", "5")
    with pytest.raises(ValueError, match="activation must be at least one step"):
        config._paper_live_trailing_settings()


def test_latest_atr_requires_warmup_and_averages_true_range():
    frame = completed_candles(historical(), NOW)
    assert paper_live.latest_atr(frame) == pytest.approx(3.0)
    assert paper_live.latest_atr(frame.iloc[:14]) is None


def make_entry_bot(tmp_path, atr=None):
    master = pd.DataFrame([{
        "SEM_EXM_EXCH_ID": "NSE", "SEM_SEGMENT": "D",
        "SEM_INSTRUMENT_NAME": "OPTIDX",
        "SEM_SMST_SECURITY_ID": "123",
        "SEM_TRADING_SYMBOL": f"{paper_live.INDEX_SYMBOL}-OPT",
        "SEM_LOT_UNITS": "30",
        "SEM_TICK_SIZE": "0.05",
        "SEM_EXPIRY_DATE": "2099-12-29",
        "SEM_STRIKE_PRICE": "64000",
        "SEM_OPTION_TYPE": "CE",
    }])
    client = Mock()
    client.expiry_list.return_value = {"status": "success", "data": {"data": ["2099-12-29"]}}
    client.option_chain.return_value = {"status": "success", "data": {"data": {
        "last_price": 64000, "oc": {"64000": {"ce": {"security_id": 123}}},
    }}}
    client.quote_data.return_value = {
        "status": "success",
        "data": quote(
            datetime.now(IST).replace(microsecond=0),
            bid=100,
            ask=101,
            quantity=130,
        ),
    }
    return PaperLive(
        client, master, "2", tmp_path / "report.json", index_security_id="25"
    )


def make_open_banknifty_position(tmp_path, monkeypatch):
    monkeypatch.setattr(paper_live, "INDEX_SYMBOL", "BANKNIFTY")
    monkeypatch.setattr(paper_live, "INDEX_SECURITY_ID", "25")
    monkeypatch.setattr(paper_live, "STOP_LOSS_POINTS", 20.0)
    monkeypatch.setattr(paper_live, "TARGET_POINTS", 40.0)
    monkeypatch.setattr(paper_live, "MAX_POSITION_HOLD_MINUTES", 30)
    bot = make_entry_bot(tmp_path)
    bot.maybe_enter(LONG_SIGNAL, NOW)
    assert bot.position is not None
    return bot


LONG_SIGNAL = {"close": 110, "ema_9": 100, "vwap": 105, "rsi": 70}
NO_SIGNAL = {"close": 100, "ema_9": 100, "vwap": 105, "rsi": 50}


def test_optional_trend_and_structure_gates(monkeypatch):
    opposing_trend = {"close": 110, "ema_9": 115, "vwap": 105, "rsi": 70}
    monkeypatch.setattr(paper_live, "PAPER_LIVE_REQUIRE_TREND_ALIGNMENT", True)
    assert paper_live.signal_side(opposing_trend) is None
    monkeypatch.setattr(paper_live, "PAPER_LIVE_REQUIRE_TREND_ALIGNMENT", False)
    assert paper_live.signal_side(opposing_trend) == "ce"

    assert paper_live.previous_bar_breakout_confirmed(
        "ce", LONG_SIGNAL, {"High": 109, "Low": 100}
    )
    assert not paper_live.previous_bar_breakout_confirmed(
        "ce", LONG_SIGNAL, {"High": 110, "Low": 100}
    )
    assert paper_live.previous_bar_breakout_confirmed(
        "pe", {"close": 89, "ema_9": 90, "vwap": 90, "rsi": 30},
        {"High": 100, "Low": 90},
    )

def test_skip_expiry_day_blocks_entries_before_chain(tmp_path, monkeypatch):
    target = NOW
    if paper_live._is_banknifty_symbol(paper_live.INDEX_SYMBOL):
        target = datetime(2026, 12, 29, 9, 32, tzinfo=IST)
        monkeypatch.setattr(sys.modules[__name__], "NOW", target)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_SKIP_EXPIRY_DAY", True)
    bot = make_entry_bot(tmp_path)
    bot.client.expiry_list.return_value = {
        "status": "success", "data": {"data": [target.date().isoformat()]},
    }

    bot.maybe_enter(LONG_SIGNAL, target)

    assert bot.position is None
    bot.client.option_chain.assert_not_called()
    bot.client.quote_data.assert_not_called()


def test_open_data_circuit_does_not_block_option_quote(tmp_path):
    bot = make_entry_bot(tmp_path)
    bot._api_circuit_breaker.state = "OPEN"
    bot._api_circuit_breaker.retry_at = paper_live.time.monotonic() + 30
    method = Mock(return_value={"status": "success", "data": {"data": {"ok": True}}})

    bot.request_data("quote", method)

    method.assert_called_once()
    assert bot._api_circuit_breaker.state == "OPEN"


@pytest.fixture
def step_trail_bot(tmp_path, monkeypatch):
    monkeypatch.setattr(paper_live.time, "sleep", Mock())
    monkeypatch.setattr(paper_live, "INDEX_SYMBOL", "BANKNIFTY")
    monkeypatch.setattr(paper_live, "INDEX_SECURITY_ID", "25")
    bot = make_entry_bot(tmp_path)
    bot.maybe_enter(LONG_SIGNAL, NOW)
    yield bot
    bot.client.place_order.assert_not_called()
    bot.client.modify_order.assert_not_called()
    bot.client.cancel_order.assert_not_called()


def set_exit_bid(bot, gain, now=NOW):
    bid = round(bot.position["entry_price"] + gain, 6)
    bot.client.quote_data.return_value = {
        "status": "success", "data": quote(now, bid=bid, ask=bid + 1, quantity=60),
    }


def test_step_trail_arms_at_25_and_tracks_five_points_below_high(step_trail_bot, caplog):
    bot = step_trail_bot
    caplog.set_level("INFO", logger="scalping_bot")
    entry, initial_stop = bot.position["entry_price"], bot.position["stop_loss"]
    for gain, floor in [
        (24.9, None), (25, 20), (29.9, 24.9), (30, 25),
        (34.9, 29.9), (35, 30), (34, 30), (31, 30),
    ]:
        set_exit_bid(bot, gain)
        bot.maybe_exit()
        assert bot.position is not None
        expected = None if floor is None else entry + floor
        assert bot.position["step_trail"]["stop_price"] == expected
        assert bot.position["stop_loss"] == (
            initial_stop if floor is None else expected
        )
    saved = json.loads(bot.report_path.read_text())["open_position"]["step_trail"]
    assert saved == {"peak_bid": entry + 35, "stop_price": entry + 30}
    bot.maybe_enter(LONG_SIGNAL, NOW)
    assert bot.position["quantity"] == 60
    assert bot.client.option_chain.call_count == 1
    events = [
        json.loads(record.message.split("PAPER_STEP_TRAIL ", 1)[1])
        for record in caplog.records if "PAPER_STEP_TRAIL " in record.message
    ]
    assert [event["reason"] for event in events] == [
        "TRAIL_ARMED", "TRAIL_STEPPED", "TRAIL_STEPPED",
        "TRAIL_STEPPED", "TRAIL_STEPPED",
    ]
    assert [event["trailed_stop_price"] for event in events] == [
        entry + 20, entry + 24.9, entry + 25, entry + 29.9, entry + 30,
    ]
    assert events[0]["entry_price"] == entry
    assert events[0]["peak_bid"] == events[0]["trigger_bid"] == entry + 25
    assert events[0]["points"] == 25
    assert events[0]["timestamp"] == NOW.isoformat()
    assert all(event["exit_price"] is None for event in events)


@pytest.mark.parametrize("gain", [20, 18])
def test_step_trail_exit_uses_actual_bid_not_floor(step_trail_bot, caplog, gain):
    bot = step_trail_bot
    caplog.set_level("INFO", logger="scalping_bot")
    entry = bot.position["entry_price"]
    set_exit_bid(bot, 25)
    bot.maybe_exit()
    set_exit_bid(bot, gain)
    bot.maybe_exit()
    assert bot.position is None
    trade = json.loads(bot.report_path.read_text())["closed_trades"][0]
    assert trade["exit_reason"] == "TRAILING_STOP"
    assert trade["exit_price"] == entry + gain
    assert trade["gross_pnl"] == gain * 60
    assert trade["net_pnl"] is None
    event = json.loads(next(
        record.message.split("PAPER_STEP_TRAIL ", 1)[1]
        for record in caplog.records
        if '"reason":"TRAILING_STOP"' in record.message
    ))
    assert event["exit_price"] == event["trigger_bid"] == entry + gain
    assert event["trailed_stop_price"] == entry + 20
    assert event["peak_bid"] == entry + 25
    assert event["points"] == gain
    assert event["timestamp"] == NOW.isoformat()
    exit_event = json.loads(next(
        record.message.split("PAPER_TRADE_EXIT ", 1)[1]
        for record in caplog.records
        if "PAPER_TRADE_EXIT " in record.message
    ))
    assert exit_event["dte"] == bot.report["closed_trades"][0]["dte"]
    assert exit_event["is_expiry_day"] is False


@pytest.mark.parametrize("gain", [40, 45])
def test_step_trail_does_not_replace_target(step_trail_bot, gain, caplog):
    bot = step_trail_bot
    set_exit_bid(bot, gain)
    bot.maybe_exit()
    assert bot.position is None
    assert bot.report["closed_trades"][0]["exit_reason"] == "TARGET"
    assert not any("PAPER_STEP_TRAIL " in record.message for record in caplog.records)


def test_step_trail_can_skip_steps_and_uses_decimal_gain_boundaries(step_trail_bot):
    bot = step_trail_bot
    bot.position.update(entry_price=100.1, stop_loss=80.1, target=140.1, side="PE")
    set_exit_bid(bot, 35)
    bot.maybe_exit()
    assert bot.position["step_trail"] == {"peak_bid": 135.1, "stop_price": 130.1}


def test_step_trail_uses_configured_activation_and_step(step_trail_bot, monkeypatch):
    bot = step_trail_bot
    monkeypatch.setattr(paper_live, "PAPER_LIVE_TRAILING_ACTIVATION_POINTS", 10.0)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_TRAILING_STEP_POINTS", 3.5)

    set_exit_bid(bot, 10)
    bot.maybe_exit()
    assert bot.position["step_trail"]["stop_price"] == pytest.approx(
        bot.position["entry_price"] + 6.5
    )

    set_exit_bid(bot, 13.5)
    bot.maybe_exit()
    assert bot.position["step_trail"]["stop_price"] == pytest.approx(
        bot.position["entry_price"] + 10
    )


def test_step_trail_disabled_preserves_original_exits(step_trail_bot, monkeypatch, caplog):
    bot = step_trail_bot
    monkeypatch.setattr(paper_live, "PAPER_LIVE_STEP_TRAIL_ENABLED", False)
    for gain in (25, 35, 19):
        set_exit_bid(bot, gain)
        bot.maybe_exit()
        assert bot.position is not None
        assert bot.position["step_trail"]["stop_price"] is None
    set_exit_bid(bot, -20)
    bot.maybe_exit()
    assert bot.report["closed_trades"][0]["exit_reason"] == "STOP_LOSS"
    assert not any("PAPER_STEP_TRAIL " in record.message for record in caplog.records)


def test_step_trail_never_arms_on_ask_instead_of_exit_bid(step_trail_bot):
    bot = step_trail_bot
    entry = bot.position["entry_price"]
    bot.client.quote_data.return_value = {
        "status": "success",
        "data": quote(NOW, bid=entry + 24, ask=entry + 50, quantity=130),
    }
    bot.maybe_exit()
    assert bot.position is not None
    assert bot.position["step_trail"]["stop_price"] is None


@pytest.mark.parametrize("invalid", ["stale", "liquidity"])
def test_invalid_quotes_cannot_arm_or_exit_a_step_trail(step_trail_bot, invalid):
    bot = step_trail_bot
    entry = bot.position["entry_price"]
    bot.client.quote_data.return_value = {
        "status": "success",
        "data": quote(
            NOW - timedelta(seconds=31) if invalid == "stale" else NOW,
            bid=entry + 35, ask=entry + 36,
            quantity=59 if invalid == "liquidity" else 60,
        ),
    }
    with pytest.raises(ValueError):
        bot.maybe_exit()
    assert bot.position["step_trail"] == {"peak_bid": None, "stop_price": None}
    set_exit_bid(bot, 35)
    bot.maybe_exit()
    saved = dict(bot.position["step_trail"])
    bot.client.quote_data.return_value = {
        "status": "success", "data": quote(
            NOW - timedelta(seconds=31), bid=entry + 20, ask=entry + 21, quantity=130,
        ),
    }
    with pytest.raises(paper_live.QuoteRejection):
        bot.maybe_exit()
    assert bot.position["step_trail"] == saved
    assert not bot.report["closed_trades"]


@pytest.mark.parametrize(("current", "force", "reason"), [
    (NOW + timedelta(minutes=40), None, "MAX_HOLD"),
    (NOW.replace(hour=15, minute=0), None, "DAILY_CUTOFF"),
    (NOW, "SESSION_END", "SESSION_END"),
])
def test_step_trail_preserves_time_and_forced_exit_priority(
    step_trail_bot, monkeypatch, current, force, reason
):
    bot = step_trail_bot
    set_exit_bid(bot, 35)
    bot.maybe_exit()

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return current

    monkeypatch.setattr(paper_live, "datetime", FakeDatetime)
    set_exit_bid(bot, 25, current)
    bot.maybe_exit(force)
    assert bot.position is None
    assert bot.report["closed_trades"][0]["exit_reason"] == reason


def test_step_trail_resume_keeps_floor_even_when_disabled(step_trail_bot, monkeypatch):
    bot = step_trail_bot
    set_exit_bid(bot, 35)
    bot.maybe_exit()
    monkeypatch.setattr(paper_live, "PAPER_LIVE_STEP_TRAIL_ENABLED", False)
    resumed = PaperLive(
        bot.client, bot.master, bot.future, bot.report_path,
        json.loads(bot.report_path.read_text()),
    )
    saved = dict(resumed.position["step_trail"])
    set_exit_bid(resumed, 38)
    resumed.maybe_exit()
    assert resumed.position["step_trail"] == saved
    set_exit_bid(resumed, 29)
    resumed.maybe_exit()
    assert resumed.position is None
    assert resumed.report["closed_trades"][0]["exit_reason"] == "TRAILING_STOP"


def test_legacy_open_position_starts_trail_from_next_verified_bid(step_trail_bot):
    bot = step_trail_bot
    del bot.position["step_trail"]
    bot.persist()
    resumed = PaperLive(
        bot.client, bot.master, bot.future, bot.report_path,
        json.loads(bot.report_path.read_text()),
    )
    set_exit_bid(resumed, 24)
    resumed.maybe_exit()
    assert resumed.position["step_trail"]["stop_price"] is None
    set_exit_bid(resumed, 25)
    resumed.maybe_exit()
    assert resumed.position["step_trail"]["stop_price"] == resumed.position["entry_price"] + 20


def test_legacy_trailing_stop_state_migrates_without_losing_floor(
    tmp_path, monkeypatch
):
    bot = make_open_banknifty_position(tmp_path, monkeypatch)
    bot.position.pop("step_trail")
    bot.position.update({
        "trailing_peak_price": 136,
        "trailing_stop_price": 131,
        "trailing_step_count": 2,
    })
    bot.persist()

    resumed = PaperLive(
        bot.client,
        bot.master,
        bot.future,
        bot.report_path,
        json.loads(bot.report_path.read_text()),
    )
    assert resumed.position["step_trail"] == {"peak_bid": 136, "stop_price": 131}
    assert "trailing_peak_price" not in resumed.position
    assert "trailing_stop_price" not in resumed.position

    resumed.quote = Mock(return_value=(131, 132, NOW))
    resumed.maybe_exit()
    assert resumed.report["closed_trades"][-1]["exit_reason"] == "TRAILING_STOP"
    assert resumed.report["closed_trades"][-1]["exit_price"] == 131


def test_invalid_persisted_trail_fails_closed(step_trail_bot):
    bot = step_trail_bot
    report = json.loads(bot.report_path.read_text())
    report["open_position"]["step_trail"] = {"peak_bid": None, "stop_price": 121}
    with pytest.raises(ValueError, match="observed peak"):
        PaperLive(bot.client, bot.master, bot.future, bot.report_path, report)


def test_transition_gate_blocks_continued_state_and_allows_fresh_signal(tmp_path, monkeypatch):
    monkeypatch.setattr(paper_live, "PAPER_LIVE_REQUIRE_SIGNAL_TRANSITION", True)
    bot = make_entry_bot(tmp_path)
    bot.maybe_enter(LONG_SIGNAL, NOW, previous_indicators=LONG_SIGNAL)
    assert bot.position is None
    bot.client.expiry_list.assert_not_called()
    bot.maybe_enter(LONG_SIGNAL, NOW, previous_indicators=NO_SIGNAL)
    assert bot.position is not None
    assert bot.position["entry_setup"] == "RSI+EMA9_VWAP"
    assert bot.position["mfe_points"] == bot.position["mae_points"] == "NOT_OBSERVED"
    assert bot.position["tick_level_fill_slippage"] == "NOT_OBSERVED"
    assert bot.position["broker_fees"] == "UNVERIFIED"
    bot.client.place_order.assert_not_called()


def test_transition_gate_off_preserves_state_based_entries(tmp_path):
    bot = make_entry_bot(tmp_path)
    bot.maybe_enter(LONG_SIGNAL, NOW, previous_indicators=LONG_SIGNAL)
    assert bot.position is not None


def test_atr_scaled_stop_and_target_replace_fixed_points(tmp_path, monkeypatch):
    monkeypatch.setattr(paper_live, "PAPER_LIVE_ATR_STOP_MULTIPLIER", 1.5)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_ATR_TARGET_MULTIPLIER", 3.0)
    bot = make_entry_bot(tmp_path)
    bot.maybe_enter(LONG_SIGNAL, NOW, atr=None)
    assert bot.position is None
    bot.maybe_enter(LONG_SIGNAL, NOW, atr=30.0)
    assert bot.position["stop_loss"] == pytest.approx(101 - 45)
    assert bot.position["target"] == pytest.approx(101 + 90)
    assert bot.position["entry_controls"]["futures_atr"] == 30.0
    assert bot.position["entry_controls"]["stop_points"] == 45.0


@pytest.mark.parametrize(("realized", "allowed"), [(-6750.0, True), (-6750.01, False)])
def test_new_entry_respects_remaining_daily_stop_risk_budget(
    tmp_path, monkeypatch, realized, allowed
):
    monkeypatch.setattr(paper_live, "MAX_DAILY_LOSS", 10000.0)
    monkeypatch.setattr(paper_live, "STOP_LOSS_POINTS", 20.0)
    monkeypatch.setattr(paper_live, "SLIPPAGE_BUFFER", 5.0)
    bot = make_entry_bot(tmp_path)
    bot.master.loc[:, "SEM_LOT_UNITS"] = "65"
    bot.report["realized_gross_pnl"] = realized
    bot.maybe_enter(LONG_SIGNAL, NOW)
    assert (bot.position is not None) == allowed
    if allowed:
        assert bot.position["quantity"] == 130
        assert bot.position["entry_controls"]["planned_loss_with_buffer"] == 3250.0
    else:
        bot.client.quote_data.assert_not_called()
    bot.client.place_order.assert_not_called()


def test_stop_gap_records_actual_loss_and_never_uses_a_fabricated_stop_fill(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(paper_live, "STOP_LOSS_POINTS", 20.0)
    bot = make_entry_bot(tmp_path)
    bot.master.loc[:, "SEM_LOT_UNITS"] = "65"

    def entry_quote(security_id, quantity, side, details, **kwargs):
        details.update({
            "best_bid": 191.7, "best_ask": 191.75,
            "spread_points": 0.05,
            "spread_bps": 0.05 / 191.725 * 10000,
            "quote_age_s": 0.0, "depth_qty": quantity,
            "min_depth_qty": quantity, "spread_depth_decision": "ALLOW",
        })
        return 191.7, 191.75, NOW

    bot.quote = Mock(side_effect=entry_quote)
    bot.maybe_enter(LONG_SIGNAL, NOW)
    monkeypatch.setattr(paper_live, "MAX_DAILY_LOSS", 1.0)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_MAX_CONSECUTIVE_LOSSES", 2)
    bot.report["closed_trades"] = [{"gross_pnl": -1}, {"gross_pnl": -1}]
    bot.quote.side_effect = None
    bot.quote.return_value = (203.55, 203.6, NOW)
    bot.maybe_exit()
    assert bot.position["step_trail"]["stop_price"] is None
    bot.quote.return_value = (167.65, 168.1, NOW)
    bot.maybe_exit()
    assert bot.position is None
    trade = bot.report["closed_trades"][-1]
    assert trade["exit_reason"] == "STOP_LOSS"
    assert trade["exit_price"] == 167.65
    assert trade["gross_pnl"] == -3133.0
    bot.client.place_order.assert_not_called()


def test_candles_supplies_previous_indicators_and_atr(tmp_path, monkeypatch):
    monkeypatch.setattr(paper_live, "PAPER_LIVE_REQUIRE_SIGNAL_TRANSITION", True)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_ATR_STOP_MULTIPLIER", 1.5)
    data = historical()
    data["close"] = [100 + 0.1 * i for i in range(18)]
    data["high"] = [103.0] * 18
    client = Mock()
    client.intraday_minute_data.return_value = {"status": "success", "data": data}
    bot = PaperLive(client, pd.DataFrame(), "2", tmp_path / "report.json")
    bot.maybe_enter = Mock()
    bot.candles(NOW)
    (_, _, previous, atr, previous_candle), _ = bot.maybe_enter.call_args
    assert previous is not None
    assert atr == pytest.approx(4.0)
    assert previous_candle is None


def test_entry_pause_uses_effective_windows_and_ist(monkeypatch, capsys):
    bot = object.__new__(PaperLive)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_TRADING_WINDOWS", (
        (clock_time(9, 25), clock_time(11, 30)),
        (clock_time(13, 30), clock_time(14, 20)),
    ))
    monkeypatch.setattr(paper_live, "PAPER_LIVE_ENTRY_START_TIME", clock_time(9, 45))
    monkeypatch.setattr(paper_live, "TRADING_END_TIME", "15:00")
    now = datetime.fromisoformat("2026-12-11T09:30:00+05:30")
    assert not bot.entry_window_open(now)
    bot.entry_pause_notice(now)
    message = capsys.readouterr().out
    assert "09:45-11:30,13:30-14:20" in message
    assert "next window opens 09:45" in message
    monkeypatch.setattr(paper_live, "PAPER_LIVE_ENTRY_START_TIME", clock_time(9, 25))
    assert bot.entry_window_open(now)
    assert bot.entry_window_open(datetime.fromisoformat("2026-12-11T04:00:00+00:00"))
    bot.entry_pause_notice(now)
    assert capsys.readouterr().out == ""
    monkeypatch.setattr(paper_live, "TRADING_END_TIME", "11:00")
    bot.entry_pause_notice(now.replace(hour=11, minute=15))
    assert "no further window today" in capsys.readouterr().out


def test_entry_window_is_start_inclusive_and_end_exclusive(tmp_path, monkeypatch):
    monkeypatch.setattr(paper_live, "PAPER_LIVE_ENTRY_START_TIME", clock_time(9, 45))
    monkeypatch.setattr(paper_live, "PAPER_LIVE_ENTRY_END_TIME", clock_time(15, 0))
    bot = PaperLive(Mock(), pd.DataFrame(), "2", tmp_path / "report.json")
    assert not bot.entry_window_open(NOW)
    assert bot.entry_window_open(NOW.replace(hour=9, minute=45))
    assert not bot.entry_window_open(NOW.replace(hour=15, minute=0))
    monkeypatch.setattr(bot, "entry_window_open", lambda now: False)
    bot.maybe_enter({"close": 110, "ema_9": 100, "vwap": 105, "rsi": 70}, NOW)
    bot.client.expiry_list.assert_not_called()


def test_entry_window_is_rechecked_after_quote(tmp_path, monkeypatch):
    bot = PaperLive(Mock(), pd.DataFrame(), "2", tmp_path / "report.json")
    bot.request_data = Mock(side_effect=[
        {"data": ["2099-12-29"]},
        {"data": {"last_price": 64000, "oc": {"64000": {"ce": {"security_id": 123}}}}},
    ])
    bot.quote = Mock(return_value=(100, 101, datetime.now(IST)))
    bot.entry_window_open = Mock(side_effect=[True, False])
    monkeypatch.setattr(paper_live, "option_lot_size", lambda master, security_id: 30)
    monkeypatch.setattr(
        paper_live,
        "option_contract_metadata",
        lambda *args, **kwargs: {
            "lot_size": 30, "tick_size": 0.05, "expiry": "2099-12-29",
            "strike": 64000.0, "option_type": "CE",
        },
    )
    bot.maybe_enter({"close": 110, "ema_9": 100, "vwap": 105, "rsi": 70}, NOW)
    assert bot.position is None


DEFAULT_WINDOWS = config.parse_trading_windows(config.DEFAULT_PAPER_LIVE_TRADING_WINDOWS)


def at_ist(hour, minute):
    return datetime.combine(NOW.date(), clock_time(hour, minute), tzinfo=IST)


@pytest.fixture
def window_clock(monkeypatch):
    """Default IST entry windows plus a settable clock; returns a one-item list holding 'now'."""
    current = [NOW]

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return current[0].astimezone(tz) if tz is not None else current[0].replace(tzinfo=None)

    monkeypatch.setattr(paper_live, "datetime", FakeDatetime)
    monkeypatch.setattr(sys.modules[__name__], "datetime", FakeDatetime)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_TRADING_WINDOWS", DEFAULT_WINDOWS)
    return current


def test_default_trading_windows_skip_midday_chop():
    assert config.DEFAULT_PAPER_LIVE_TRADING_WINDOWS == "09:25-11:30,13:30-14:20"
    assert DEFAULT_WINDOWS == (
        (clock_time(9, 25), clock_time(11, 30)), (clock_time(13, 30), clock_time(14, 20)),
    )


@pytest.mark.parametrize("hour, minute", [(9, 25), (10, 0), (11, 20), (11, 29), (13, 30), (14, 19)])
def test_entries_allowed_inside_ist_windows(tmp_path, window_clock, hour, minute):
    window_clock[0] = at_ist(hour, minute)
    bot = make_entry_bot(tmp_path)
    bot.maybe_enter(LONG_SIGNAL, window_clock[0])
    assert bot.position is not None
    assert bot.position["entry_controls"]["trading_windows"] == ["09:25-11:30", "13:30-14:20"]
    bot.client.place_order.assert_not_called()


@pytest.mark.parametrize(
    "hour, minute", [(9, 20), (11, 30), (11, 35), (11, 45), (12, 30), (13, 15),
                     (13, 29), (14, 20), (14, 59), (15, 5)]
)
def test_entries_blocked_outside_windows_without_api_calls(
    tmp_path, window_clock, capsys, hour, minute
):
    window_clock[0] = at_ist(hour, minute)
    bot = make_entry_bot(tmp_path)
    for _ in range(3):
        bot.maybe_enter(LONG_SIGNAL, window_clock[0])
    assert bot.position is None
    bot.client.expiry_list.assert_not_called()
    bot.client.option_chain.assert_not_called()
    bot.client.quote_data.assert_not_called()
    bot.client.place_order.assert_not_called()
    assert capsys.readouterr().out.count("Entries paused outside entry windows") == 1


@pytest.mark.parametrize(("configured", "expected"), [
    ("09:00-15:30", DEFAULT_WINDOWS),
    ("09:50-10:30,13:45-14:00", (
        (clock_time(9, 50), clock_time(10, 30)), (clock_time(13, 45), clock_time(14, 0)),
    )),
    ("11:30-13:30,14:20-15:30", ()),
])
def test_configured_windows_cannot_widen_hard_entry_limits(configured, expected):
    assert config.limit_paper_entry_windows(config.parse_trading_windows(configured)) == expected


@pytest.mark.parametrize("last_gain", [None, 0, -1])
def test_1120_promising_trade_across_midday_until_reversal_or_40_minutes(
    tmp_path, monkeypatch, window_clock, last_gain
):
    monkeypatch.setattr(paper_live, "MAX_POSITION_HOLD_MINUTES", 20)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_PROMISING_HOLD_MAX_SECONDS", 2400)
    window_clock[0] = at_ist(11, 20)
    bot = make_entry_bot(tmp_path)
    bot.maybe_enter(LONG_SIGNAL, window_clock[0])
    assert bot.position is not None
    bot.position["target"] = bot.position["entry_price"] + 100
    for now in (at_ist(11, 30), at_ist(11, 40), at_ist(11, 59) + timedelta(seconds=59)):
        window_clock[0] = now
        set_exit_bid(bot, 5, now)
        bot.maybe_exit()
        assert bot.position is not None
        bot.maybe_enter(LONG_SIGNAL, now)
        assert bot.client.option_chain.call_count == 1
        if last_gain is not None and now == at_ist(11, 40):
            window_clock[0] += timedelta(seconds=1)
            set_exit_bid(bot, last_gain, window_clock[0])
            bot.maybe_exit()
            break
    else:
        window_clock[0] = at_ist(12, 0)
        set_exit_bid(bot, 5, window_clock[0])
        bot.maybe_exit()
    assert bot.position is None
    assert bot.report["closed_trades"][0]["exit_reason"] == "MAX_HOLD"
    assert bot.report["closed_trades"][0]["exit_time"] == window_clock[0].isoformat()
    assert bot.report["live_orders_enabled"] is False
    bot.client.place_order.assert_not_called()


def test_promising_hold_defaults(monkeypatch):
    monkeypatch.delenv("PAPER_LIVE_PROMISING_HOLD_MAX_SECONDS", raising=False)
    assert config._paper_promising_hold_seconds(20) == 2400
    monkeypatch.setenv("PAPER_LIVE_PROMISING_HOLD_MAX_SECONDS", "0")
    assert config._paper_promising_hold_seconds(20) == 0


def test_fresh_config_caps_wide_windows_and_uses_safe_defaults(monkeypatch):
    for name in ("MAX_POSITION_HOLD_MINUTES", "PAPER_LIVE_PROMISING_HOLD_MAX_SECONDS",
                 "TRADING_MODE", "PAPER_TRADING", "LIVE_TRADING_MODE", "ALLOW_LIVE_ORDERS",
                 "LIVE_FEED_VALIDATED", "LIVE_ORDER_GUARD_VALIDATED", "EXECUTION_MODE",
                 "PAPER_END_MODE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    monkeypatch.setenv("PAPER_LIVE_TRADING_WINDOWS", "09:00-15:30")
    program = """
import sys
from pathlib import Path
from types import ModuleType
auth = ModuleType('auth')
auth.get_client_id = lambda: 'test-client'
auth.get_access_token = lambda: 'test-token'
sys.modules['auth'] = auth
def audit(event, args):
    if event == 'open' and isinstance(args[0], (str, bytes)):
        if Path(args[0]).name in {'.env', '.dhan_token.json'}:
            raise RuntimeError('credential access forbidden')
    if event == 'socket.connect':
        raise RuntimeError('network access forbidden')
sys.addaudithook(audit)
import config
from datetime import time
assert config.MAX_POSITION_HOLD_MINUTES == 20
assert config.PAPER_LIVE_PROMISING_HOLD_MAX_SECONDS == 2400
assert config.PAPER_LIVE_TRADING_WINDOWS == ((time(9, 25), time(11, 30)), (time(13, 30), time(14, 20)))
assert config.TRADING_MODE == 'PAPER' and config.PAPER_TRADING
assert not any((config.LIVE_TRADING_MODE, config.ALLOW_LIVE_ORDERS,
                config.LIVE_FEED_VALIDATED, config.LIVE_ORDER_GUARD_VALIDATED))
"""
    result = subprocess.run([sys.executable, "-c", program], cwd=Path(config.__file__).parent,
                            capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stderr
    assert "restricted to the fixed PAPER entry limits" in result.stderr


def test_1415_promising_trade_exits_by_1455_with_default_hold(
    tmp_path, monkeypatch, window_clock
):
    monkeypatch.setattr(paper_live, "MAX_POSITION_HOLD_MINUTES", 20)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_PROMISING_HOLD_MAX_SECONDS", 2400)
    window_clock[0] = at_ist(14, 15)
    bot = make_entry_bot(tmp_path)
    bot.maybe_enter(LONG_SIGNAL, window_clock[0])
    assert bot.position is not None
    bot.position["target"] = bot.position["entry_price"] + 100
    for now in (at_ist(14, 20), at_ist(14, 35), at_ist(14, 54)):
        window_clock[0] = now
        set_exit_bid(bot, 5, now)
        bot.maybe_exit()
        assert bot.position is not None
    window_clock[0] = at_ist(14, 55)
    set_exit_bid(bot, 5, window_clock[0])
    bot.maybe_exit()
    assert bot.report["closed_trades"][0]["exit_reason"] == "MAX_HOLD"
    assert bot.report["live_orders_enabled"] is False
    bot.client.place_order.assert_not_called()


def test_pause_notice_prints_once_per_blocked_period(tmp_path, window_clock, capsys):
    bot = make_entry_bot(tmp_path)
    for hour, minute in [(11, 35), (11, 45), (12, 30), (13, 15), (13, 29)]:
        window_clock[0] = at_ist(hour, minute)
        bot.maybe_enter(LONG_SIGNAL, window_clock[0])
    out = capsys.readouterr().out
    assert out.count("Entries paused outside entry windows") == 1
    assert "next window opens 13:30" in out
    window_clock[0] = at_ist(13, 30)
    (tmp_path / "fresh").mkdir()
    bot.client.quote_data.return_value = make_entry_bot(tmp_path / "fresh").client.quote_data.return_value
    bot.maybe_enter(LONG_SIGNAL, window_clock[0])
    assert bot.position is not None
    assert bot.client.option_chain.call_count == 1


def lull_position(tmp_path, monkeypatch, window_clock):
    monkeypatch.setattr(paper_live, "MAX_POSITION_HOLD_MINUTES", 600)
    monkeypatch.setattr(paper_live.time, "sleep", Mock())
    window_clock[0] = at_ist(11, 20)
    bot = make_entry_bot(tmp_path)
    bot.maybe_enter(LONG_SIGNAL, window_clock[0])
    assert bot.position is not None
    window_clock[0] = at_ist(12, 0)
    assert not bot.entry_window_open(window_clock[0])
    return bot


@pytest.mark.parametrize("exit_reason", ["STOP_LOSS", "TARGET"])
def test_open_position_exits_normally_during_midday_lull(
    tmp_path, monkeypatch, window_clock, exit_reason
):
    bot = lull_position(tmp_path, monkeypatch, window_clock)
    entry = bot.position["entry_price"]
    level = bot.position["stop_loss"] if exit_reason == "STOP_LOSS" else bot.position["target"]
    set_exit_bid(bot, level - entry, window_clock[0])
    bot.maybe_exit()
    assert bot.position is None
    trade = bot.report["closed_trades"][0]
    assert trade["exit_reason"] == exit_reason
    assert trade["exit_time"] == window_clock[0].isoformat()
    bot.maybe_enter(LONG_SIGNAL, window_clock[0])
    assert bot.position is None
    assert bot.client.option_chain.call_count == 1
    bot.client.place_order.assert_not_called()


@pytest.mark.parametrize(("hour", "minute"), [(11, 30), (14, 20)])
@pytest.mark.parametrize("exit_reason", ["STOP_LOSS", "TARGET"])
def test_entry_pause_boundary_keeps_protective_exits_active(
    tmp_path, monkeypatch, window_clock, hour, minute, exit_reason
):
    bot = lull_position(tmp_path, monkeypatch, window_clock)
    window_clock[0] = at_ist(hour, minute)
    assert not bot.entry_window_open(window_clock[0])
    entry = bot.position["entry_price"]
    level = bot.position["stop_loss"] if exit_reason == "STOP_LOSS" else bot.position["target"]
    set_exit_bid(bot, level - entry, window_clock[0])
    bot.maybe_exit()
    assert bot.report["closed_trades"][0]["exit_reason"] == exit_reason
    bot.maybe_enter(LONG_SIGNAL, window_clock[0])
    assert bot.position is None
    assert bot.client.option_chain.call_count == 1
    bot.client.place_order.assert_not_called()


@pytest.mark.parametrize(("setting", "held_seconds", "gain", "reason"), [
    (0, 1800, 5, "MAX_HOLD"),
    (2400, 1799, -1, None),
    (2400, 1800, 0, "MAX_HOLD"),
    (2400, 1800, 5, None),
    (2400, 2399, 5, None),
    (2400, 2400, 5, "MAX_HOLD"),
])
def test_promising_hold_boundaries(
    tmp_path, monkeypatch, window_clock, setting, held_seconds, gain, reason
):
    monkeypatch.setattr(paper_live, "MAX_POSITION_HOLD_MINUTES", 30)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_PROMISING_HOLD_MAX_SECONDS", setting)
    window_clock[0] = at_ist(10, 0)
    bot = make_entry_bot(tmp_path)
    bot.maybe_enter(LONG_SIGNAL, window_clock[0])
    assert bot.position is not None
    bot.position["target"] = bot.position["entry_price"] + 100
    window_clock[0] += timedelta(seconds=held_seconds)
    set_exit_bid(bot, gain, window_clock[0])
    bot.maybe_exit()
    assert (bot.report["closed_trades"][0]["exit_reason"] if reason else None) == reason
    assert (bot.position is None) == (reason is not None)
    assert bot.report["live_orders_enabled"] is False
    bot.client.place_order.assert_not_called()


def test_extended_hold_ends_when_bid_stops_being_profitable(tmp_path, monkeypatch, window_clock):
    monkeypatch.setattr(paper_live, "MAX_POSITION_HOLD_MINUTES", 30)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_PROMISING_HOLD_MAX_SECONDS", 2400)
    window_clock[0] = at_ist(10, 0)
    bot = make_entry_bot(tmp_path)
    bot.maybe_enter(LONG_SIGNAL, window_clock[0])
    window_clock[0] += timedelta(minutes=30)
    set_exit_bid(bot, 5, window_clock[0])
    bot.maybe_exit()
    assert bot.position is not None
    window_clock[0] += timedelta(seconds=1)
    set_exit_bid(bot, 0, window_clock[0])
    bot.maybe_exit()
    assert bot.report["closed_trades"][0]["exit_reason"] == "MAX_HOLD"
    bot.client.place_order.assert_not_called()


@pytest.mark.parametrize("reason", ["STOP_LOSS", "TARGET", "TRAILING_STOP"])
def test_protective_exits_during_promising_extension(tmp_path, monkeypatch, window_clock, reason):
    monkeypatch.setattr(paper_live, "MAX_POSITION_HOLD_MINUTES", 30)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_PROMISING_HOLD_MAX_SECONDS", 2400)
    window_clock[0] = at_ist(10, 0)
    bot = make_entry_bot(tmp_path)
    bot.maybe_enter(LONG_SIGNAL, window_clock[0])
    entry = bot.position["entry_price"]
    bot.position["stop_loss"] = entry - 10
    if "initial_stop_loss" in bot.position:
        bot.position["initial_stop_loss"] = entry - 10
    bot.position["target"] = entry + 50
    if reason == "TRAILING_STOP":
        bot.position["step_trail"]["stop_price"] = entry + 6
        monkeypatch.setattr(bot, "update_step_trail", Mock())
    window_clock[0] += timedelta(minutes=31)
    set_exit_bid(bot, {"STOP_LOSS": -10, "TARGET": 50, "TRAILING_STOP": 5}[reason], window_clock[0])
    bot.maybe_exit()
    assert bot.report["closed_trades"][0]["exit_reason"] == reason
    bot.client.place_order.assert_not_called()


def test_long_stall_is_closed_on_next_valid_quote(tmp_path, monkeypatch, window_clock):
    monkeypatch.setattr(paper_live, "MAX_POSITION_HOLD_MINUTES", 20)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_PROMISING_HOLD_MAX_SECONDS", 2400)
    window_clock[0] = at_ist(9, 32)
    bot = make_entry_bot(tmp_path)
    bot.maybe_enter(LONG_SIGNAL, window_clock[0])
    entry_price = bot.position["entry_price"]

    window_clock[0] = at_ist(13, 32)
    set_exit_bid(bot, 5, window_clock[0])
    bot.maybe_exit()

    trade = bot.report["closed_trades"][0]
    assert trade["exit_reason"] == "MAX_HOLD"
    assert trade["exit_price"] == entry_price + 5
    assert bot.position is None


@pytest.mark.parametrize("value", ["-1", "abc", "1800.5", "1799", "2401"])
def test_promising_hold_setting_rejects_invalid_values(monkeypatch, value):
    monkeypatch.setenv("PAPER_LIVE_PROMISING_HOLD_MAX_SECONDS", value)
    with pytest.raises(ValueError, match="PAPER_LIVE_PROMISING_HOLD_MAX_SECONDS"):
        config._paper_promising_hold_seconds(30)


def test_1420_window_keeps_exits_active_until_1500(tmp_path, monkeypatch, window_clock):
    monkeypatch.setattr(paper_live, "PAPER_LIVE_TRADING_WINDOWS",
                        config.parse_trading_windows("09:25-11:30,13:30-14:20"))
    monkeypatch.setattr(paper_live, "TRADING_END_TIME", "15:30")
    monkeypatch.setattr(paper_live, "MAX_POSITION_HOLD_MINUTES", 600)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_PROMISING_HOLD_MAX_SECONDS", 0)
    window_clock[0] = at_ist(14, 15)
    bot = make_entry_bot(tmp_path)
    bot.maybe_enter(LONG_SIGNAL, window_clock[0])
    assert bot.position is not None
    for hour, minute in [(11, 30), (13, 29), (14, 20), (14, 59), (15, 0)]:
        assert not bot.entry_window_open(at_ist(hour, minute))
    window_clock[0] = at_ist(14, 59)
    set_exit_bid(bot, 5, window_clock[0])
    bot.maybe_exit()
    assert bot.position is not None
    window_clock[0] = at_ist(15, 0)
    set_exit_bid(bot, 5, window_clock[0])
    bot.maybe_exit("SESSION_END")
    assert bot.report["closed_trades"][0]["exit_reason"] == "DAILY_CUTOFF"
    assert bot.report["live_orders_enabled"] is False
    bot.client.place_order.assert_not_called()


def test_opt_in_1420_cutoff_blocks_entries_but_not_protective_exit(
    tmp_path, monkeypatch, window_clock
):
    bot = lull_position(tmp_path, monkeypatch, window_clock)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_TRADING_WINDOWS",
                        config.parse_trading_windows("09:25-11:30,13:30-14:20"))
    assert bot.entry_window_open(at_ist(14, 19))
    window_clock[0] = at_ist(14, 20)
    assert not bot.entry_window_open(window_clock[0])
    set_exit_bid(bot, bot.position["stop_loss"] - bot.position["entry_price"], window_clock[0])
    bot.maybe_exit()
    assert bot.report["closed_trades"][0]["exit_reason"] == "STOP_LOSS"
    bot.maybe_enter(LONG_SIGNAL, window_clock[0])
    assert bot.position is None
    bot.client.place_order.assert_not_called()


def test_trailing_stop_arms_and_exits_during_midday_lull(tmp_path, monkeypatch, window_clock):
    bot = lull_position(tmp_path, monkeypatch, window_clock)
    entry = bot.position["entry_price"]
    bot.position["target"] = entry + 1000
    set_exit_bid(bot, 30, window_clock[0])
    bot.maybe_exit()
    assert bot.position is not None
    trail_stop = bot.position["step_trail"]["stop_price"]
    assert trail_stop is not None and entry < trail_stop < entry + 30
    window_clock[0] = at_ist(12, 30)
    set_exit_bid(bot, trail_stop - entry, window_clock[0])
    bot.maybe_exit()
    assert bot.position is None
    assert bot.report["closed_trades"][0]["exit_reason"] == "TRAILING_STOP"
    assert bot.report["live_orders_enabled"] is False
    bot.client.place_order.assert_not_called()


@pytest.mark.parametrize("value", [
    "", "   ", "11:30-09:25", "09:25-09:25", "9:25-11:30", "25:00-26:00", "09:60-10:00",
    "09:25-11:30,", "09:25-11:30,11:00-12:00", "13:30-15:00,09:25-11:30",
    "09:25 11:30", "09:25-11:30;13:30-15:00", "09:25\u201311:30",
])
def test_invalid_trading_windows_fail_closed(value):
    with pytest.raises(ValueError, match="PAPER_LIVE_TRADING_WINDOWS"):
        config.parse_trading_windows(value)


def test_trading_windows_tolerate_spaces_and_keep_live_guards_off():
    assert config.parse_trading_windows(" 09:25-11:30 , 13:30-14:20 ") == DEFAULT_WINDOWS
    assert config.parse_trading_windows("09:25-11:30,11:30-12:00")[1][0] == clock_time(11, 30)
    assert config.LIVE_TRADING_MODE is False
    assert config.ALLOW_LIVE_ORDERS is False
    assert config.LIVE_FEED_VALIDATED is False
    assert config.LIVE_ORDER_GUARD_VALIDATED is False


def test_loss_cap_and_contract_cooldown_survive_resume(tmp_path, monkeypatch):
    monkeypatch.setattr(paper_live, "PAPER_LIVE_MAX_CONSECUTIVE_LOSSES", 2)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_STOP_COOLDOWN_SECONDS", 60)
    path = tmp_path / "report.json"
    bot = PaperLive(Mock(), pd.DataFrame(), "2", path)
    bot.report["closed_trades"] = [
        {"security_id": "123", "gross_pnl": -25, "exit_reason": "STOP_LOSS",
         "exit_time": (NOW - timedelta(seconds=30)).isoformat()},
        {"security_id": "456", "gross_pnl": -10, "exit_reason": "STOP_LOSS",
         "exit_time": (NOW - timedelta(seconds=10)).isoformat()},
    ]
    bot.persist()
    resumed = PaperLive(Mock(), pd.DataFrame(), "2", path, json.loads(path.read_text()))
    assert resumed.loss_limit_reached()
    resumed.maybe_enter({"close": 110, "ema_9": 100, "vwap": 105, "rsi": 70}, NOW)
    resumed.client.expiry_list.assert_not_called()
    assert resumed.contract_cooling_down("123", NOW)
    assert not resumed.contract_cooling_down("123", NOW + timedelta(seconds=30))
    assert not resumed.contract_cooling_down("999", NOW)
    resumed.report["closed_trades"].append({"gross_pnl": 1})
    assert not resumed.loss_limit_reached()


def test_stopped_contract_is_not_reentered_during_cooldown(tmp_path, monkeypatch):
    monkeypatch.setattr(paper_live, "PAPER_LIVE_STOP_COOLDOWN_SECONDS", 60)
    client = Mock()
    client.expiry_list.return_value = {"status": "success", "data": {"data": ["2099-12-29"]}}
    client.option_chain.return_value = {"status": "success", "data": {"data": {
        "last_price": 64000, "oc": {"64000": {"ce": {"security_id": 123}}},
    }}}
    bot = PaperLive(client, pd.DataFrame(), "2", tmp_path / "report.json")
    bot.report["closed_trades"] = [{
        "security_id": "123", "gross_pnl": -1, "exit_reason": "STOP_LOSS",
        "exit_time": (datetime.now(IST) - timedelta(seconds=1)).isoformat(),
    }]
    bot.maybe_enter({"close": 110, "ema_9": 100, "vwap": 105, "rsi": 70}, NOW)
    assert bot.position is None
    client.quote_data.assert_not_called()
    client.place_order.assert_not_called()


def test_request_limiter_and_rl001_retry(tmp_path, monkeypatch):
    elapsed = [0.0]
    monkeypatch.setattr(paper_live.time, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(paper_live.time, "sleep", lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds))
    bot = PaperLive(Mock(), pd.DataFrame(), "2", tmp_path / "report.json")
    calls = []

    def request():
        calls.append(elapsed[0])
        return {"status": "success", "data": {}}

    bot.request_data("quote", request)
    bot.request_data("quote", request)
    assert calls == pytest.approx([0, 1.1])
    calls.clear()
    bot.request_data("chain", request)
    bot.request_data("chain", request)
    assert calls[1] - calls[0] == pytest.approx(3.1)
    calls.clear()
    bot.request_data("data", request)
    bot.request_data("data", request)
    assert calls[1] - calls[0] == pytest.approx(0.25)
    limited = Mock(side_effect=[
        {"status": "failure", "remarks": {"error_code": "RL001"}},
        {"status": "success", "data": {}},
    ])
    before = elapsed[0]
    assert bot.request_data("data", limited) == {}
    assert limited.call_count == 2
    assert elapsed[0] - before >= 2
    limited = Mock(return_value={"status": "failure", "remarks": {"error_code": "RL001"}})
    with pytest.raises(paper_live.DhanRateLimitError):
        bot.request_data("data", limited)
    assert limited.call_count == 3


def test_future_selection_uses_nearest_unexpired_banknifty_contract():
    master = pd.DataFrame([
        {"SEM_EXM_EXCH_ID": "NSE", "SEM_SEGMENT": "D",
         "SEM_INSTRUMENT_NAME": "FUTIDX",
         "SEM_TRADING_SYMBOL": "BANKNIFTY-Dec2026-FUT", "SEM_EXPIRY_DATE": "2026-12-29",
         "SEM_SMST_SECURITY_ID": "2"},
        {"SEM_EXM_EXCH_ID": "NSE", "SEM_SEGMENT": "D",
         "SEM_INSTRUMENT_NAME": "FUTIDX",
         "SEM_TRADING_SYMBOL": "BANKNIFTY-Nov2026-FUT", "SEM_EXPIRY_DATE": "2026-11-24",
         "SEM_SMST_SECURITY_ID": "1"},
    ])
    assert select_future(master, NOW.date()) == "2"


def test_option_lot_size_comes_from_banknifty_instrument_master():
    master = pd.DataFrame([
        {
            "SEM_EXM_EXCH_ID": "NSE",
            "SEM_SEGMENT": "D",
            "SEM_INSTRUMENT_NAME": "OPTIDX",
            "SEM_SMST_SECURITY_ID": "456",
            "SEM_TRADING_SYMBOL": "BANKNIFTY-Dec2026-CE",
            "SEM_LOT_UNITS": "30",
            "SEM_TICK_SIZE": "0.05",
            "SEM_EXPIRY_DATE": "2026-12-29",
            "SEM_STRIKE_PRICE": "64000",
            "SEM_OPTION_TYPE": "CE",
        },
        {
            "SEM_EXM_EXCH_ID": "NSE",
            "SEM_SEGMENT": "D",
            "SEM_INSTRUMENT_NAME": "OPTIDX",
            "SEM_SMST_SECURITY_ID": "123",
            "SEM_TRADING_SYMBOL": "BANKNIFTY-Dec2026-CE",
            "SEM_LOT_UNITS": "30",
            "SEM_TICK_SIZE": "0.05",
            "SEM_EXPIRY_DATE": "2026-12-29",
            "SEM_STRIKE_PRICE": "64000",
            "SEM_OPTION_TYPE": "CE",
        },
    ])
    assert option_lot_size(master, "123") == 30
    assert option_lot_size(master, "456") == 30
    with pytest.raises(RuntimeError, match="missing or ambiguous"):
        option_lot_size(pd.concat([master, master.iloc[[0]]]), "456")


def test_entry_uses_last_tuesday_monthly_expiry_and_master_lot_size(tmp_path):
    bot = make_entry_bot(tmp_path)
    bot.master.loc[0, "SEM_EXPIRY_DATE"] = "2026-12-29"
    bot.client.expiry_list.return_value = {
        "status": "success",
        "data": {
            "data": ["2026-12-08", "2026-11-24", "2026-12-02", "2026-12-29"]
        },
    }

    bot.maybe_enter(LONG_SIGNAL, NOW)

    assert bot.position["expiry"] == "2026-12-29"
    assert bot.position["dte"] == 29
    assert bot.position["is_expiry_day"] is False
    assert bot.position["expiry_weekday"] == "Tuesday"
    assert bot.position["expiry_cycle"] == "monthly_only"
    assert bot.position["quantity"] == 60
    assert bot.position["tick_size"] == 0.05
    bot.client.expiry_list.assert_called_once_with(25, "IDX_I")
    bot.client.option_chain.assert_called_once_with(25, "IDX_I", "2026-12-29")


def test_order_manager_uses_broker_monthly_expiry_for_banknifty_options(monkeypatch):
    client = Mock()
    client.expiry_list.return_value = {
        "status": "success",
        "data": {"data": ["2099-12-08", "2099-12-02", "2099-12-29"]},
    }
    client.option_chain.return_value = {
        "data": {"oc": {"25000.000000": {"ce": {"security_id": 456}}}}
    }
    manager = OrderManager.__new__(OrderManager)
    manager.paper_trading = False
    manager.dhan = client
    manager._data_throttle = Throttle(5, 1.0)
    manager._option_chain_throttle = Throttle(1, 3.1)
    monkeypatch.setattr("order_manager.INDEX_SECURITY_ID", "25")
    monkeypatch.setattr("order_manager.INDEX_SYMBOL", "BANKNIFTY")
    monkeypatch.setattr("order_manager.INDEX_EXCHANGE_SEGMENT", "IDX_I")
    manager.index_security_id = "25"

    token = asyncio.run(manager.get_option_token(25000, OptionType.CALL))

    assert token == "456"
    client.expiry_list.assert_called_once_with(25, "IDX_I")
    client.option_chain.assert_called_once_with(
        under_security_id="25",
        under_exchange_segment="IDX_I",
        expiry="2099-12-29",
    )


def test_default_strike_helpers_use_configured_nifty_interval():
    assert calculate_atm_strike(22540) == 22550
    assert get_strike_range(22500, num_strikes=1) == [22450, 22500, 22550]


@pytest.mark.parametrize(("exit_bid", "expected"), [(142, 2460), (79, -1320)])
def test_paper_trade_uses_option_bid_ask_and_reports_gross_pnl(tmp_path, exit_bid, expected, capsys):
    current = datetime.now(IST).replace(microsecond=0)
    master = pd.DataFrame([{
        "SEM_EXM_EXCH_ID": "NSE", "SEM_SEGMENT": "D",
        "SEM_INSTRUMENT_NAME": "OPTIDX", "SEM_SMST_SECURITY_ID": "123",
        "SEM_TRADING_SYMBOL": "BANKNIFTY-OPT", "SEM_LOT_UNITS": "30",
        "SEM_TICK_SIZE": "0.05", "SEM_EXPIRY_DATE": "2099-12-29",
        "SEM_STRIKE_PRICE": "64000", "SEM_OPTION_TYPE": "CE",
    }])
    client = Mock()
    client.expiry_list.return_value = {"status": "success", "data": {"data": ["2099-12-29"]}}
    client.option_chain.return_value = {
        "status": "success", "data": {"data": {
            "last_price": 64000, "oc": {"64000.000000": {"ce": {"security_id": 123}}}
        }},
    }
    client.quote_data.side_effect = [
        {"status": "success", "data": quote(
            current, bid=100, ask=101, quantity=130
        )},
        {"status": "success", "data": quote(
            current, bid=exit_bid, ask=exit_bid + 1, quantity=130
        )},
    ]
    report_path = tmp_path / "report.json"
    bot = PaperLive(client, master, "2", report_path, index_security_id="25")
    bot.maybe_enter({"close": 110, "ema_9": 100, "vwap": 105, "rsi": 70}, current)
    assert bot.position["entry_price"] == 101
    bot.maybe_exit()
    assert bot.position is None
    assert bot.report["closed_trades"][0]["gross_pnl"] == expected
    assert f"gross P&L {expected:+.2f}" in capsys.readouterr().out
    assert bot.report["closed_trades"][0]["net_pnl"] is None
    assert bot.report["closed_trades"][0]["entry_quote"]["best_bid"] == 100
    assert bot.report["closed_trades"][0]["entry_quote"]["best_ask"] == 101
    assert bot.report["closed_trades"][0]["entry_quote"]["spread_points"] == 1
    assert bot.report["closed_trades"][0]["exit_quote"]["best_bid"] == exit_bid
    assert bot.report["closed_trades"][0]["entry_controls"]["max_spread_bps"] == 0
    assert bot.report["live_orders_enabled"] is False
    assert report_path.exists()
    client.place_order.assert_not_called()


def test_banknifty_trail_tracks_option_high_without_downward_ratchet(
    tmp_path, monkeypatch, caplog
):
    bot = make_open_banknifty_position(tmp_path, monkeypatch)
    position = bot.position
    assert position["entry_price"] == 101
    assert position["quantity"] == 60
    assert position["lot_size"] == 30
    assert position["lots"] == 2

    bot.quote = Mock(return_value=(125.99, 126.99, NOW))
    bot.maybe_exit()
    assert bot.position is position
    assert position["step_trail"]["stop_price"] is None

    bot.quote.return_value = (126, 127, NOW)
    bot.maybe_exit()
    assert position["step_trail"]["stop_price"] == pytest.approx(121)

    bot.quote.return_value = (131, 132, NOW)
    bot.maybe_exit()
    assert position["step_trail"]["stop_price"] == pytest.approx(126)

    bot.quote.return_value = (136, 137, NOW)
    bot.maybe_exit()
    assert position["step_trail"]["stop_price"] == pytest.approx(131)

    bot.quote.return_value = (133, 134, NOW)
    bot.maybe_exit()
    assert bot.position is position
    assert position["step_trail"]["stop_price"] == pytest.approx(131)

    saved_report = json.loads(bot.report_path.read_text(encoding="utf-8"))
    resumed = PaperLive(
        Mock(), bot.master, "2", bot.report_path, saved_report
    )
    resumed.quote = Mock(return_value=(132, 133, NOW))
    resumed.maybe_exit()
    assert resumed.position["step_trail"]["stop_price"] == pytest.approx(131)

    resumed.quote.return_value = (131, 132, NOW)
    resumed.maybe_exit()
    trade = resumed.report["closed_trades"][-1]
    assert trade["exit_reason"] == "TRAILING_STOP"
    assert trade["exit_price"] == pytest.approx(131)
    assert resumed.position is None

    events = [
        json.loads(record.message.split("PAPER_STEP_TRAIL ", 1)[1])
        for record in caplog.records
        if "PAPER_STEP_TRAIL " in record.message
    ]
    assert [event["reason"] for event in events] == [
        "TRAIL_ARMED",
        "TRAIL_STEPPED",
        "TRAIL_STEPPED",
        "TRAILING_STOP",
    ]
    arm_context, step_context = events[0], events[1]
    assert arm_context["trigger_bid"] == 126
    assert arm_context["trailed_stop_price"] == 121
    assert step_context["threshold_points"] == 30
    exit_context = events[-1]
    assert exit_context["entry_price"] == 101
    assert exit_context["peak_bid"] == 136
    assert exit_context["trigger_bid"] == 131
    assert exit_context["trailed_stop_price"] == 131
    assert exit_context["exit_price"] == 131
    assert exit_context["exit_points"] == 30
    assert exit_context["quantity"] == 60
    assert exit_context["lot_size"] == 30
    assert exit_context["lots"] == 2
    assert exit_context["timestamp"]
    assert resumed.report["live_orders_enabled"] is False
    bot.client.place_order.assert_not_called()
    resumed.client.place_order.assert_not_called()


def test_banknifty_trail_updates_immediately_to_five_points_below_peak(
    tmp_path, monkeypatch, caplog
):
    bot = make_open_banknifty_position(tmp_path, monkeypatch)
    bot.quote = Mock(return_value=(136, 137, NOW))
    bot.maybe_exit()

    assert bot.position["step_trail"]["stop_price"] == pytest.approx(131)
    events = [
        json.loads(record.message.split("PAPER_STEP_TRAIL ", 1)[1])["reason"]
        for record in caplog.records if "PAPER_STEP_TRAIL " in record.message
    ]
    assert events == ["TRAIL_ARMED"]
    bot.client.place_order.assert_not_called()


def test_banknifty_initial_stop_remains_active_before_trail_arms(
    tmp_path, monkeypatch
):
    bot = make_open_banknifty_position(tmp_path, monkeypatch)
    bot.quote = Mock(return_value=(81, 82, NOW))
    bot.maybe_exit()

    assert bot.report["closed_trades"][-1]["exit_reason"] == "STOP_LOSS"
    assert bot.report["closed_trades"][-1]["exit_price"] == pytest.approx(81)
    assert bot.position is None
    bot.client.place_order.assert_not_called()


def test_banknifty_trail_target_exits_at_plus_40_points(
    tmp_path, monkeypatch
):
    bot = make_open_banknifty_position(tmp_path, monkeypatch)
    bot.quote = Mock(return_value=(141, 142, NOW))
    bot.maybe_exit()

    trade = bot.report["closed_trades"][-1]
    assert trade["exit_reason"] == "TARGET"
    assert trade["exit_price"] == pytest.approx(141)
    assert trade["exit_price"] - trade["entry_price"] == pytest.approx(40)
    assert bot.position is None
    assert bot.report["live_orders_enabled"] is False
    bot.client.place_order.assert_not_called()


@pytest.mark.parametrize(
    ("exit_time", "expected_reason"),
    [
        (NOW + timedelta(minutes=31), "MAX_HOLD"),
        (NOW.replace(hour=15, minute=0), "DAILY_CUTOFF"),
    ],
)
def test_banknifty_trail_preserves_max_hold_and_cutoff_exits(
    tmp_path, monkeypatch, exit_time, expected_reason
):
    bot = make_open_banknifty_position(tmp_path, monkeypatch)

    class ExitDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return (
                exit_time.astimezone(tz)
                if tz is not None else exit_time.replace(tzinfo=None)
            )

    monkeypatch.setattr(paper_live, "datetime", ExitDatetime)
    bot.quote = Mock(return_value=(101, 102, exit_time))
    bot.maybe_exit()

    assert bot.report["closed_trades"][-1]["exit_reason"] == expected_reason
    assert bot.position is None
    bot.client.place_order.assert_not_called()


def test_trail_off_preserves_initial_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(paper_live, "INDEX_SYMBOL", "BANKNIFTY")
    monkeypatch.setattr(paper_live, "STOP_LOSS_POINTS", 20.0)
    monkeypatch.setattr(paper_live, "TARGET_POINTS", 40.0)
    monkeypatch.setattr(
        paper_live, "PAPER_LIVE_STEP_TRAIL_ENABLED", False
    )
    bot = make_entry_bot(tmp_path)
    bot.maybe_enter(LONG_SIGNAL, NOW)
    initial_stop = bot.position["stop_loss"]
    bot.quote = Mock(return_value=(131, 132, NOW))
    bot.maybe_exit()

    assert bot.position is not None
    assert bot.position["stop_loss"] == initial_stop
    assert bot.position["step_trail"]["stop_price"] is None
    assert bot.report["live_orders_enabled"] is False
    bot.client.place_order.assert_not_called()


def test_nifty_keeps_nearest_expiry_master_lots_and_discrete_trail_on_resume(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(paper_live, "INDEX_SYMBOL", "NIFTY")
    bot = make_entry_bot(tmp_path)
    bot.index_security_id = "13"
    bot.master.loc[0, "SEM_LOT_UNITS"] = "65"
    bot.master.loc[0, "SEM_EXPIRY_DATE"] = "2026-12-02"
    bot.client.expiry_list.return_value = {
        "status": "success",
        "data": {"data": ["2026-12-29", "2026-11-24", "2026-12-02"]},
    }
    bot.maybe_enter(LONG_SIGNAL, NOW)
    assert bot.position["expiry"] == "2026-12-02"
    assert bot.position["quantity"] == 130
    assert bot.position["entry_controls"]["step_trail_enabled"] is True
    bot.client.option_chain.assert_called_once_with(13, "IDX_I", "2026-12-02")
    initial_stop = bot.position["stop_loss"]
    entry = bot.position["entry_price"]
    for gain, floor in [(24.99, None), (25, 20), (29.99, 20), (30, 25), (35, 30)]:
        bid = entry + gain
        bot.client.quote_data.return_value = {
            "status": "success",
            "data": quote(NOW, bid=bid, ask=bid + 1, quantity=130),
        }
        bot.maybe_exit()
        assert bot.position["stop_loss"] == initial_stop
        assert bot.position["step_trail"]["stop_price"] == (
            None if floor is None else entry + floor
        )
    monkeypatch.setattr(paper_live, "PAPER_LIVE_STEP_TRAIL_ENABLED", False)
    resumed = PaperLive(
        bot.client, bot.master, bot.future, bot.report_path,
        json.loads(bot.report_path.read_text()), index_security_id="13",
    )
    resumed.client.quote_data.return_value = {
        "status": "success",
        "data": quote(NOW, bid=entry + 29, ask=entry + 30, quantity=130),
    }
    resumed.maybe_exit()
    assert resumed.position is None
    assert resumed.report["closed_trades"][-1]["exit_reason"] == "TRAILING_STOP"
    assert resumed.report["closed_trades"][-1]["exit_price"] == entry + 29
    assert resumed.report["live_orders_enabled"] is False
    resumed.client.place_order.assert_not_called()


def test_disabling_trail_preserves_an_already_armed_floor(tmp_path, monkeypatch):
    bot = make_open_banknifty_position(tmp_path, monkeypatch)
    bot.quote = Mock(return_value=(126, 127, NOW))
    bot.maybe_exit()
    assert bot.position["step_trail"]["stop_price"] == pytest.approx(121)

    monkeypatch.setattr(paper_live, "PAPER_LIVE_STEP_TRAIL_ENABLED", False)
    bot.quote.return_value = (121, 122, NOW)
    bot.maybe_exit()

    assert bot.position is None
    assert bot.report["closed_trades"][-1]["exit_reason"] == "TRAILING_STOP"
    bot.client.place_order.assert_not_called()


@pytest.mark.parametrize("invalid", [None, [], {}])
def test_resume_rejects_invalid_saved_tranches(tmp_path, invalid):
    report_path = tmp_path / "report.json"
    original = PaperLive(Mock(), pd.DataFrame(), "2", report_path)
    original.report["open_position"] = {
        "security_id": "123", "entry_price": 105, "entry_time": NOW.isoformat(),
        "quantity": 50, "lot_size": 25, "tranches": invalid,
    }
    with pytest.raises(ValueError, match="Invalid saved paper tranche state"):
        PaperLive(Mock(), pd.DataFrame(), "2", report_path, original.report)


def test_resume_preserves_saved_tranches(tmp_path):
    report_path = tmp_path / "report.json"
    original = PaperLive(Mock(), pd.DataFrame(), "2", report_path)
    tranches = [
        {"leg_index": 0, "entry_price": 100, "qty": 25},
        {"leg_index": 1, "entry_price": 110, "qty": 25},
    ]
    original.position = {
        "security_id": "123", "entry_price": 105, "entry_time": NOW.isoformat(),
        "quantity": 50, "lot_size": 25, "state": "SCALED_OPEN",
        "tranches": tranches,
    }
    original.persist()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    resumed = PaperLive(Mock(), pd.DataFrame(), "2", report_path, report)
    assert resumed.position["tranches"] == tranches
    assert resumed.position["state"] == "SCALED_OPEN"


def test_resume_preserves_open_position_and_realized_trades(tmp_path):
    report_path = tmp_path / "report.json"
    original = PaperLive(Mock(), pd.DataFrame(), "2", report_path)
    original.position = {"security_id": "123", "entry_price": 101}
    original.report["closed_trades"] = [{"gross_pnl": -25}]
    original.report["realized_gross_pnl"] = -25
    original.report["last_completed_candle"] = NOW.isoformat()
    original.report["status"] = "OPEN_POSITION_UNPRICED"
    original.persist()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    resumed = PaperLive(Mock(), pd.DataFrame(), "2", report_path, report)
    assert resumed.position == original.position
    assert resumed.report["realized_gross_pnl"] == -25
    assert resumed.report["losing_trades"] == 1
    assert resumed.report["status"] == "RUNNING"
    assert resumed.last_candle == NOW
    assert resumed.report["recovery_history"][0]["previous_status"] == "OPEN_POSITION_UNPRICED"
    assert resumed.report["recovery_history"][0]["previous_owner_pid"] == os.getpid()


def test_resumed_daily_loss_limit_prevents_new_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(paper_live, "MAX_DAILY_LOSS", 100)
    bot = PaperLive(Mock(), pd.DataFrame(), "2", tmp_path / "report.json")
    bot.report["realized_gross_pnl"] = -100
    bot.maybe_enter({"close": 110, "ema_9": 100, "vwap": 105, "rsi": 70}, NOW)
    assert bot.position is None
    bot.client.expiry_list.assert_not_called()


def test_session_window_waits_before_open_and_rejects_weekend_or_after_close(monkeypatch):
    monkeypatch.setattr("paper_live.TRADING_END_TIME", "15:30")
    before_open = NOW.replace(hour=8)
    start, end = session_window(before_open)
    assert start.hour == 9 and start.minute == 15
    assert end.hour == 15 and end.minute == 0
    with pytest.raises(RuntimeError, match="weekday"):
        session_window(NOW.replace(day=29))
    with pytest.raises(RuntimeError, match="close"):
        session_window(NOW.replace(hour=15, minute=0))


def test_paper_cutoff_keeps_an_earlier_configured_close(monkeypatch):
    monkeypatch.setattr(paper_live, "TRADING_END_TIME", "14:45")
    _, end = session_window(NOW)
    assert end == NOW.replace(hour=14, minute=45)


@pytest.mark.parametrize(("moment", "can_enter"), [
    (clock_time(14, 59, 59), True),
    (clock_time(15, 0), False),
    (clock_time(15, 0, 1), False),
])
def test_hard_cutoff_blocks_entries_even_with_later_configured_window(
    tmp_path, monkeypatch, moment, can_enter
):
    current = datetime.combine(NOW.date(), moment, tzinfo=IST)

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return current

    monkeypatch.setattr(paper_live, "datetime", FakeDatetime)
    monkeypatch.setattr(sys.modules[__name__], "datetime", FakeDatetime)
    monkeypatch.setattr(paper_live, "PAPER_LIVE_ENTRY_END_TIME", clock_time(15, 30))
    bot = make_entry_bot(tmp_path)
    bot.maybe_enter(LONG_SIGNAL, current)
    assert (bot.position is not None) == can_enter
    if not can_enter:
        bot.client.expiry_list.assert_not_called()
        bot.client.quote_data.assert_not_called()
    bot.client.place_order.assert_not_called()


def test_quote_crossing_hard_cutoff_cannot_create_an_entry(tmp_path, monkeypatch):
    current = [NOW.replace(hour=14, minute=59, second=59)]

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return current[0]

    monkeypatch.setattr(paper_live, "datetime", FakeDatetime)
    bot = make_entry_bot(tmp_path)

    def delayed_quote(*args, **kwargs):
        current[0] += timedelta(seconds=1)
        return 100, 101, current[0]

    bot.quote = Mock(side_effect=delayed_quote)
    bot.maybe_enter(LONG_SIGNAL, current[0])
    bot.quote.assert_called_once()
    assert bot.position is None
    assert json.loads(bot.report_path.read_text())["open_position"] is None
    bot.client.place_order.assert_not_called()


@pytest.mark.parametrize("stale", [False, True])
def test_cutoff_forces_exit_but_never_fabricates_an_unpriced_fill(
    tmp_path, monkeypatch, stale
):
    bot = make_entry_bot(tmp_path)
    bot.maybe_enter(LONG_SIGNAL, NOW)
    current = NOW.replace(hour=15, minute=0)

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return current

    monkeypatch.setattr(paper_live, "datetime", FakeDatetime)
    bot.position["entry_time"] = (current - timedelta(seconds=1)).isoformat()
    observed = current - timedelta(seconds=31) if stale else current
    bot.client.quote_data.return_value = {
        "status": "success", "data": quote(observed, quantity=130),
    }
    if stale:
        with pytest.raises(paper_live.QuoteRejection, match="stale"):
            bot.maybe_exit()
        assert bot.position is not None
        assert not bot.report["closed_trades"]
    else:
        bot.maybe_exit()
        assert bot.position is None
        assert bot.report["closed_trades"][0]["exit_reason"] == "DAILY_CUTOFF"
        assert json.loads(bot.report_path.read_text())["open_position"] is None
    bot.client.place_order.assert_not_called()


@pytest.mark.parametrize("unpriced", [False, True])
def test_main_stops_at_cutoff_and_closes_position_even_with_long_duration(
    tmp_path, monkeypatch, unpriced
):
    bot = make_entry_bot(tmp_path)
    bot.maybe_enter(LONG_SIGNAL, NOW)
    clock = [NOW.replace(hour=14, minute=59, second=59)]
    bot.position["entry_time"] = clock[0].isoformat()
    def exit_quote(*args, **kwargs):
        if unpriced:
            raise ValueError("Missing executable bid")
        return 100, 101, clock[0]

    bot.quote = Mock(side_effect=exit_quote)
    bot.candles = Mock()
    bot.warmup_candles = Mock()

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    def sleep(seconds):
        clock[0] += timedelta(seconds=seconds)

    context = Mock()
    context.get_client_id.return_value = "client"
    context.get_access_token.return_value = "token"
    factory = Mock(return_value=bot)
    monkeypatch.setattr(paper_live, "datetime", FakeDatetime)
    monkeypatch.setattr(paper_live, "REPORT_DIR", tmp_path)
    monkeypatch.setattr(paper_live, "running_paper_processes", lambda: [])
    monkeypatch.setattr(paper_live, "TRADING_END_TIME", "15:30")
    monkeypatch.setattr(paper_live, "get_dhan_context", lambda: context)
    monkeypatch.setattr(paper_live, "verify_profile", lambda *_: {"dhanClientId": "client"})
    monkeypatch.setattr(paper_live, "load_master", lambda: None)
    monkeypatch.setattr(paper_live, "select_index", lambda *_: "25")
    monkeypatch.setattr(paper_live, "select_future", lambda *_: "2")
    monkeypatch.setattr(paper_live, "dhanhq", Mock())
    monkeypatch.setattr(paper_live, "PaperMarketDataHTTP", Mock())
    monkeypatch.setattr(paper_live, "PaperLive", factory)
    monkeypatch.setattr(paper_live.time, "sleep", sleep)
    monkeypatch.setattr(paper_live.signal, "signal", lambda *_: None)
    monkeypatch.setattr(sys, "argv", ["paper_live.py", "--duration-minutes", "60"])
    if unpriced:
        with pytest.raises(SystemExit) as exit_error:
            paper_live.main()
        assert exit_error.value.code != 0
    else:
        paper_live.main()

    cutoff = NOW.replace(hour=15, minute=0)
    assert clock[0] == cutoff
    assert factory.call_args.kwargs["entry_deadline"] == cutoff
    bot.warmup_candles.assert_not_called()
    if not unpriced:
        bot.candles.assert_called_once_with(cutoff - timedelta(seconds=1))
    saved = json.loads(bot.report_path.read_text())
    if unpriced:
        assert saved["open_position"] is not None
        assert not saved["closed_trades"]
        assert saved["status"] == "OPEN_POSITION_UNPRICED"
    else:
        assert saved["open_position"] is None
        assert saved["closed_trades"][0]["exit_reason"] == "DAILY_CUTOFF"
        assert saved["status"] == "FINISHED"
    bot.client.place_order.assert_not_called()


@pytest.mark.skipif(os.name != "nt", reason="Windows legacy-process detection")
def test_running_legacy_session_is_not_started_twice(tmp_path, monkeypatch):
    report_path = tmp_path / "paper_live_20261130_091500.json"
    report_path.write_text(json.dumps({
        "mode": "PAPER_LIVE_DATA", "started_at": NOW.isoformat(),
        "status": "RUNNING", "open_position": None,
    }), encoding="utf-8")
    original = report_path.read_bytes()
    monkeypatch.setattr(paper_live, "running_paper_processes", lambda: [123])
    with pytest.raises(RuntimeError, match=r"123.*still active"):
        existing_session(tmp_path, NOW.date())
    with pytest.raises(RuntimeError, match=r"123.*still active"):
        existing_session(tmp_path, NOW.date(), report_path)
    assert report_path.read_bytes() == original


@pytest.mark.skipif(os.name != "nt", reason="Windows legacy-process detection")
@pytest.mark.parametrize("requested", [False, True])
@pytest.mark.parametrize("status", ["RUNNING", "FINISHED", "OPEN_POSITION_UNPRICED", "ERROR"])
def test_exited_legacy_session_recovers_without_overwriting(tmp_path, monkeypatch, requested, status):
    report_path = tmp_path / "paper_live_20261130_091500.json"
    report = {
        "mode": "PAPER_LIVE_DATA", "started_at": NOW.isoformat(),
        "status": status, "open_position": {"security_id": "123"},
        "closed_trades": [{"gross_pnl": -25}], "realized_gross_pnl": -25,
    }
    report_path.write_text(json.dumps(report), encoding="utf-8")
    original = report_path.read_bytes()
    monkeypatch.setattr(paper_live, "running_paper_processes", lambda: [])
    path, recovered = existing_session(
        tmp_path, NOW.date(), report_path if requested else None
    )
    assert path == report_path
    assert recovered == report
    assert report_path.read_bytes() == original


@pytest.mark.skipif(os.name != "nt", reason="Windows legacy-process detection")
def test_running_owned_session_and_ambiguous_inspection_are_blocked(tmp_path, monkeypatch):
    report_path = tmp_path / "paper_live_20261130_091500.json"
    report_path.write_text(json.dumps({
        "mode": "PAPER_LIVE_DATA", "started_at": NOW.isoformat(),
        "status": "RUNNING", "owner_pid": 123, "open_position": None,
    }), encoding="utf-8")
    monkeypatch.setattr(paper_live, "running_paper_processes", lambda: [123])
    with pytest.raises(RuntimeError, match="still active"):
        existing_session(tmp_path, NOW.date())
    def unknown():
        raise RuntimeError("Unable to verify all Python processes")
    monkeypatch.setattr(paper_live, "running_paper_processes", unknown)
    with pytest.raises(RuntimeError, match="Unable to verify"):
        existing_session(tmp_path, NOW.date())


@pytest.mark.skipif(os.name != "nt", reason="Windows legacy-process detection")
def test_active_runner_without_report_blocks_new_session(tmp_path, monkeypatch):
    monkeypatch.setattr(paper_live, "running_paper_processes", lambda: [123])
    with pytest.raises(RuntimeError, match="still active"):
        existing_session(tmp_path, NOW.date())


@pytest.mark.skipif(os.name != "nt", reason="Windows legacy-process detection")
def test_resume_requires_the_unique_same_day_report(tmp_path, monkeypatch):
    report_path = tmp_path / "paper_live_20261130_091500.json"
    report_path.write_text(json.dumps({
        "mode": "PAPER_LIVE_DATA", "started_at": NOW.isoformat(),
        "status": "FINISHED", "open_position": None,
    }), encoding="utf-8")
    monkeypatch.setattr(paper_live, "running_paper_processes", lambda: [])
    with pytest.raises(RuntimeError, match="unique current-day"):
        existing_session(tmp_path, NOW.date(), tmp_path / "other.json")
    assert existing_session(tmp_path, NOW.date(), report_path)[0] == report_path


@pytest.mark.skipif(os.name != "nt", reason="Windows legacy-process detection")
def test_process_probe_rejects_incomplete_or_failed_queries(monkeypatch):
    monkeypatch.setattr(paper_live.subprocess, "run", lambda *args, **kwargs: Mock(stdout="UNKNOWN\n"))
    with pytest.raises(RuntimeError, match="Unable to verify"):
        paper_live.running_paper_processes()
    def failure(*args, **kwargs):
        raise subprocess.TimeoutExpired("powershell", 20)
    monkeypatch.setattr(paper_live.subprocess, "run", failure)
    with pytest.raises(RuntimeError, match="recovery blocked"):
        paper_live.running_paper_processes()


def test_previous_day_unpriced_position_blocks_new_session(tmp_path):
    (tmp_path / "paper_live_previous.json").write_text(json.dumps({
        "mode": "PAPER_LIVE_DATA",
        "started_at": (NOW - timedelta(days=1)).isoformat(),
        "status": "OPEN_POSITION_UNPRICED",
        "open_position": {"security_id": "123"},
    }), encoding="utf-8")
    with pytest.raises(RuntimeError, match="unpriced open position"):
        existing_session(tmp_path, NOW.date())


def test_lock_prevents_a_second_process(tmp_path):
    code = (
        "from pathlib import Path; from paper_live import session_lock; "
        f"lock=session_lock(Path({str(tmp_path)!r})); "
        "lock.__enter__()"
    )
    with session_lock(tmp_path):
        result = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, timeout=20
        )
    assert result.returncode != 0
    assert "holds the lock" in result.stderr
    with session_lock(tmp_path):
        pass


@pytest.mark.skipif(os.name != "nt", reason="Windows process verification")
def test_restart_stops_verified_absolute_script_only(tmp_path):
    directory = tmp_path / "paper runner"
    directory.mkdir()
    script = directory / "paper_live.py"
    script.write_text("import sys\nsys.stdin.read()\n", encoding="utf-8")
    python = getattr(sys, "_base_executable", sys.executable)
    runner = subprocess.Popen([python, "-u", str(script)], stdin=subprocess.PIPE)
    try:
        paper_live.stop_paper_processes([runner.pid], script)
        assert runner.wait(timeout=10) != 0
    finally:
        runner.communicate(input=b"" if runner.poll() is None else None, timeout=20)

    unrelated = subprocess.Popen(
        [python, "-c", "import sys; sys.stdin.read()", str(script)], stdin=subprocess.PIPE,
    )
    try:
        with pytest.raises(RuntimeError, match="Cannot verify"):
            paper_live.stop_paper_processes([unrelated.pid], script)
        assert unrelated.poll() is None
    finally:
        unrelated.communicate(input=b"", timeout=20)
        assert unrelated.returncode == 0


def test_entry_is_blocked_after_session_deadline(tmp_path):
    bot = PaperLive(
        Mock(), pd.DataFrame(), "2", tmp_path / "report.json",
        entry_deadline=datetime.now(IST) - timedelta(seconds=1),
    )
    bot.maybe_enter({"close": 110, "ema_9": 100, "vwap": 105, "rsi": 70}, NOW)
    assert bot.position is None
    bot.client.expiry_list.assert_not_called()


def test_entry_is_blocked_if_quote_arrives_after_session_deadline(tmp_path, monkeypatch):
    deadline = datetime.now(IST)
    moments = iter([
        deadline - timedelta(seconds=1), deadline, deadline, deadline + timedelta(seconds=1),
    ])

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return next(moments)

    client = Mock()
    client.expiry_list.return_value = {"status": "success", "data": {"data": ["2099-12-29"]}}
    client.option_chain.return_value = {"status": "success", "data": {"data": {
        "last_price": 64000, "oc": {"64000": {"ce": {"security_id": 123}}},
    }}}
    master = pd.DataFrame([{
        "SEM_EXM_EXCH_ID": "NSE", "SEM_SEGMENT": "D",
        "SEM_INSTRUMENT_NAME": "OPTIDX", "SEM_SMST_SECURITY_ID": "123",
        "SEM_TRADING_SYMBOL": "BANKNIFTY-OPT", "SEM_LOT_UNITS": "30",
        "SEM_TICK_SIZE": "0.05", "SEM_EXPIRY_DATE": "2099-12-29",
        "SEM_STRIKE_PRICE": "64000", "SEM_OPTION_TYPE": "CE",
    }])
    bot = PaperLive(
        client, master, "2", tmp_path / "report.json",
        entry_deadline=deadline, index_security_id="25",
    )
    bot.quote = Mock(return_value=(100, 101, deadline))
    monkeypatch.setattr(paper_live, "datetime", FakeDatetime)
    bot.maybe_enter({"close": 110, "ema_9": 100, "vwap": 105, "rsi": 70}, NOW)
    assert bot.position is None


def test_startup_with_missing_shared_rate_state_sends_no_request(tmp_path, monkeypatch):
    import auth

    context = Mock()
    context.get_client_id.return_value = "client"
    context.get_access_token.return_value = "token"
    send = Mock()
    master = Mock()
    monkeypatch.setenv("DHAN_SHARED_LOCK_DIR", str(tmp_path / "missing_shared"))
    monkeypatch.setattr(paper_live, "REPORT_DIR", tmp_path)
    monkeypatch.setattr(paper_live, "running_paper_processes", lambda: [])
    monkeypatch.setattr(paper_live, "get_dhan_context", lambda: context)
    monkeypatch.setattr(paper_live, "token_rejected", lambda _: False)
    monkeypatch.setattr(paper_live, "load_master", master)
    monkeypatch.setattr(auth, "_unpaced_http_json", send)
    monkeypatch.setattr(paper_live.signal, "signal", lambda *_: None)
    monkeypatch.setattr(sys, "argv", ["paper_live.py"])

    with pytest.raises(RuntimeError, match="Missing Dhan shared rate state"):
        paper_live.main()

    send.assert_not_called()
    master.assert_not_called()
    assert not list(tmp_path.glob("paper_live_*.json"))


@pytest.mark.parametrize(
    "recovery", ["success", "missing_totp", "rejected", "transient", "terminal_rejected"]
)
def test_startup_recovers_rejected_token_or_exits_safely(
    tmp_path, monkeypatch, capsys, recovery
):
    from auth import DhanCredentials, ExpiredTokenError
    import auth

    clock = [NOW]

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    context = Mock()
    context.get_client_id.return_value = "client"
    context.get_access_token.return_value = "old-token"
    profile = Mock(side_effect=[
        ExpiredTokenError("rejected"),
        {"dhanClientId": "client"},
    ])
    fresh = DhanCredentials("client", "fresh-token")
    generate = Mock(return_value=fresh)
    if recovery == "missing_totp":
        generate.side_effect = auth.NonRetryableAuthError("PIN required")
    elif recovery in {"rejected", "terminal_rejected"}:
        generate.side_effect = ExpiredTokenError("fresh token rejected")
    elif recovery == "transient":
        generate.side_effect = [paper_live.TransientAuthError("temporary"), fresh]
        profile.side_effect = [
            ExpiredTokenError("rejected"),
            {"dhanClientId": "client"},
        ]
    bot = Mock(position=None, report={})
    client_factory = Mock()
    master = Mock(return_value=None)

    def sleep(seconds):
        clock[0] += timedelta(seconds=seconds)

    monkeypatch.setenv("DHAN_PIN", "" if recovery == "missing_totp" else "123456")
    monkeypatch.setenv("DHAN_TOTP_CODE", "")
    monkeypatch.setenv("DHAN_TOTP_SECRET", "test-secret")
    monkeypatch.setattr(paper_live, "datetime", FakeDatetime)
    monkeypatch.setattr(paper_live, "REPORT_DIR", tmp_path)
    monkeypatch.setattr(paper_live, "running_paper_processes", lambda: [])
    monkeypatch.setattr(paper_live, "get_dhan_context", lambda: context)
    monkeypatch.setattr(paper_live, "verify_profile", profile)
    monkeypatch.setattr(auth, "generate_fresh_token", generate)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: recovery == "terminal_rejected")
    prompts = Mock(side_effect=AssertionError("Paper startup must not prompt for credentials"))
    monkeypatch.setattr(auth.getpass, "getpass", prompts)
    monkeypatch.setattr(paper_live, "load_master", master)
    monkeypatch.setattr(paper_live, "select_future", lambda *_: "2")
    monkeypatch.setattr(paper_live, "select_index", lambda *_: "25")
    monkeypatch.setattr(paper_live, "dhanhq", client_factory)
    monkeypatch.setattr(paper_live, "PaperMarketDataHTTP", Mock())
    monkeypatch.setattr(paper_live, "PaperLive", Mock(return_value=bot))
    monkeypatch.setattr(paper_live.time, "sleep", sleep)
    monkeypatch.setattr(paper_live.signal, "signal", lambda *_: None)
    monkeypatch.setattr(sys, "argv", ["paper_live.py", "--duration-minutes", "1"])

    if recovery in {"missing_totp", "rejected", "terminal_rejected"}:
        with pytest.raises(SystemExit, match=r"python auth.py --totp"):
            paper_live.main()
        master.assert_not_called()
        client_factory.assert_not_called()
        assert generate.call_count == (0 if recovery == "missing_totp" else 1)
    else:
        paper_live.main()
        assert generate.call_count == (2 if recovery == "transient" else 1)
        assert generate.call_args.kwargs == {"client_id": "client"}
        used_context = client_factory.call_args.args[0]
        assert used_context.get_client_id() == "client"
        assert used_context.get_access_token() == "fresh-token"
        assert profile.call_args.args == ("client", "fresh-token")
        bot.client.place_order.assert_not_called()
    output = capsys.readouterr().out
    assert "old-token" not in output
    assert "fresh-token" not in output
    prompts.assert_not_called()


@pytest.mark.parametrize("exhausted", [False, True])
def test_startup_retries_partial_master_stream(tmp_path, monkeypatch, capsys, exhausted):
    clock = [NOW]

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    context = Mock()
    context.get_client_id.return_value = "client"
    context.get_access_token.return_value = "token"
    error = requests.exceptions.ChunkedEncodingError("partial response")
    master = Mock(side_effect=error if exhausted else [error, None])
    bot = Mock(position=None, report={})
    monkeypatch.setattr(paper_live, "datetime", FakeDatetime)
    monkeypatch.setattr(paper_live, "REPORT_DIR", tmp_path)
    monkeypatch.setattr(paper_live, "running_paper_processes", lambda: [])
    monkeypatch.setattr(paper_live, "get_dhan_context", lambda: context)
    monkeypatch.setattr(paper_live, "token_rejected", lambda _: False)
    monkeypatch.setattr(paper_live, "verify_profile", lambda *_: {"dhanClientId": "client"})
    monkeypatch.setattr(paper_live, "load_master", master)
    monkeypatch.setattr(paper_live, "select_index", lambda *_: "25")
    monkeypatch.setattr(paper_live, "select_future", lambda *_: "2")
    monkeypatch.setattr(paper_live, "dhanhq", lambda _: Mock())
    monkeypatch.setattr(paper_live, "PaperMarketDataHTTP", Mock())
    monkeypatch.setattr(paper_live, "PaperLive", Mock(return_value=bot))
    monkeypatch.setattr(paper_live.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + timedelta(seconds=seconds)))
    monkeypatch.setattr(paper_live.signal, "signal", lambda *_: None)
    monkeypatch.setattr(sys, "argv", ["paper_live.py", "--duration-minutes", "2"])

    if exhausted:
        with pytest.raises(SystemExit, match="instrument_master.*4 attempts"):
            paper_live.main()
        assert master.call_count == 4
    else:
        paper_live.main()
        assert master.call_count == 2
    output = capsys.readouterr().out
    assert f"index={paper_live.INDEX_SYMBOL} endpoint=instrument_master" in output
    assert "reason=ChunkedEncodingError" in output
    bot.client.place_order.assert_not_called()


@pytest.mark.parametrize("failure", [
    requests.exceptions.ChunkedEncodingError("partial response"),
    paper_live.IncompleteRead(b"partial"),
    paper_live.ProtocolError("partial response"),
    ValueError("Historical candles do not start at market open"),
])
@pytest.mark.parametrize("exhausted", [False, True])
def test_startup_history_retries_or_exits_nonzero(
    tmp_path, monkeypatch, capsys, failure, exhausted
):
    clock = [NOW]
    monkeypatch.setattr(paper_live, "running_paper_processes", lambda: [])

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    context = Mock()
    context.get_client_id.return_value = "client"
    context.get_access_token.return_value = "token"
    bot = Mock(position=None, report={})
    bot.warmup_candles.side_effect = failure if exhausted else [failure, None]
    monkeypatch.setattr(paper_live, "datetime", FakeDatetime)
    monkeypatch.setattr(paper_live, "INDEX_SYMBOL", "NIFTY")
    monkeypatch.setattr(paper_live, "REPORT_DIR", tmp_path)
    monkeypatch.setattr(paper_live, "get_dhan_context", lambda: context)
    monkeypatch.setattr(paper_live, "token_rejected", lambda _: False)
    monkeypatch.setattr(paper_live, "verify_profile", lambda *_: {"dhanClientId": "client"})
    monkeypatch.setattr(paper_live, "load_master", lambda: None)
    monkeypatch.setattr(paper_live, "select_index", lambda *_: "25")
    monkeypatch.setattr(paper_live, "select_future", lambda *_: "2")
    monkeypatch.setattr(paper_live, "dhanhq", lambda _: Mock())
    monkeypatch.setattr(paper_live, "PaperMarketDataHTTP", Mock())
    monkeypatch.setattr(paper_live, "PaperLive", Mock(return_value=bot))
    monkeypatch.setattr(paper_live.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + timedelta(seconds=seconds)))
    monkeypatch.setattr(paper_live.signal, "signal", lambda *_: None)
    monkeypatch.setattr(sys, "argv", ["paper_live.py", "--duration-minutes", "2"])

    if exhausted:
        with pytest.raises(RuntimeError, match=r"charts/intraday.*4 attempts"):
            paper_live.main()
        assert bot.report["status"] == "ERROR"
        bot.candles.assert_not_called()
    else:
        paper_live.main()
        assert bot.report["status"] == "FINISHED"
        bot.candles.assert_called()
    assert bot.warmup_candles.call_count == (4 if exhausted else 2)
    assert f"index={paper_live.INDEX_SYMBOL} endpoint=/v2/charts/intraday" in capsys.readouterr().out
    bot.client.place_order.assert_not_called()


def test_startup_warmup_rejects_empty_live_history(tmp_path):
    bot = PaperLive(Mock(), pd.DataFrame(), "2", tmp_path / "report.json")
    bot.request_data = Mock(return_value={key: [] for key in (
        "timestamp", "open", "high", "low", "close", "volume",
    )})
    with pytest.raises(ValueError, match="No completed session candles"):
        bot.warmup_candles()
    bot.client.place_order.assert_not_called()


def test_startup_does_not_report_ready_after_deadline(monkeypatch, capsys):
    clock = [NOW]
    deadline = NOW + timedelta(minutes=1)

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    bot = Mock()
    bot.warmup_candles.side_effect = lambda: clock.__setitem__(0, deadline)
    monkeypatch.setattr(paper_live, "datetime", FakeDatetime)
    with pytest.raises(RuntimeError, match="stopped before data became available"):
        paper_live.startup_history_warmup(bot, deadline, lambda: False)
    assert "STARTUP_READY" not in capsys.readouterr().out


def test_startup_history_aborts_on_permanent_http_rejection(monkeypatch, capsys):
    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    response = requests.Response()
    response.status_code = 403
    bot = Mock()
    bot.warmup_candles.side_effect = requests.HTTPError("forbidden", response=response)
    monkeypatch.setattr(paper_live, "datetime", FakeDatetime)
    monkeypatch.setattr(paper_live.time, "sleep", Mock())
    with pytest.raises(RuntimeError, match="HTTP 403"):
        paper_live.startup_history_warmup(bot, NOW + timedelta(minutes=1), lambda: False)
    bot.warmup_candles.assert_called_once()
    paper_live.time.sleep.assert_not_called()
    assert "STARTUP_ABORT" in capsys.readouterr().out


def test_startup_failure_exits_nonzero_without_aborting_other_process():
    code = """
import sys
from datetime import datetime, timedelta
from unittest.mock import Mock
import paper_live as p
class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 16, 10, 0, tzinfo=p.IST)
p.datetime = Clock
p.INDEX_SYMBOL = sys.argv[1]
p.time.sleep = lambda seconds: None
bot = Mock()
if sys.argv[2] == "fail":
    bot.warmup_candles.side_effect = p.IncompleteRead(b"partial")
p.startup_history_warmup(bot, Clock.now() + timedelta(minutes=1), lambda: False)
"""
    env = os.environ.copy()
    env.update(TRADING_MODE="PAPER", LIVE_TRADING_MODE="false", ALLOW_LIVE_ORDERS="false")
    failing = subprocess.Popen(
        [sys.executable, "-c", code, "NIFTY", "fail"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
    )
    healthy = subprocess.Popen(
        [sys.executable, "-c", code, "NIFTY", "ok"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
    )
    failed_out, _ = failing.communicate(timeout=60)
    healthy_out, _ = healthy.communicate(timeout=60)
    assert failing.returncode != 0
    assert "index=NIFTY endpoint=/v2/charts/intraday attempt=4/4 reason=IncompleteRead" in failed_out
    assert healthy.returncode == 0
    assert "STARTUP_READY index=NIFTY" in healthy_out


def test_sdk_transport_failure_remains_transient():
    with pytest.raises(paper_live.DhanTransientDataError):
        paper_live.response_data({
            "status": "failure", "remarks": "Dhan transport unavailable after 3 attempts",
        })


def test_preopen_waits_and_retries_transient_startup_failures(tmp_path, monkeypatch):
    clock = [NOW.replace(hour=9, minute=14, second=55)]
    calls = []

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    class FakeContext:
        def get_client_id(self):
            return "client"

        def get_access_token(self):
            return "token"

    class FakeBot:
        def __init__(self, *args, **kwargs):
            self.position = None
            self.report = {}

        def start_vix_observer(self):
            calls.append(("vix_start", clock[0]))

        def stop_vix_observer(self):
            calls.append(("vix_stop", clock[0]))

        def start_pcr_observer(self):
            pass

        def stop_pcr_observer(self):
            pass

        def maybe_exit(self):
            pass

        def candles(self, now):
            calls.append(("candle", now))

        def warmup_candles(self):
            calls.append(("warmup", clock[0]))

        def persist(self):
            pass

    def profile(*args):
        calls.append(("profile", clock[0]))
        if sum(name == "profile" for name, _ in calls) == 1:
            raise paper_live.TransientAuthError("temporary")
        return {"dhanClientId": "client"}

    def sleep(seconds):
        clock[0] += timedelta(seconds=seconds)

    monkeypatch.setattr(paper_live, "datetime", FakeDatetime)
    monkeypatch.setattr(paper_live, "REPORT_DIR", tmp_path)
    monkeypatch.setattr(paper_live, "running_paper_processes", lambda: [])
    monkeypatch.setattr(paper_live, "TRADING_END_TIME", "15:30")
    monkeypatch.setattr(paper_live, "get_dhan_context", FakeContext)
    monkeypatch.setattr(paper_live, "verify_profile", profile)
    monkeypatch.setattr(paper_live, "load_master", lambda: None)
    monkeypatch.setattr(paper_live, "select_index", lambda *_: "25")
    monkeypatch.setattr(paper_live, "select_future", lambda *_: "2")
    monkeypatch.setattr(paper_live, "dhanhq", lambda context: Mock())
    monkeypatch.setattr(paper_live, "PaperLive", FakeBot)
    monkeypatch.setattr(paper_live.time, "sleep", sleep)
    monkeypatch.setattr(paper_live.signal, "signal", lambda *_: None)
    monkeypatch.setattr(sys, "argv", ["paper_live.py", "--duration-minutes", "2"])
    paper_live.main()
    assert [name for name, _ in calls].count("profile") == 2
    assert all(when.time() >= NOW.replace(hour=9, minute=15).time() for _, when in calls)
    assert next(when for name, when in calls if name == "warmup").time() >= clock_time(9, 16)
    assert any(name == "candle" for name, _ in calls)


@pytest.mark.skipif(os.name != "nt", reason="Windows batch launcher")
@pytest.mark.parametrize("launcher", ["run_trader.bat", "run_trader_NIFTY.bat"])
def test_batch_option_six_launches_paper_live_and_preserves_exit_code(tmp_path, launcher):
    for name in ("run_trader.bat", "run_trader_NIFTY.bat"):
        shutil.copyfile(Path(__file__).parents[1] / name, tmp_path / name)
    (tmp_path / "py.cmd").write_text(
        "@echo off\r\necho ARGS: %*\r\nexit /b 7\r\n", encoding="ascii"
    )
    env = os.environ.copy()
    env["PATH"] = str(tmp_path) + os.pathsep + env["PATH"]
    result = subprocess.run(
        [os.environ["COMSPEC"], "/d", "/c", launcher],
        cwd=tmp_path, env=env, input="6\n\n", capture_output=True,
        text=True, timeout=20,
    )
    assert f'ARGS: -3.13 -u "{tmp_path}\\paper_live.py"' in result.stdout
    assert result.returncode == 7


@pytest.mark.skipif(os.name != "nt", reason="Windows batch launcher")
def test_status_batch_detects_only_its_workspace_runner(tmp_path):
    shutil.copyfile(Path(__file__).parents[1] / "paper_status.bat", tmp_path / "paper_status.bat")
    script = tmp_path / "paper_live.py"
    script.write_text("import sys\nsys.stdin.read()\n", encoding="utf-8")
    python = getattr(sys, "_base_executable", sys.executable)
    runner = subprocess.Popen([python, "-u", str(script)], stdin=subprocess.PIPE)
    try:
        result = subprocess.run(
            [os.environ["COMSPEC"], "/d", "/c", "paper_status.bat"],
            cwd=tmp_path, input="\n", capture_output=True, text=True, timeout=20,
        )
        assert result.returncode == 0
        assert "Running" in result.stdout
        assert str(runner.pid) in result.stdout
    finally:
        runner.communicate(input=b"", timeout=20)
    assert runner.returncode == 0
    result = subprocess.run(
        [os.environ["COMSPEC"], "/d", "/c", "paper_status.bat"],
        cwd=tmp_path, input="\n", capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0
    assert "Running " not in result.stdout
    assert "NotRunning" in result.stdout or "UNKNOWN" in result.stdout


@pytest.mark.skipif(os.name != "nt", reason="Windows batch launcher")
@pytest.mark.parametrize(("confirmation", "expected"), [("RESTART", True), ("no", False)])
def test_batch_restart_requires_confirmation(tmp_path, confirmation, expected):
    shutil.copyfile(Path(__file__).parents[1] / "run_trader.bat", tmp_path / "run_trader.bat")
    shutil.copyfile(
        Path(__file__).parents[1] / "run_trader_NIFTY.bat", tmp_path / "run_trader_NIFTY.bat"
    )
    (tmp_path / "py.cmd").write_text(
        "@echo off\r\necho ARGS: %*\r\nexit /b 7\r\n", encoding="ascii"
    )
    env = os.environ.copy()
    env["PATH"] = str(tmp_path) + os.pathsep + env["PATH"]
    process = subprocess.Popen(
        [os.environ["COMSPEC"], "/d", "/c", "run_trader.bat"],
        cwd=tmp_path, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True,
    )
    process.stdin.write("7\n")
    process.stdin.flush()
    output = ""
    while not output.endswith("Type RESTART to continue: "):
        char = process.stdout.read(1)
        assert char, output
        output += char
    process.stdin.write(f"{confirmation}\n")
    process.stdin.flush()
    process.stdin.close()
    output += process.stdout.read()
    assert ("--restart" in output.split("ARGS:")[-1]) is expected
    assert process.wait(timeout=20) == (7 if expected else 0)


def test_balance_guard_allows_only_nifty_below_minimum():
    allow = paper_live.balance_allows_index
    assert allow("NIFTY", 50_000, 200_000)
    assert allow("NIFTY", None, 200_000)
    for symbol in ("NIFTY BANK", "BANKNIFTY", "SENSEX"):
        assert not allow(symbol, 199_999.99, 200_000)
        assert not allow(symbol, None, 200_000)
        assert allow(symbol, 200_000, 200_000)
        assert allow(symbol, 0, 0)


def test_balance_guard_blocks_entry_and_fails_closed(monkeypatch):
    bot = object.__new__(paper_live.PaperLive)
    bot.client = Mock()
    bot.request_data = lambda kind, method, *a, **k: {"availabelBalance": 150000.0}
    monkeypatch.setattr(paper_live, "PAPER_LIVE_MIN_BALANCE_ALL_INDEXES", 200000)
    monkeypatch.setattr(paper_live, "INDEX_SYMBOL", "SENSEX")
    assert bot.balance_blocks_entry() is True
    bot2 = object.__new__(paper_live.PaperLive)
    bot2.client = Mock()
    bot2.request_data = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down"))
    assert bot2.balance_blocks_entry() is True
    bot3 = object.__new__(paper_live.PaperLive)
    bot3.client = Mock()
    bot3.request_data = lambda kind, method, *a, **k: {"availabelBalance": 250000.0}
    assert bot3.balance_blocks_entry() is False
    monkeypatch.setattr(paper_live, "INDEX_SYMBOL", "NIFTY")
    bot4 = object.__new__(paper_live.PaperLive)
    assert bot4.balance_blocks_entry() is False

def _gate_bot(trades=()):
    bot = object.__new__(paper_live.PaperLive)
    bot.client = Mock()
    bot.position = None
    bot.entry_deadline = None
    bot._expiries = None
    bot.index_security_id = "13"
    bot.report = {"realized_gross_pnl": 0.0, "closed_trades": list(trades)}
    bot.weekly_entry_cutoff_blocks_entry = lambda now: False
    bot.entry_window_open = lambda now: True
    bot.balance_blocks_entry = lambda: False
    bot.loss_cooldown_blocks_entry = lambda now: False
    bot.daily_trade_limit_reached = lambda now: False
    bot.record_regime_evaluation = lambda *args, **kwargs: {"regime_decision": "ALLOW"}
    return bot


def test_trend_separation_bps_measures_ema_vwap_gap():
    assert paper_live.trend_separation_bps({"ema_9": 25550.0, "vwap": 25500.0}) == pytest.approx(
        50 / 25500 * 10_000
    )
    assert paper_live.trend_separation_bps({"ema_9": 1.0, "vwap": 0.0}) == 0.0


def test_chop_filter_blocks_entry_before_any_api_call(monkeypatch, caplog):
    monkeypatch.setattr(paper_live, "PAPER_LIVE_MIN_TREND_SEPARATION_BPS", 50.0)
    indicators = {"close": 25600.0, "ema_9": 25590.0, "vwap": 25585.0, "rsi": 65.0}
    bot = _gate_bot()
    with caplog.at_level("INFO"):
        bot.maybe_enter(indicators, datetime.now(paper_live.IST), None)
    assert "reason=CHOP_EMA_VWAP_TOO_CLOSE" in caplog.text
    assert bot.client.method_calls == []


def test_chop_filter_disabled_by_default_value(monkeypatch, caplog):
    monkeypatch.setattr(paper_live, "PAPER_LIVE_MIN_TREND_SEPARATION_BPS", 0)
    indicators = {"close": 25600.0, "ema_9": 25590.0, "vwap": 25585.0, "rsi": 65.0}
    bot = _gate_bot()
    bot.request_data = Mock(side_effect=RuntimeError("stop here"))
    with caplog.at_level("INFO"), pytest.raises(RuntimeError, match="stop here"):
        bot.maybe_enter(indicators, datetime.now(paper_live.IST), None)
    assert "CHOP_EMA_VWAP_TOO_CLOSE" not in caplog.text


def test_consecutive_loss_kill_switch_is_isolated_per_bot_report(monkeypatch):
    monkeypatch.setattr(paper_live, "PAPER_LIVE_MAX_CONSECUTIVE_LOSSES", 2)
    loss = {"gross_pnl": -100.0}
    win = {"gross_pnl": 50.0}
    halted = _gate_bot([win, loss, loss])
    active = _gate_bot([loss, win, loss])
    assert halted.loss_limit_reached() is True
    assert active.loss_limit_reached() is False
    monkeypatch.setattr(paper_live, "PAPER_LIVE_MAX_CONSECUTIVE_LOSSES", 0)
    assert halted.loss_limit_reached() is False