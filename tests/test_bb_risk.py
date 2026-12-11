"""Temporary-state risk tests; no broker or real account inputs."""

import copy
import multiprocessing
import sqlite3
from datetime import datetime, timedelta

import pytest

from bb_risk import INDICES, IST, RiskCoordinator, RiskError

SETTINGS = {"equity": "100000", "gap": "0", "slippage": "0", "entry_fee": "0", "exit_fee": "0"}
NOW = datetime(2026, 12, 11, 10, 0, tzinfo=IST)


def state(index):
    return {"index": index, "date": NOW.date().isoformat(), "live_orders_enabled": False,
            "positions": {"reversal": None, "breakout": None}, "closed_trades": []}


def position(index="BANKNIFTY", stop=80, qty=10):
    return {"trade_id": f"{index}:reversal:{NOW.isoformat()}", "entry_price": 100,
            "stop": stop, "quantity": qty, "lot_size": 10, "last_valid_bid": 100,
            "last_quote_at": NOW.isoformat(), "security_id": "123"}


def ready(tmp_path, settings=None):
    risk = RiskCoordinator(tmp_path, settings or SETTINGS)
    risk.initialize(NOW)
    for index in INDICES:
        risk.sync(index, state(index), NOW)
    return risk


def publish(risk, p, index="BANKNIFTY"):
    saved = state(index)
    saved["positions"]["reversal"] = copy.deepcopy(p)
    risk.sync(index, saved, NOW)
    return saved


@pytest.mark.parametrize("index", INDICES)
def test_exact_open_risk_boundary_and_reserved_recovery(tmp_path, index):
    risk = ready(tmp_path)
    p = position(index, stop=50)
    assert risk.reserve(index, p, NOW)["modeled_fees"] == "0"
    with pytest.raises(RiskError, match="RESERVED"):
        risk.check(NOW)
    saved = publish(risk, p, index)
    risk.check(NOW)
    another = position(next(name for name in INDICES if name != index))
    with pytest.raises(RiskError, match="PROJECTED"):
        risk.reserve(another["trade_id"].split(":")[0], another, NOW)
    restarted = RiskCoordinator(tmp_path, SETTINGS)
    restarted.sync(index, saved, NOW)
    restarted.check(NOW)
    saved["positions"]["reversal"] = None
    with pytest.raises(RiskError, match="RECONCILIATION"):
        restarted.sync(index, saved, NOW)
    with pytest.raises(RiskError, match="UNRESOLVED"):
        restarted.initialize(NOW + timedelta(days=1))


def test_configured_costs_and_gap_are_included_before_reservation(tmp_path):
    risk = ready(tmp_path, {**SETTINGS, "gap": "5", "slippage": "2",
                            "entry_fee": "10", "exit_fee": "20"})
    p = position(stop=50)
    with pytest.raises(RiskError, match="PROJECTED"):
        risk.reserve("BANKNIFTY", p, NOW)
    p["stop"] = 80
    estimates = risk.reserve("BANKNIFTY", p, NOW)
    assert estimates["modeled_fees"] == "30"
    assert estimates["modeled_slippage_cost"] == "20"
    publish(risk, p)
    with risk.transaction(NOW) as (db, day, _, settings):
        assert risk.totals(db, day, settings) == (-50, 290)


@pytest.mark.parametrize(("equity", "qty", "bid"), [("100000", 20, 50), ("1000000", 100, 50)])
def test_daily_loss_latches_at_one_percent_or_five_thousand(tmp_path, equity, qty, bid):
    risk = ready(tmp_path, {**SETTINGS, "equity": equity})
    p = position(qty=qty)
    risk.reserve("BANKNIFTY", p, NOW)
    saved = publish(risk, p)
    saved["positions"]["reversal"]["last_valid_bid"] = bid
    risk.sync("BANKNIFTY", saved, NOW)
    with pytest.raises(RiskError, match="DAILY_LOSS"):
        risk.check(NOW)
    saved["positions"]["reversal"]["last_valid_bid"] = 100
    risk.sync("BANKNIFTY", saved, NOW)
    risk.initialize(NOW)
    with pytest.raises(RiskError, match="DAILY_LOSS"):
        risk.check(NOW)


