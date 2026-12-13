"""Deterministic mathematical/adapter fixtures, never a runtime market feed."""

import json
import math
from datetime import datetime, time, timedelta
from unittest.mock import Mock

import pandas as pd
import pytest

import bb_paper as bb


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setenv("PAPER_BB_HISTORICAL_WARMUP", "false")
    monkeypatch.setenv("PAPER_BB_SHARED_RISK_ENABLED", "false")
    value = [datetime(2026, 12, 11, 14, 0, tzinfo=bb.paper.IST)]

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return value[0].astimezone(tz) if tz else value[0].replace(tzinfo=None)

    monkeypatch.setattr(bb, "datetime", FrozenDatetime)
    for name, setting in {
        "TRADING_MODE": "PAPER", "PAPER_TRADING": True, "LIVE_TRADING_MODE": False,
        "ALLOW_LIVE_ORDERS": False, "LIVE_FEED_VALIDATED": False,
        "LIVE_ORDER_GUARD_VALIDATED": False, "TRADING_END_TIME": "15:00",
        "NUM_LOTS": 1, "STOP_LOSS_POINTS": 20.0, "TARGET_POINTS": 40.0,
        "MAX_DAILY_LOSS": 5000.0, "PAPER_LIVE_LOSS_COOLDOWN_SECONDS": 0,
        "PAPER_LIVE_MAX_CONSECUTIVE_LOSSES": 0, "PAPER_LIVE_STOP_COOLDOWN_SECONDS": 0,
        "MAX_POSITION_HOLD_MINUTES": 20, "PAPER_LIVE_PROMISING_HOLD_MAX_SECONDS": 2400,
    }.items():
        monkeypatch.setattr(bb.config, name, setting)
    monkeypatch.setattr(bb.config, "PAPER_LIVE_MAX_TRADES_PER_DAY", 0, raising=False)
    monkeypatch.setattr(bb.paper, "PAPER_LIVE_ENTRY_START_TIME", None)
    monkeypatch.setattr(bb.paper, "PAPER_LIVE_ENTRY_END_TIME", None)
    monkeypatch.setattr(bb.paper, "TRADING_END_TIME", "15:00")
    monkeypatch.setattr(bb.paper, "PAPER_LIVE_TRADING_WINDOWS", ((time(9, 25), time(14, 20)),))
    return value


def minutes(count=250):
    start = datetime(2026, 12, 11, 9, 15, tzinfo=bb.paper.IST)
    closes = [100 + math.sin(i / 10) for i in range(count)]
    return {
        "timestamp": [int((start + timedelta(minutes=i)).timestamp()) for i in range(count)],
        "open": closes, "high": [x + 1 for x in closes], "low": [x - 1 for x in closes],
        "close": closes, "volume": [0] * count,
    }, start + timedelta(minutes=count)


def bar(now, close=110):
    return pd.DataFrame(
        [{"Close": close, "middle": 100.0, "upper": 105.0, "lower": 95.0, "ma50": 100.0,
          "bar_source": "LIVE_STREAM"}],
        index=pd.DatetimeIndex([now - timedelta(minutes=5)]),
    )


@pytest.fixture
def broker():
    adapter = Mock()
    adapter.contract.side_effect = lambda side, now: {
        "security_id": "123", "expiry": "2026-12-29", "strike": 100.0, "side": side,
        "quantity": 30, "lot_size": 30, "max_spread_bps": 0,
    }
    adapter.quote.return_value = (100.0, {"best_bid": 99.0, "best_ask": 100.0})
    return adapter


def test_aggregation_population_bands_and_completed_only():
    payload, now = minutes(252)
    frame = bb.five_minute_bars(payload, now)
    assert len(frame) == 50
    expected = pd.Series(payload["close"][4:250:5])
    assert frame.iloc[-1]["middle"] == pytest.approx(expected.tail(20).mean())
    assert frame.iloc[-1]["upper"] == pytest.approx(
        expected.tail(20).mean() + 2 * expected.tail(20).std(ddof=0)
    )
    assert frame.iloc[-1]["ma50"] == pytest.approx(expected.mean())
    assert frame.index[-1] + timedelta(minutes=5) <= now


