import asyncio
import json
import logging
import time
from datetime import datetime, timedelta

import pytest

import equity_trader
from equity_costs import compute_equity_qty, estimate_intraday_charges, fee_guard
from equity_pcr import (
    ChainSnapshot,
    PcrConfig,
    PcrProvider,
    fetch_chain_snapshot,
    validate_stock_pcr,
)
from equity_trader import EquityStateStore, EquityWorker
from models import Tick
from tests.test_equity_trader import _config

IST = equity_trader.IST
SIZING = dict(available_margin=200000, risk_per_trade_inr=500, mis_leverage=5.0)


def test_bhartiartl_sizing_and_charges():
    qty = compute_equity_qty(2029.50, 2019.35, **SIZING)
    assert qty == 49
    guard = fee_guard(2029.50, 2049.80, qty)
    assert guard["gross_target_pnl"] == pytest.approx(994.70)
    assert guard["est_charges"] == pytest.approx(82.77, abs=0.01)
    assert guard["net_target_pnl"] == pytest.approx(911.93, abs=0.01)
    assert guard["est_charges"] / guard["gross_target_pnl"] == pytest.approx(0.0832, abs=0.0001)
    assert guard["ok"]


def test_reliance_sizing_and_charges():
    qty = compute_equity_qty(1244.90, 1238.65, **SIZING)
    assert qty == 80
    charges = estimate_intraday_charges(1244.90, 1257.40, qty)
    assert (1257.40 - 1244.90) * qty == pytest.approx(1000.0)
    assert charges["total_charges"] == pytest.approx(82.82, abs=0.01)
    assert 1000 - charges["total_charges"] == pytest.approx(917.18, abs=0.01)
    assert set(charges) == {"brokerage", "stt", "txn", "sebi", "stamp", "gst", "total_charges"}


def test_sizing_rejects_invalid_and_is_margin_bounded():
    assert compute_equity_qty(100, 100, **SIZING) == 0
    assert compute_equity_qty(100, 99, available_margin=None) == 0
    assert compute_equity_qty(100, 99, available_margin=0) == 0
    # margin: 1000 * 5 * 0.8 / 2000 = 2 shares although risk allows 500
    assert compute_equity_qty(2000, 1999, available_margin=1000, mis_leverage=5.0) == 2
    assert compute_equity_qty(2000, 1999, available_margin=100, mis_leverage=1.0) == 0


def test_fee_guard_rejects_tiny_target():
    guard = fee_guard(1000.0, 1000.5, 10)
    assert not guard["ok"]
    assert guard["est_charges"] > 0.2 * guard["gross_target_pnl"]


CFG = PcrConfig()


def _snap(put, call, age=0.0):
    return ChainSnapshot(put, call, time.time() - age)


@pytest.mark.parametrize(
    "side,pcr,allowed,reason",
    [
        ("LONG", 1.15, True, "OK"),
        ("LONG", 0.70, False, "PCR_OUT_OF_LONG_BAND"),
        ("LONG", 1.90, False, "PCR_OVEREXTENDED_FOR_LONG"),
        ("LONG", 1.70, False, "PCR_OUT_OF_LONG_BAND"),
        ("SHORT", 0.80, True, "OK"),
        ("SHORT", 1.30, False, "PCR_OUT_OF_SHORT_BAND"),
        ("SHORT", 0.40, False, "PCR_OVEREXTENDED_FOR_SHORT"),
    ],
)
def test_pcr_bands(side, pcr, allowed, reason):
    ok, why, value = validate_stock_pcr(side, _snap(pcr * 100000, 100000), CFG)
    assert (ok, why) == (allowed, reason)
    assert value == pytest.approx(pcr)


def test_pcr_liquidity_stale_missing_and_disabled():
    assert validate_stock_pcr("LONG", _snap(10000, 20000), CFG)[1] == "PCR_LOW_LIQUIDITY"
    assert validate_stock_pcr("LONG", _snap(60000, 0), CFG)[1] == "PCR_LOW_LIQUIDITY"
    assert validate_stock_pcr("LONG", _snap(100000, 100000, age=5000), CFG)[1] == "PCR_STALE_CHAIN"
    assert validate_stock_pcr("LONG", None, CFG)[1] == "PCR_NO_DATA"
    assert validate_stock_pcr("LONG", None, PcrConfig(enabled=False))[0] is True


class FakeClient:
    def __init__(self, chain):
        self.chain = chain
        self.calls = []

    def expiry_list(self, security_id, segment):
        self.calls.append(("expiry", security_id, segment))
        return {"status": "success", "data": {"data": ["2026-11-24", "2027-01-27", "2026-12-29"]}}

    def option_chain(self, security_id, segment, expiry):
        self.calls.append(("chain", security_id, segment, expiry))
        return {"status": "success", "data": {"data": {"oc": self.chain}}}


def test_chain_snapshot_uses_nearest_future_expiry_and_oi_only():
    chain = {
        "1000": {"ce": {"oi": 100, "volume": 9999}, "pe": {"oi": 150, "volume": 1}},
        "1100": {"ce": {"oi": 50}, "pe": {"oi": 100}},
    }
    client = FakeClient(chain)
    snap = fetch_chain_snapshot(client, "1001", today=datetime(2026, 12, 18).date())
    assert (snap.call_oi, snap.put_oi) == (150, 250)
    assert client.calls[-1] == ("chain", 1001, "NSE_FNO", "2026-12-29")


