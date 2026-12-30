import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import paper_live
import pcr_regime
from paper_live import IST
from pcr_regime import PcrObserver, evaluate_pcr, near_atm_oi_pcr
from tests import test_paper_live as base_tests
from tests.test_paper_live import LONG_SIGNAL, make_entry_bot


def option_chain(pcr=1.0, spot=1000.0):
    rows = {}
    for offset in range(-10, 11):
        strike = spot + offset * 10
        put_oi = 1000.0 * pcr if abs(offset) <= 6 else 9000.0
        rows[str(strike)] = {
            "ce": {"oi": 1000.0},
            "pe": {"oi": put_oi},
        }
    return {"last_price": spot, "oc": rows}


@pytest.mark.parametrize(
    ("index_symbol", "expected_radius", "expected_count"),
    [("NIFTY", 5, 11), ("BANKNIFTY", 5, 11), ("SENSEX", 6, 13)],
)
def test_near_atm_oi_pcr_uses_index_specific_strike_window(
    index_symbol, expected_radius, expected_count
):
    result = near_atm_oi_pcr(option_chain(), index_symbol)

    assert result["pcr_oi"] == pytest.approx(1.0)
    assert result["pcr_strike_radius"] == expected_radius
    assert result["pcr_window_strikes"] == expected_count


def test_near_atm_oi_pcr_rejects_missing_leg_oi_without_fallback():
    chain = option_chain()
    del chain["oc"]["1000.0"]["pe"]["oi"]

    with pytest.raises(ValueError, match="Missing or invalid OI"):
        near_atm_oi_pcr(chain, "NIFTY")


@pytest.mark.parametrize(
    ("side", "pcr", "delta", "shadow", "enforced_decision"),
    [
        ("ce", 0.849, -0.051, "WOULD_BLOCK_BEARISH_CE", "BLOCK_PCR_BEARISH"),
        ("ce", 1.501, -0.051, "WOULD_BLOCK_OVERBOUGHT_CE", "BLOCK_PCR_OVERBOUGHT"),
        ("pe", 1.151, 0.051, "WOULD_BLOCK_BULLISH_PE", "BLOCK_PCR_BULLISH"),
        ("pe", 0.649, 0.051, "WOULD_BLOCK_OVERSOLD_PE", "BLOCK_PCR_OVERSOLD"),
    ],
)
def test_pcr_directional_rules_are_log_only_by_default(
    side, pcr, delta, shadow, enforced_decision
):
    observed = {
        "pcr_oi": pcr, "pcr_delta_15m": delta, "pcr_age_s": 0.0,
        "pcr_status": "FRESH",
    }

    log_only = evaluate_pcr(observed, side, enabled=False)
    enforced = evaluate_pcr(observed, side, enabled=True)

    assert log_only["pcr_decision"] == "ALLOW_SHADOW"
    assert log_only["pcr_shadow_decision"] == shadow
    assert enforced["pcr_decision"] == enforced_decision
    assert enforced["pcr_shadow_decision"] == shadow


@pytest.mark.parametrize(
    ("side", "pcr", "delta"),
    [
        ("ce", 0.85, -0.06),
        ("ce", 1.50, -0.06),
        ("pe", 1.15, 0.06),
        ("pe", 0.65, 0.06),
        ("ce", 0.95, -0.20),
        ("pe", 1.00, 0.20),
    ],
)
def test_pcr_rule_boundaries_and_neutral_range_do_not_block(side, pcr, delta):
    result = evaluate_pcr({
        "pcr_oi": pcr, "pcr_delta_15m": delta, "pcr_age_s": 0.0,
        "pcr_status": "FRESH",
    }, side, enabled=True)

    expected = "ALLOW_NEUTRAL" if 0.90 <= pcr <= 1.05 else "ALLOW"
    assert result["pcr_decision"] == expected


@pytest.mark.parametrize("status", ["STALE", "RATE_LIMITED", "ERROR", "DISABLED"])
def test_unavailable_pcr_has_explicit_strict_and_permissive_outcomes(status):
    age = 181.0 if status == "STALE" else 1.0
    result = evaluate_pcr({
        "pcr_oi": 0.5, "pcr_delta_15m": -0.2, "pcr_age_s": age,
        "pcr_status": status,
    }, "ce", enabled=True)

    assert result["pcr_decision"] == "BLOCK_PCR_UNAVAILABLE"
    assert result["pcr_shadow_decision"] == f"UNAVAILABLE_{status}"
    permissive = evaluate_pcr({
        "pcr_oi": None, "pcr_delta_15m": None, "pcr_age_s": age,
        "pcr_status": status,
    }, "ce", enabled=True, strict_unavailable=False)
    assert permissive["pcr_decision"] == "NO_BLOCK_STALE"