@pytest.mark.parametrize("fault", ["gap", "duplicate", "stale", "nonfinite", "misaligned"])
def test_bad_minutes_fail_closed(fault):
    payload, now = minutes()
    if fault == "gap":
        for values in payload.values():
            del values[100]
    elif fault == "duplicate":
        payload["timestamp"][100] = payload["timestamp"][99]
    elif fault == "stale":
        now += timedelta(minutes=3)
    elif fault == "misaligned":
        payload["timestamp"] = [value + 1 for value in payload["timestamp"]]
        now += timedelta(seconds=1)
    else:
        payload["close"][100] = float("nan")
    with pytest.raises(ValueError):
        bb.five_minute_bars(payload, now)


@pytest.mark.parametrize(("setup", "close", "side"), [
    ("reversal", 110, "pe"), ("reversal", 90, "ce"),
    ("breakout", 110, "ce"), ("breakout", 90, "pe"),
])
def test_signals_and_directional_ma_exits(setup, close, side, clock):
    row = bar(clock[0], close).iloc[-1]
    assert bb.entry_signal(setup, row) == side
    assert not bb.ma_exit(setup, side, row)
    row["Close"] = 100
    assert not bb.ma_exit(setup, side, row)
    row["Close"] = 90 if close == 110 else 110
    assert bb.ma_exit(setup, side, row)


def test_warmup_and_band_equality_are_not_signals(clock):
    row = bar(clock[0], 105).iloc[-1]
    assert bb.entry_signal("breakout", row) is None
    row["Close"] = 110
    row["ma50"] = float("nan")
    assert bb.entry_signal("breakout", row) is None
    assert bb.entry_signal("reversal", row) == "pe"


def test_single_position_ma_exit_restart_and_next_bar(tmp_path, clock, broker, capsys):
    path = tmp_path / "ledger.json"
    ledger = bb.Ledger(path, clock[0])
    ledger.evaluate(bar(clock[0]), broker, clock[0])
    assert all(ledger.state["positions"].values())
    assert broker.contract.call_count == 2
    restored = bb.Ledger(path, clock[0])
    restored.evaluate(bar(clock[0]), broker, clock[0])
    assert broker.contract.call_count == 2
    clock[0] += timedelta(minutes=5)
    restored.evaluate(bar(clock[0]), broker, clock[0])
    assert broker.contract.call_count == 2
    assert "POSITION_OPEN" in capsys.readouterr().out
    clock[0] += timedelta(minutes=5)
    restored.evaluate(bar(clock[0], 90), broker, clock[0])
    restored.monitor(broker, clock[0])
    assert not any(restored.state["positions"].values())
    assert {t["exit_reason"] for t in restored.state["closed_trades"]} == {"MA20", "MA50"}
    restored.evaluate(bar(clock[0]), broker, clock[0])
    assert broker.contract.call_count == 2
    clock[0] += timedelta(minutes=5)
    restored.evaluate(bar(clock[0]), broker, clock[0])
    assert broker.contract.call_count == 4
    assert restored.state["live_orders_enabled"] is False
    broker.place_order.assert_not_called()


@pytest.mark.parametrize(("bid", "reason"), [(79.0, "STOP_LOSS"), (141.0, "TARGET")])
def test_protective_exits_ignore_entry_gates(tmp_path, clock, broker, monkeypatch, bid, reason):
    ledger = bb.Ledger(tmp_path / "ledger.json", clock[0])
    ledger.evaluate(bar(clock[0]), broker, clock[0])
    monkeypatch.setattr(ledger, "entry_allowed", lambda now: False)
    broker.quote.return_value = (bid, {"best_bid": bid})
    ledger.monitor(broker, clock[0])
    assert not any(ledger.state["positions"].values())
    assert all(t["exit_reason"] == reason for t in ledger.state["closed_trades"])
    assert all(t["gross_pnl"] == (bid - 100) * 30 for t in ledger.state["closed_trades"])
    assert all(t["sampled_bid_mfe_points"] == max(0, bid - 100) for t in ledger.state["closed_trades"])
    assert all(t["sampled_bid_mae_points"] == max(0, 100 - bid) for t in ledger.state["closed_trades"])
    assert all(t["net_pnl"] is None and t["MFE"] == "NOT_OBSERVED" for t in ledger.state["closed_trades"])