def test_provider_survives_fetch_errors_and_missing_data():
    def boom(client, security_id):
        raise TimeoutError("chain timeout")

    provider = PcrProvider({"BHARTIARTL": "1001"}, lambda: object(), fetcher=boom)
    provider.refresh()
    assert provider.get("BHARTIARTL") is None
    provider = PcrProvider({"BHARTIARTL": "1001"}, lambda: (_ for _ in ()).throw(RuntimeError("x")))
    provider.refresh()
    assert provider.get("BHARTIARTL") is None


def _ticks(start=datetime(2026, 12, 17, 9, 15, tzinfo=IST)):
    for minute in range(16):
        ts = start + timedelta(minutes=minute)
        price = 2000 + minute * 3
        yield ts, Tick("1001", price, ts, volume=100, bid=price - 0.05, ask=price + 0.05)


async def _drive(tmp_path, **kwargs):
    clock = [None]
    worker = EquityWorker(
        "BHARTIARTL",
        "1001",
        _config(tmp_path, **kwargs.pop("config", {})),
        kwargs.pop("executor"),
        clock_fn=lambda: clock[0],
        state_store=EquityStateStore(tmp_path, "BHARTIARTL"),
        **kwargs,
    )
    for ts, tick in _ticks():
        clock[0] = ts
        await worker.process_tick(tick)
    return worker, clock


class Exec:
    def __init__(self):
        self.calls = []

    async def execute(self, *, security_id, side, quantity, price):
        self.calls.append((side, quantity, price))
        return price


def test_paper_entry_is_risk_sized_logged_with_paper_mode_and_net_pnl(tmp_path, caplog):
    caplog.set_level(logging.INFO)

    async def run():
        executor = Exec()
        good = ChainSnapshot(110000, 100000, time.time())
        worker, clock = await _drive(
            tmp_path,
            executor=executor,
            pcr_provider=lambda symbol: good,
            margin_fn=lambda: 200000.0,
            config={"max_paper_shares": 0},
        )
        assert worker.position is not None and worker.position.quantity > 1
        qty = worker.position.quantity
        risk = worker.position.entry_price - worker.position.stop_loss
        assert qty == int(500 // risk)  # stop distance untouched by sizing
        clock[0] += timedelta(minutes=1)
        quote = worker.position.target + 0.01
        await worker.process_tick(Tick("1001", quote, clock[0], bid=quote, ask=quote + 0.05))
        assert worker.position is None
        events = [json.loads(line) for line in worker.store.events_path.read_text().splitlines()]
        exit_event = events[-1]
        assert exit_event["net_pnl"] == pytest.approx(
            exit_event["gross_pnl"] - exit_event["charges"], abs=0.01
        )
        assert exit_event["charges"] > 0

    asyncio.run(run())
    text = caplog.text
    assert "PAPER/LIVE" not in text
    assert "ENTRY mode=PAPER" in text and "EXIT mode=PAPER" in text
    assert "risk_inr=" in text and "est_charges=" in text and "pcr=1.10" in text
    assert "net_pnl=" in text and "gross_pnl=" in text


@pytest.mark.parametrize(
    "snapshot,reason",
    [
        (None, "PCR_NO_DATA"),
        (ChainSnapshot(190000, 100000, time.time()), "PCR_OVEREXTENDED_FOR_LONG"),
        (ChainSnapshot(10, 10, time.time()), "PCR_LOW_LIQUIDITY"),
    ],
)
def test_bad_or_missing_pcr_skips_entry_and_logs(tmp_path, caplog, snapshot, reason):
    caplog.set_level(logging.INFO)

    async def run():
        executor = Exec()
        worker, _ = await _drive(
            tmp_path, executor=executor, pcr_provider=lambda s: snapshot, margin_fn=lambda: 200000.0
        )
        assert worker.position is None and executor.calls == []
        assert worker.skips.get(reason, 0) >= 1

    asyncio.run(run())
    assert f"SKIP mode=PAPER side=LONG reason={reason}" in caplog.text


def test_fee_guard_and_missing_margin_skip_without_orders(tmp_path, caplog):
    caplog.set_level(logging.INFO)

    async def run():
        executor = Exec()
        worker, _ = await _drive(
            tmp_path,
            executor=executor,
            margin_fn=lambda: 200000.0,
            config={"stop_loss_pct": 0.0002, "target_multiple": 1.0},
        )
        assert executor.calls == [] and worker.skips.get("FEE_GUARD", 0) >= 1
        executor2 = Exec()
        worker2, _ = await _drive(tmp_path, executor=executor2, margin_fn=lambda: None)
        assert executor2.calls == [] and worker2.skips.get("MARGIN_UNAVAILABLE", 0) >= 1

    asyncio.run(run())
    assert "reason=FEE_GUARD" in caplog.text and "reason=MARGIN_UNAVAILABLE" in caplog.text