def test_pcr_without_signal_is_explicit_no_signal():
    result = evaluate_pcr({}, None, enabled=True)
    assert result["pcr_decision"] == "NO_SIGNAL"
    assert result["pcr_shadow_decision"] == "NO_SIGNAL"


def test_observer_calculates_15m_delta_and_marks_old_samples_stale(monkeypatch):
    clock = [100.0]
    samples = [1.0, 1.2]
    monkeypatch.setattr(pcr_regime.time, "monotonic", lambda: clock[0])
    observer = PcrObserver(
        lambda: option_chain(samples.pop(0)), "NIFTY",
        poll_interval_seconds=60, stale_after_seconds=180,
    )

    observer.poll_once()
    assert observer.snapshot()["pcr_delta_15m"] is None
    clock[0] += 900
    observer.poll_once()
    fresh = observer.snapshot()
    assert fresh["pcr_oi"] == pytest.approx(1.2)
    assert fresh["pcr_delta_15m"] == pytest.approx(0.2)
    assert fresh["pcr_status"] == "FRESH"

    clock[0] += 181
    assert observer.snapshot()["pcr_status"] == "STALE"


def test_observer_marks_rate_limited_and_error_without_fabricating_data():
    class DhanRateLimitError(RuntimeError):
        pass

    rate_limited = PcrObserver(
        lambda: (_ for _ in ()).throw(DhanRateLimitError("RL001")),
        "NIFTY",
    )
    rate_limited.poll_once()
    assert rate_limited.snapshot()["pcr_status"] == "RATE_LIMITED"
    assert rate_limited.snapshot()["pcr_oi"] is None

    failed = PcrObserver(
        lambda: (_ for _ in ()).throw(RuntimeError("chain unavailable")),
        "NIFTY",
    )
    failed.poll_once()
    assert failed.snapshot()["pcr_status"] == "ERROR"
    assert failed.snapshot()["pcr_oi"] is None


def test_paper_live_pcr_fetch_uses_paced_client_and_selected_expiry(
    tmp_path, monkeypatch
):
    bot = make_entry_bot(tmp_path)
    bot.client.dhan_http = SimpleNamespace(
        client_id="client", access_token="token",
    )
    chain = option_chain()
    observer_client = SimpleNamespace(
        dhan_http=SimpleNamespace(session=Mock()),
        expiry_list=Mock(return_value={
            "status": "success", "data": {"data": ["2099-12-29"]},
        }),
        option_chain=Mock(return_value={
            "status": "success", "data": {"data": chain},
        }),
    )
    observer_http = SimpleNamespace(session=Mock())
    monkeypatch.setattr(paper_live, "DhanContext", lambda *_: object())
    monkeypatch.setattr(paper_live, "dhanhq", lambda _: observer_client)
    monkeypatch.setattr(paper_live, "PaperMarketDataHTTP", lambda *_: observer_http)
    monkeypatch.setattr(
        paper_live, "select_active_expiry", lambda expiries, today: expiries[0]
    )
    monkeypatch.setattr(
        paper_live, "select_banknifty_monthly_expiry",
        lambda expiries, today: expiries[0], raising=False,
    )

    assert bot._fetch_pcr_chain() == chain
    expected_index_id = int(
        getattr(bot, "index_security_id", getattr(bot, "index_id", "25"))
    )
    observer_client.expiry_list.assert_called_once_with(
        expected_index_id, paper_live.INDEX_EXCHANGE_SEGMENT,
    )
    observer_client.option_chain.assert_called_once_with(
        expected_index_id, paper_live.INDEX_EXCHANGE_SEGMENT, "2099-12-29",
    )
    observer_client.dhan_http.session.close.assert_called_once()
    observer_http.session.close.assert_called_once()