@pytest.mark.parametrize("cutoff", ["15:00", "14:10"])
def test_cutoff_outage_persists_unpriced_then_uses_valid_bid(tmp_path, clock, broker, monkeypatch, cutoff):
    path = tmp_path / "ledger.json"
    ledger = bb.Ledger(path, clock[0])
    ledger.evaluate(bar(clock[0]), broker, clock[0])
    monkeypatch.setattr(bb.config, "TRADING_END_TIME", cutoff)
    hour, minute = map(int, cutoff.split(":"))
    clock[0] = clock[0].replace(hour=hour, minute=minute)
    broker.quote.side_effect = ValueError("Missing depth")
    ledger.monitor(broker, clock[0])
    assert all(ledger.state["positions"].values())
    assert not ledger.state["closed_trades"]
    recovered = bb.Ledger(path, clock[0])
    broker.quote.side_effect = None
    broker.quote.return_value = (98.0, {"best_bid": 98.0})
    recovered.monitor(broker, clock[0])
    assert all(t["exit_reason"] == "DAILY_CUTOFF" for t in recovered.state["closed_trades"])
    assert all(t["exit_price"] == 98 for t in recovered.state["closed_trades"])


def test_missing_quotes_and_stale_bars_never_create_fills(tmp_path, clock, broker):
    ledger = bb.Ledger(tmp_path / "ledger.json", clock[0])
    broker.quote.side_effect = ValueError("Missing quote")
    ledger.evaluate(bar(clock[0]), broker, clock[0])
    assert not any(ledger.state["positions"].values())
    with pytest.raises(ValueError, match="Stale"):
        ledger.evaluate(bar(clock[0] - timedelta(minutes=10)), broker, clock[0])
    assert not ledger.state["closed_trades"]


@pytest.mark.parametrize("seconds_after_close", [0, 120, 299])
def test_latest_completed_bar_stays_valid_until_next_five_minute_close(
    tmp_path, clock, broker, seconds_after_close
):
    ledger = bb.Ledger(tmp_path / "ledger.json", clock[0])
    frame = bar(clock[0])
    observed = clock[0] + timedelta(seconds=seconds_after_close)
    ledger.evaluate(frame, broker, observed, allow_entries=False)
    assert not any(ledger.state["positions"].values())
    with pytest.raises(ValueError, match="Stale"):
        ledger.evaluate(frame, broker, clock[0] + timedelta(minutes=5), allow_entries=False)


def test_state_corruption_blocks_resume(tmp_path, clock):
    path = tmp_path / "ledger.json"
    ledger = bb.Ledger(path, clock[0])
    ledger.save()
    state = json.loads(path.read_text())
    state["live_orders_enabled"] = True
    path.write_text(json.dumps(state))
    with pytest.raises(ValueError, match="reconciliation"):
        bb.Ledger(path, clock[0])


def test_quote_arriving_after_cutoff_uses_receipt_time(tmp_path, clock, broker):
    ledger = bb.Ledger(tmp_path / "ledger.json", clock[0])
    ledger.evaluate(bar(clock[0]), broker, clock[0])
    clock[0] = clock[0].replace(hour=14, minute=59, second=59)

    def quote(position, side):
        clock[0] = clock[0].replace(hour=15, minute=0, second=1)
        return 101.0, {"best_bid": 101.0}

    broker.quote.side_effect = quote
    ledger.monitor(broker, clock[0])
    assert all(t["exit_reason"] == "DAILY_CUTOFF" for t in ledger.state["closed_trades"])
    assert all(t["exit_time"] == clock[0].isoformat() for t in ledger.state["closed_trades"])