def test_closed_pnl_is_idempotent_and_fees_remain_estimated(tmp_path):
    risk = ready(tmp_path, {**SETTINGS, "entry_fee": "10", "exit_fee": "20", "slippage": "2"})
    p = position()
    risk.reserve("BANKNIFTY", p, NOW)
    saved = publish(risk, p)
    saved["positions"]["reversal"] = None
    saved["closed_trades"] = [{**p, "exit_price": 90, "gross_pnl": -100}]
    risk.sync("BANKNIFTY", saved, NOW)
    risk.sync("BANKNIFTY", saved, NOW)
    with risk.transaction(NOW) as (db, day, _, settings):
        assert risk.totals(db, day, settings) == (-150, 0)
        assert db.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1
    saved["closed_trades"][0].update(exit_price=89, gross_pnl=-110)
    with pytest.raises(RiskError, match="HISTORY_CHANGED"):
        risk.sync("BANKNIFTY", saved, NOW)


def test_missing_invalid_stale_locked_and_corrupt_state_fail_closed(tmp_path):
    risk = RiskCoordinator(tmp_path, SETTINGS)
    with pytest.raises(RiskError, match="MISSING"):
        risk.check(NOW)
    risk.initialize(NOW)
    with pytest.raises(RiskError, match="UNREADY"):
        risk.check(NOW)
    for index in INDICES:
        risk.sync(index, state(index), NOW, stopped=True)
    with pytest.raises(RiskError, match="STALE"):
        risk.check(NOW + timedelta(seconds=31))
    with sqlite3.connect(str(risk.path)) as db:
        db.execute("BEGIN IMMEDIATE")
        with pytest.raises(RiskError, match="OperationalError"):
            risk.check(NOW)
    changed = RiskCoordinator(tmp_path, {**SETTINGS, "gap": "1"})
    with pytest.raises(RiskError, match="MISMATCH"):
        changed.check(NOW)
    corrupt = tmp_path / "corrupt"
    corrupt.mkdir()
    (corrupt / "bb_risk.sqlite3").write_text("not sqlite", encoding="utf-8")
    with pytest.raises(RiskError, match="DatabaseError"):
        RiskCoordinator(corrupt, SETTINGS).check(NOW)
    with pytest.raises(RiskError, match="INVALID_EQUITY"):
        RiskCoordinator(tmp_path, {**SETTINGS, "equity": ""}).check(NOW)


def test_unpriced_or_stale_position_freezes_other_indexes(tmp_path):
    risk = ready(tmp_path)
    p = position()
    risk.reserve("BANKNIFTY", p, NOW)
    saved = publish(risk, p)
    saved["positions"]["reversal"]["quote_unavailable"] = True
    risk.sync("BANKNIFTY", saved, NOW)
    with pytest.raises(RiskError, match="UNPRICED"):
        risk.reserve("NIFTY", position("NIFTY"), NOW)
    saved["positions"]["reversal"].update(quote_unavailable=False,
                                        last_quote_at=(NOW - timedelta(seconds=31)).isoformat())
    risk.sync("BANKNIFTY", saved, NOW)
    with pytest.raises(RiskError, match="STALE"):
        risk.check(NOW)


def test_reinitialization_never_repairs_missing_position_history(tmp_path):
    risk = ready(tmp_path)
    with sqlite3.connect(str(risk.path)) as db:
        db.execute("DROP TABLE positions")
    with pytest.raises(RiskError, match="SCHEMA_INCOMPLETE"):
        risk.initialize(NOW)
    with pytest.raises(RiskError, match="OperationalError"):
        risk.check(NOW)


def contender(directory, index, start, output):
    risk = RiskCoordinator(directory, SETTINGS)
    start.wait(10)
    try:
        risk.reserve(index, position(index, stop=50), NOW)
    except RiskError:
        output.put(False)
    else:
        output.put(True)


def test_three_process_reservations_cannot_oversubscribe(tmp_path):
    risk = ready(tmp_path)
    context = multiprocessing.get_context("spawn")
    start, output = context.Event(), context.Queue()
    workers = [context.Process(target=contender, args=(str(tmp_path), index, start, output))
               for index in INDICES]
    try:
        for worker in workers:
            worker.start()
        start.set()
        results = [output.get(timeout=30) for _ in workers]
        for worker in workers:
            worker.join(15)
            assert worker.exitcode == 0
        assert sum(results) == 1
        with risk.transaction(NOW) as (db, day, _, settings):
            assert risk.totals(db, day, settings)[1] == 500
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join()
        output.close()