def test_pcr_filter_disabled_logs_would_block_but_preserves_paper_entry(
    tmp_path, monkeypatch, caplog
):
    fixed_now = datetime(2026, 12, 23, 9, 32, tzinfo=IST)

    class SessionDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now.astimezone(tz) if tz is not None else fixed_now.replace(tzinfo=None)

    monkeypatch.setattr(paper_live, "datetime", SessionDatetime)
    monkeypatch.setattr(base_tests, "datetime", SessionDatetime)
    monkeypatch.setattr(paper_live, "PCR_FILTER_ENABLED", False)
    caplog.set_level("INFO", logger="scalping_bot")
    bot = make_entry_bot(tmp_path)
    monkeypatch.setattr(bot._pcr_observer, "snapshot", lambda: {
        "pcr_oi": 0.80, "pcr_delta_15m": -0.10, "pcr_age_s": 0.0,
        "pcr_status": "FRESH", "pcr_atm_strike": 64000,
        "pcr_strike_radius": 5, "pcr_window_strikes": 11,
    })

    bot.maybe_enter(LONG_SIGNAL, fixed_now)

    assert bot.position is not None
    assert bot.position["market_regime"]["pcr_decision"] == "ALLOW_SHADOW"
    assert bot.position["market_regime"]["pcr_shadow_decision"] == (
        "WOULD_BLOCK_BEARISH_CE"
    )
    assert bot.position["market_regime"]["spread_depth_decision"] == "ALLOW"
    assert bot.position["market_regime"]["pcr_filter_enabled"] is False
    assert bot.client.place_order.call_count == 0
    assert "NOT_EVALUATED" not in caplog.text
    regime_events = [
        json.loads(record.message.split("PAPER_REGIME_EVAL ", 1)[1])
        for record in caplog.records
        if "PAPER_REGIME_EVAL " in record.message
    ]
    entry_events = [
        json.loads(record.message.split("PAPER_TRADE_ENTRY ", 1)[1])
        for record in caplog.records
        if "PAPER_TRADE_ENTRY " in record.message
    ]
    assert regime_events[-1]["spread_depth_decision"] == "ALLOW"
    assert entry_events[-1]["spread_depth_decision"] == "ALLOW"
    assert (
        entry_events[-1]["market_regime"]["spread_depth_decision"]
        == regime_events[-1]["spread_depth_decision"]
    )


def test_regime_without_signal_has_explicit_decisions(tmp_path):
    bot = make_entry_bot(tmp_path)
    regime = bot.record_regime_evaluation(None, None)
    assert regime["pcr_decision"] == "NO_SIGNAL"
    assert regime["spread_depth_decision"] == "NO_SIGNAL"


def test_pcr_filter_does_not_gate_protective_exit(tmp_path, monkeypatch):
    fixed_now = datetime(2026, 12, 23, 9, 32, tzinfo=IST)

    class SessionDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now.astimezone(tz) if tz is not None else fixed_now.replace(tzinfo=None)

    monkeypatch.setattr(paper_live, "datetime", SessionDatetime)
    monkeypatch.setattr(base_tests, "datetime", SessionDatetime)
    monkeypatch.setattr(paper_live, "PCR_FILTER_ENABLED", False)
    bot = make_entry_bot(tmp_path)
    bot.maybe_enter(LONG_SIGNAL, fixed_now)
    assert bot.position is not None

    monkeypatch.setattr(paper_live, "PCR_FILTER_ENABLED", True)
    monkeypatch.setattr(bot._pcr_observer, "snapshot", lambda: {
        "pcr_oi": 0.80, "pcr_delta_15m": -0.10, "pcr_age_s": 0.0,
        "pcr_status": "FRESH",
    })
    exit_now = fixed_now.replace(hour=15, minute=0)
    base_tests.set_exit_bid(bot, 5, exit_now)

    class CutoffDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return exit_now.astimezone(tz) if tz is not None else exit_now.replace(tzinfo=None)

    monkeypatch.setattr(paper_live, "datetime", CutoffDatetime)

    bot.maybe_exit("SESSION_END")

    assert bot.position is None
    assert bot.report["closed_trades"][-1]["exit_reason"] == "DAILY_CUTOFF"


def test_enabled_pcr_filter_blocks_new_entry_before_chain_request(tmp_path, monkeypatch):
    fixed_now = datetime(2026, 12, 23, 9, 32, tzinfo=IST)

    class SessionDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now.astimezone(tz) if tz is not None else fixed_now.replace(tzinfo=None)

    monkeypatch.setattr(paper_live, "datetime", SessionDatetime)
    monkeypatch.setattr(base_tests, "datetime", SessionDatetime)
    monkeypatch.setattr(paper_live, "PCR_FILTER_ENABLED", True)
    bot = make_entry_bot(tmp_path)
    monkeypatch.setattr(bot._pcr_observer, "snapshot", lambda: {
        "pcr_oi": 0.80, "pcr_delta_15m": -0.10, "pcr_age_s": 0.0,
        "pcr_status": "FRESH",
    })

    bot.maybe_enter(LONG_SIGNAL, fixed_now)

    assert bot.position is None
    assert bot.report["market_regime"]["pcr_decision"] == "BLOCK_PCR_BEARISH"
    bot.client.expiry_list.assert_not_called()
    bot.client.option_chain.assert_not_called()
    bot.client.place_order.assert_not_called()