def test_disabled_and_read_only_adapter_cannot_send_orders(monkeypatch, clock, capsys):
    monkeypatch.delenv("PAPER_BB_ENABLED", raising=False)
    monkeypatch.setattr(bb, "Broker", Mock(side_effect=AssertionError("No broker calls")))
    assert bb.main([]) == 0
    assert "BB_DISABLED" in capsys.readouterr().out
    adapter = object.__new__(bb.ReadOnlyHTTP)
    with pytest.raises(RuntimeError, match="dispatch blocked"):
        adapter.post("/orders", {})
    with pytest.raises(RuntimeError):
        adapter.put("/orders/123", {})
    monkeypatch.setenv("PAPER_BB_ENABLED", "invalid")
    with pytest.raises(ValueError):
        bb.enabled()
    monkeypatch.setattr(bb.config, "ALLOW_LIVE_ORDERS", True)
    with pytest.raises(ValueError, match="PAPER"):
        bb.check_guards()


@pytest.mark.parametrize("scenario", ["missing_token", "rejected_token", "rejected_refresh"])
def test_broker_recovers_auth_once_before_market_data(monkeypatch, clock, scenario):
    saved = Mock()
    saved.get_client_id.return_value = "client"
    saved.get_access_token.return_value = "old-token"
    fresh = Mock()
    fresh.get_client_id.return_value = "client"
    fresh.get_access_token.return_value = "fresh-token"
    credentials = Mock(client_id="client", access_token="fresh-token")
    get_context = Mock(side_effect=ValueError("No access token") if scenario != "rejected_token" else None,
                       return_value=saved)
    if scenario == "rejected_token":
        get_context.side_effect = None
    verify = Mock(return_value={"dhanClientId": "client"})
    if scenario == "rejected_token":
        verify.side_effect = [bb.paper.ExpiredTokenError("rejected"), {"dhanClientId": "client"}]
    elif scenario == "rejected_refresh":
        verify.side_effect = bb.paper.ExpiredTokenError("fresh token rejected")
    recover = Mock(return_value=credentials)
    master = Mock(return_value=object())
    client = Mock()
    monkeypatch.setattr(bb.config, "get_dhan_context", get_context)
    monkeypatch.setattr(bb.paper, "get_client_id", lambda: "client")
    monkeypatch.setattr(bb.paper, "recover_access_token", recover)
    monkeypatch.setattr(bb.paper, "DhanContext", Mock(return_value=fresh))
    monkeypatch.setattr(bb.paper, "verify_profile", verify)
    monkeypatch.setattr(bb.paper, "load_master", master)
    monkeypatch.setattr(bb.paper, "dhanhq", Mock(return_value=client))
    monkeypatch.setattr(bb, "ReadOnlyHTTP", Mock())
    monkeypatch.setattr(bb.paper, "select_index", Mock(return_value="13"), raising=False)
    monkeypatch.setattr(bb.paper, "resolve_index_security_id", Mock(return_value="51"))
    if scenario == "rejected_refresh":
        with pytest.raises(bb.paper.ExpiredTokenError):
            bb.Broker()
        master.assert_not_called()
        verify.assert_called_once_with("client", "fresh-token")
    else:
        broker = bb.Broker()
        broker.close()
        master.assert_called_once()
        assert verify.call_args_list[-1].args == ("client", "fresh-token")
    assert recover.call_count == 1
    assert recover.call_args.kwargs["interactive"] is False
    if scenario == "rejected_token":
        assert recover.call_args.kwargs["rejected_token"] == "old-token"


@pytest.mark.parametrize(("index", "hour", "minute", "allowed"), [
    ("BANKNIFTY", 9, 30, True), ("NIFTY", 9, 30, True),
    ("SENSEX", 9, 30, True), ("NIFTY", 11, 1, False),
    ("SENSEX", 11, 1, False), ("BANKNIFTY", 11, 1, True),
    ("BANKNIFTY", 12, 0, False), ("SENSEX", 15, 0, False),
])
def test_index_windows_and_weekly_gates(tmp_path, clock, monkeypatch, index, hour, minute, allowed):
    monkeypatch.setattr(bb.config, "INDEX_SYMBOL", index)
    monkeypatch.setattr(bb.paper, "PAPER_LIVE_TRADING_WINDOWS", (
        (time(9, 25), time(11, 30)), (time(13, 30), time(14, 20)),
    ))
    ledger = bb.Ledger(tmp_path / "ledger.json", clock[0])
    assert ledger.entry_allowed(clock[0].replace(hour=hour, minute=minute)) is allowed


