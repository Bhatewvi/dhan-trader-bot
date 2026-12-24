import json
import logging
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

import paper_live
from paper_live import IST
import tests.test_paper_live as base_tests
from tests.test_paper_live import LONG_SIGNAL, make_entry_bot
from vix_regime import (
    MarketRegimeGuard,
    VixObserver,
    completed_five_minute_bars,
    extract_vix_quote,
    resolve_india_vix_security_id,
    structure_regime_metrics,
)


def snapshot(value, *, opening=None, change=0.0, status="FRESH", age=0.0):
    return {
        "vix_value": value,
        "vix_open": opening if opening is not None else value,
        "vix_intraday_pct_change": change,
        "vix_age_s": age,
        "vix_status": status,
    }


@pytest.fixture
def entry_clock(monkeypatch):
    fixed_now = datetime(2026, 12, 23, 9, 32, tzinfo=IST)

    class SessionDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now.astimezone(tz) if tz is not None else fixed_now.replace(tzinfo=None)

    monkeypatch.setattr(paper_live, "datetime", SessionDatetime)
    monkeypatch.setattr(base_tests, "datetime", SessionDatetime)
    return fixed_now


@pytest.mark.parametrize(
    ("value", "expected_regime", "expected_decision"),
    [
        (11.49, "DEAD_CHOP", "WOULD_BLOCK:VIX_TOO_LOW_DEAD_CHOP"),
        (12.0, "NORMAL", "ALLOW"),
        (18.0, "NORMAL", "ALLOW"),
        (18.01, "ELEVATED", "ALLOW"),
        (22.0, "ELEVATED", "ALLOW"),
        (22.01, "STRESS", "WOULD_BLOCK:VIX_TOO_HIGH_STRESS"),
    ],
)
def test_vix_bands_are_log_only_by_default(value, expected_regime, expected_decision):
    guard = MarketRegimeGuard()

    result = guard.evaluate(snapshot(value))

    assert result["vix_regime"] == expected_regime
    assert result["regime_decision"] == expected_decision


def test_intraday_vix_spike_boundary_and_enforced_block():
    guard = MarketRegimeGuard(vix_filter_enabled=True)

    result = guard.evaluate(snapshot(11.5, opening=10, change=15.0))

    assert "VIX_INTRADAY_SPIKE" in result["regime_reasons"]
    assert result["regime_decision"] == "BLOCK:VIX_INTRADAY_SPIKE"


@pytest.mark.parametrize(
    ("status", "age", "reason"),
    [
        ("FRESH", 181, "VIX_DATA_STALE"),
        ("STALE", 1, "VIX_DATA_STALE"),
        ("ERROR", 1, "VIX_DATA_ERROR"),
        ("DISABLED", 1, "VIX_DATA_DISABLED"),
    ],
)
def test_missing_or_stale_vix_fails_closed_only_for_new_entries(status, age, reason):
    guard = MarketRegimeGuard(vix_filter_enabled=True)

    result = guard.evaluate(snapshot(None, status=status, age=age))

    assert result["vix_value"] is None
    assert result["regime_decision"] == f"BLOCK:{reason}"