def test_read_only_main_and_enabled_shutdown_are_isolated(tmp_path, clock, broker, monkeypatch):
    monkeypatch.setattr(bb, "__file__", str(tmp_path / "bb_paper.py"))
    monkeypatch.setattr(bb, "Broker", lambda: broker)
    broker.bars.return_value = bar(clock[0])
    monkeypatch.delenv("PAPER_BB_ENABLED", raising=False)
    assert bb.main(["--check"]) == 0
    broker.contract.assert_not_called()
    monkeypatch.setenv("PAPER_BB_ENABLED", "true")
    assert bb.main(["--max-cycles", "1"]) == 0
    reports = list((tmp_path / "artifacts" / bb.config.INDEX_SYMBOL / "bb_paper").glob("bb_paper_*.json"))
    assert len(reports) == 1
    saved = json.loads(reports[0].read_text())
    assert saved["status"] == "STOPPED"
    assert len(saved["closed_trades"]) == 2
    assert all(t["exit_reason"] == "RUNNER_STOP" for t in saved["closed_trades"])
    assert saved["live_orders_enabled"] is False
    broker.place_order.assert_not_called()


def test_main_keeps_unpriced_positions_and_returns_failure(tmp_path, clock, broker, monkeypatch):
    monkeypatch.setattr(bb, "__file__", str(tmp_path / "bb_paper.py"))
    monkeypatch.setattr(bb, "Broker", lambda: broker)
    monkeypatch.setenv("PAPER_BB_ENABLED", "true")
    broker.bars.return_value = bar(clock[0])

    def quote(position, side):
        if side == "sell":
            raise ValueError("Missing depth")
        return 100.0, {"best_bid": 99.0, "best_ask": 100.0}

    broker.quote.side_effect = quote
    assert bb.main(["--max-cycles", "1"]) == 1
    report = next((tmp_path / "artifacts").rglob("bb_paper_*.json"))
    saved = json.loads(report.read_text())
    assert saved["status"] == "OPEN_POSITION_UNPRICED"
    assert len(saved["closed_trades"]) == 0
    assert all(saved["positions"].values())


def test_per_index_reports_and_locks_are_independent(tmp_path, clock):
    one = bb.Ledger(tmp_path / "BANKNIFTY" / "report.json", clock[0])
    two = bb.Ledger(tmp_path / "NIFTY" / "report.json", clock[0])
    one.save()
    two.save()
    with bb.paper.session_lock(one.path.parent):
        with pytest.raises(RuntimeError, match="holds the lock"):
            with bb.paper.session_lock(one.path.parent):
                pass
        with bb.paper.session_lock(two.path.parent):
            assert two.state["positions"] == {"reversal": None, "breakout": None}


def history():
    payload, now = minutes(375)
    payload["timestamp"] = [stamp - 86400 for stamp in payload["timestamp"]]
    return payload, now


def test_historical_seed_makes_both_averages_ready_at_first_live_bar():
    payload, now = history()
    seed = bb.historical_seed(payload, now)
    live, morning = minutes(5)
    bars = bb.five_minute_bars(live, morning, seed)
    assert len(seed) == 75
    assert (seed["bar_source"] == "WARMUP_HISTORICAL").all()
    assert bars.iloc[-1]["bar_source"] == "LIVE_STREAM"
    assert math.isfinite(bars.iloc[-1]["middle"])
    assert math.isfinite(bars.iloc[-1]["ma50"])
    expected = list(seed["Close"][-49:]) + [live["close"][4]]
    assert bars.iloc[-1]["ma50"] == pytest.approx(sum(expected) / 50)


def test_warmup_request_ends_yesterday_because_dhan_end_date_is_inclusive():
    payload, now = history()
    broker = object.__new__(bb.Broker)
    broker.index_id = "13"
    broker.client = Mock()
    broker.client.intraday_minute_data.return_value = {"status": "success", "data": payload}
    assert len(broker.warmup(now)) == 75
    args = broker.client.intraday_minute_data.call_args.args
    assert args[1:3] == ("IDX_I", "INDEX")
    assert args[4] == (now.date() - timedelta(days=1)).isoformat()


@pytest.mark.parametrize("fault", ["gap", "duplicate", "current_day", "too_old", "incomplete", "nonfinite"])
def test_historical_warmup_rejects_bad_sessions(fault):
    payload, now = history()
    if fault == "gap":
        for values in payload.values():
            del values[100]
    elif fault == "duplicate":
        payload["timestamp"][100] = payload["timestamp"][99]
    elif fault == "current_day":
        payload["timestamp"] = [stamp + 86400 for stamp in payload["timestamp"]]
    elif fault == "too_old":
        payload["timestamp"] = [stamp - 7 * 86400 for stamp in payload["timestamp"]]
    elif fault == "incomplete":
        for values in payload.values():
            values.pop()
    else:
        payload["close"][100] = float("nan")
    with pytest.raises(ValueError):
        bb.historical_seed(payload, now)


def test_warmup_and_post_cutoff_observations_never_trade(tmp_path, clock, broker, capsys):
    ledger = bb.Ledger(tmp_path / "ledger.json", clock[0])
    for source in ("WARMUP_HISTORICAL", "POST_CUTOFF_OBSERVATION"):
        observed = bar(clock[0])
        observed["bar_source"] = source
        ledger.evaluate(observed, broker, clock[0])
    assert not any(ledger.state["last_bar"].values())
    assert ledger.state["last_observed_bar"]
    broker.contract.assert_not_called()
    broker.quote.assert_not_called()
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert all(not e["active_trading"] and not e["flatten_confirmed"] for e in events)


@pytest.mark.parametrize("index", ["BANKNIFTY", "NIFTY", "SENSEX"])
def test_main_historical_warmup_then_read_only_evaluation(tmp_path, clock, broker, monkeypatch, capsys, index):
    monkeypatch.setattr(bb.config, "INDEX_SYMBOL", index)
    monkeypatch.setattr(bb, "__file__", str(tmp_path / "bb_paper.py"))
    monkeypatch.setattr(bb, "Broker", lambda: broker)
    monkeypatch.setenv("PAPER_BB_HISTORICAL_WARMUP", "true")
    payload, now = history()
    broker.warmup.return_value = bb.historical_seed(payload, now)
    broker.bars.return_value = bar(clock[0])
    assert bb.main(["--check"]) == 0
    broker.warmup.assert_called_once()
    broker.contract.assert_not_called()
    assert '"warmup_bars_loaded": 75' in capsys.readouterr().out


def test_warmup_failure_is_explicit_and_never_opens_positions(tmp_path, clock, broker, monkeypatch, capsys):
    monkeypatch.setattr(bb, "__file__", str(tmp_path / "bb_paper.py"))
    monkeypatch.setattr(bb, "Broker", lambda: broker)
    monkeypatch.setenv("PAPER_BB_HISTORICAL_WARMUP", "true")
    monkeypatch.setattr(bb.time, "sleep", lambda seconds: None)
    monkeypatch.setenv("PAPER_BB_ENABLED", "true")
    broker.warmup.side_effect = bb.requests.exceptions.ChunkedEncodingError("Incomplete response")
    assert bb.main([]) == 1
    assert broker.warmup.call_count == 3
    broker.bars.assert_not_called()
    broker.contract.assert_not_called()
    assert '"event": "WARMUP_DEGRADED"' in capsys.readouterr().out
    broker.close.assert_called_once()


def test_enabled_runner_warms_before_open_without_fetching_incomplete_live_bars(
    tmp_path, clock, broker, monkeypatch, capsys,
):
    clock[0] = clock[0].replace(hour=9, minute=14, second=59)
    monkeypatch.setattr(bb, "__file__", str(tmp_path / "bb_paper.py"))
    monkeypatch.setattr(bb, "Broker", lambda: broker)
    monkeypatch.setenv("PAPER_BB_HISTORICAL_WARMUP", "true")
    monkeypatch.setenv("PAPER_BB_ENABLED", "true")
    payload, now = history()
    broker.warmup.return_value = bb.historical_seed(payload, now)
    assert bb.main(["--max-cycles", "1"]) == 0
    broker.warmup.assert_called_once()
    broker.bars.assert_not_called()
    broker.contract.assert_not_called()
    output = capsys.readouterr().out
    assert '"event": "WARMUP_READY"' in output
    assert '"event": "PREOPEN_WAIT"' in output