def test_vix_observer_does_not_invent_values_and_marks_stale(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("vix_regime.time.monotonic", lambda: clock[0])
    observer = VixObserver(lambda: (12.0, 11.0), stale_after_seconds=180)

    observer.poll_once()
    assert observer.snapshot()["vix_value"] == 12.0
    assert observer.snapshot()["vix_intraday_pct_change"] == pytest.approx(
        100 / 11
    )
    clock[0] += 181
    stale = observer.snapshot()
    assert stale["vix_status"] == "STALE"
    assert stale["vix_value"] == 12.0

    failed = VixObserver(
        lambda: (_ for _ in ()).throw(RuntimeError("quote unavailable"))
    )
    failed.poll_once()
    result = failed.snapshot()
    assert result["vix_value"] is None
    assert result["vix_open"] is None
    assert result["vix_status"] == "ERROR"


def test_vix_quote_and_security_resolution_are_strict():
    master = pd.DataFrame([{
        "SEM_SEGMENT": "I",
        "SEM_INSTRUMENT_NAME": "INDEX",
        "SEM_SMST_SECURITY_ID": "999",
        "SEM_TRADING_SYMBOL": "INDIAVIX",
        "SEM_CUSTOM_SYMBOL": "INDIA VIX",
    }])
    assert resolve_india_vix_security_id(master) == "999"
    assert extract_vix_quote({
        "data": {"IDX_I": {"999": {"last_price": 13.2, "ohlc": {"open": 12.0}}}}
    }, "999") == (13.2, 12.0)
    with pytest.raises(ValueError, match="missing required fields"):
        extract_vix_quote({"data": {"IDX_I": {"999": {"last_price": 13.2}}}}, "999")
    with pytest.raises(RuntimeError, match="missing or ambiguous"):
        resolve_india_vix_security_id(pd.concat([master, master], ignore_index=True))


def test_paper_live_vix_fetch_parses_standard_dhan_quote_response(monkeypatch):
    response = {
        "status": "success",
        "data": {
            "status": "success",
            "data": {"IDX_I": {
                "999": {"last_price": 13.2, "ohlc": {"open": 12.0}},
            }},
        },
    }
    observer_client = SimpleNamespace(
        dhan_http=SimpleNamespace(session=Mock()),
        quote_data=Mock(return_value=response),
    )
    observer_http = SimpleNamespace(session=Mock())
    monkeypatch.setattr(paper_live, "DhanContext", lambda *_: object())
    monkeypatch.setattr(paper_live, "dhanhq", lambda _: observer_client)
    monkeypatch.setattr(paper_live, "PaperMarketDataHTTP", lambda *_: observer_http)
    bot = object.__new__(paper_live.PaperLive)
    bot.client = SimpleNamespace(dhan_http=SimpleNamespace(
        client_id="client", access_token="token",
    ))
    bot._vix_security_id = "999"

    assert bot._fetch_vix_quote() == (13.2, 12.0)
    observer_client.quote_data.assert_called_once_with({"IDX_I": [999]})
    observer_http.session.close.assert_called_once()


def test_five_minute_compression_and_extension_metrics():
    index = pd.date_range("2026-12-01 09:15", periods=200, freq="min", tz=IST)
    close = [100 + (i % 7) * 1.5 for i in range(100)]
    close.extend([110.0] * 100)
    frame = pd.DataFrame({
        "Open": close,
        "High": [value + 0.01 for value in close],
        "Low": [value - 0.01 for value in close],
        "Close": close,
        "Volume": [1] * len(close),
    }, index=index)

    bars = completed_five_minute_bars(frame)
    metrics = structure_regime_metrics(
        frame, {"close": 111, "ema_9": 110, "vwap": 110}
    )

    assert len(bars) == 40
    assert metrics["structure_status"] == "READY"
    assert "ATR_TOO_LOW" in metrics["structure_reasons"]
    assert "BB_WIDTH_TOO_NARROW" in metrics["structure_reasons"]
    assert "OVEREXTENDED_ENTRY" in metrics["structure_reasons"]
    assert metrics["overextended"] is True
    log_only = MarketRegimeGuard().evaluate(snapshot(14), metrics)
    assert log_only["regime_decision"].startswith("WOULD_BLOCK:")
    enforced = MarketRegimeGuard(regime_filter_enabled=True).evaluate(
        snapshot(14), metrics, is_expiry_day=True
    )
    assert enforced["regime_decision"] == "BLOCK:ATR_TOO_LOW"
    assert "IS_EXPIRY_DAY" in enforced["market_condition_tags"]


def test_disabled_vix_filter_logs_would_block_but_preserves_paper_entry(
    tmp_path, monkeypatch, caplog, entry_clock
):
    monkeypatch.setattr(paper_live, "VIX_FILTER_ENABLED", False)
    bot = make_entry_bot(tmp_path)
    monkeypatch.setattr(
        bot._vix_observer,
        "snapshot",
        lambda: snapshot(10.0),
    )

    with caplog.at_level(logging.INFO, logger="scalping_bot"):
        bot.maybe_enter(LONG_SIGNAL, entry_clock)

    assert bot.position is not None
    assert bot.position["market_regime"]["regime_decision"] == (
        "WOULD_BLOCK:VIX_TOO_LOW_DEAD_CHOP"
    )
    assert "PAPER_REGIME_EVAL" in caplog.text
    saved = json.loads(bot.report_path.read_text(encoding="utf-8"))
    assert saved["market_regime"]["vix_value"] == 10.0
    assert saved["closed_trades"] == []


def test_vix_filter_blocks_entry_before_option_chain_but_never_exit(
    tmp_path, monkeypatch, entry_clock
):
    monkeypatch.setattr(paper_live, "VIX_FILTER_ENABLED", True)
    bot = make_entry_bot(tmp_path)
    monkeypatch.setattr(
        bot._vix_observer,
        "snapshot",
        lambda: snapshot(10.0),
    )
    bot.maybe_enter(LONG_SIGNAL, entry_clock)
    assert bot.position is None
    bot.client.expiry_list.assert_not_called()
    assert bot.report["market_regime"]["regime_decision"] == (
        "BLOCK:VIX_TOO_LOW_DEAD_CHOP"
    )

    monkeypatch.setattr(paper_live, "VIX_FILTER_ENABLED", False)
    open_bot = make_entry_bot(tmp_path / "exit")
    open_bot.maybe_enter(LONG_SIGNAL, entry_clock)
    assert open_bot.position is not None
    open_bot._regime_guard.vix_filter_enabled = True
    monkeypatch.setattr(
        open_bot._vix_observer,
        "snapshot",
        lambda: snapshot(None, status="STALE", age=181),
    )
    open_bot.maybe_exit("STOP_LOSS")
    assert open_bot.position is None
    assert open_bot.report["closed_trades"][-1]["exit_reason"] == "STOP_LOSS"