def test_preopen_wait_transitions_to_first_completed_bar(tmp_path, clock, broker, monkeypatch):
    clock[0] = clock[0].replace(hour=9, minute=19, second=55)
    monkeypatch.setattr(bb, "__file__", str(tmp_path / "bb_paper.py"))
    monkeypatch.setattr(bb, "Broker", lambda: broker)
    monkeypatch.setenv("PAPER_BB_ENABLED", "true")
    monkeypatch.setattr(bb.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + timedelta(seconds=seconds)))
    broker.bars.side_effect = lambda now, **kwargs: bar(now, 100)
    assert bb.main(["--max-cycles", "2"]) == 0
    assert clock[0].time() == time(9, 20)
    broker.bars.assert_called_once()
    broker.contract.assert_not_called()


def test_shared_risk_failure_does_not_block_protective_exit(tmp_path, clock, broker):
    ledger = bb.Ledger(tmp_path / "ledger.json", clock[0])
    ledger.evaluate(bar(clock[0]), broker, clock[0])
    ledger.risk = Mock()
    ledger.risk.sync.side_effect = RuntimeError("Shared state unavailable")
    ledger.sync_risk(clock[0])
    assert not ledger.entry_allowed(clock[0])
    ledger.monitor(broker, clock[0], force="DAILY_CUTOFF")
    assert not any(ledger.state["positions"].values())
    assert len(ledger.state["closed_trades"]) == 2


@pytest.mark.parametrize("invalid", [float("nan"), 0, -1, True])
def test_invalid_cutoff_bid_keeps_position_unpriced_and_entries_frozen(tmp_path, clock, broker, invalid):
    ledger = bb.Ledger(tmp_path / "ledger.json", clock[0])
    ledger.evaluate(bar(clock[0]), broker, clock[0])
    clock[0] = clock[0].replace(hour=15, minute=0)
    broker.quote.return_value = (invalid, {})
    ledger.monitor(broker, clock[0])
    assert ledger.state["status"] == "OPEN_POSITION_UNPRICED"
    assert ledger.state["entry_frozen"] is True
    assert all(ledger.state["positions"].values())
    assert not ledger.state["closed_trades"]


@pytest.mark.parametrize("index", ["BANKNIFTY", "NIFTY", "SENSEX"])
def test_shared_reservation_limits_entries_but_locked_database_does_not_block_exit(
    tmp_path, clock, broker, monkeypatch, index,
):
    import sqlite3
    from bb_risk import INDICES, RiskCoordinator

    monkeypatch.setattr(bb.config, "INDEX_SYMBOL", index)
    risk = RiskCoordinator(tmp_path / "risk", {
        "equity": "200000", "gap": "0", "slippage": "0", "entry_fee": "0", "exit_fee": "0",
    })
    risk.initialize(clock[0])
    for participant in INDICES:
        risk.sync(participant, {
            "index": participant, "date": clock[0].date().isoformat(), "live_orders_enabled": False,
            "positions": {"reversal": None, "breakout": None}, "closed_trades": [],
        }, clock[0])
    broker.quote.return_value = (100.0, {"executable_bid": 99.0})
    ledger = bb.Ledger(tmp_path / "ledger.json", clock[0], risk)
    ledger.evaluate(bar(clock[0]), broker, clock[0])
    assert sum(p is not None for p in ledger.state["positions"].values()) == 1
    with sqlite3.connect(str(risk.path)) as db:
        db.execute("BEGIN IMMEDIATE")
        ledger.monitor(broker, clock[0], force="DAILY_CUTOFF")
        assert not any(ledger.state["positions"].values())
        assert ledger.risk_error is not None
    ledger.sync_risk(clock[0])
    risk.check(clock[0])
    assert len(ledger.state["closed_trades"]) == 1
    broker.place_order.assert_not_called()
