"""Opt-in cross-process risk reservations for the three Bollinger PAPER runners."""

import argparse
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

INDICES = ("BANKNIFTY", "NIFTY", "SENSEX")
IST = ZoneInfo("Asia/Kolkata")


class RiskError(RuntimeError):
    pass


def risk_enabled():
    raw = os.getenv("PAPER_BB_SHARED_RISK_ENABLED", "false").strip().lower()
    if raw not in {"true", "false"}:
        raise ValueError("PAPER_BB_SHARED_RISK_ENABLED must be true or false")
    return raw == "true"


def amount(value, name, positive=False):
    try:
        if isinstance(value, bool):
            raise ValueError
        result = Decimal(str(value))
        if not result.is_finite() or result < 0 or (positive and result == 0):
            raise ValueError
        return result
    except (ValueError, InvalidOperation):
        raise RiskError(f"INVALID_{name}") from None


def clock(now):
    if now.utcoffset() is None:
        raise RiskError("RISK_CLOCK_REQUIRES_TIMEZONE")
    return now.astimezone(IST).date().isoformat(), now.timestamp()


class RiskCoordinator:
    def __init__(self, directory, settings):
        self.directory = Path(directory).expanduser()
        self.raw_settings = settings

    @classmethod
    def from_env(cls):
        return cls(
            os.getenv("PAPER_BB_RISK_DIR", "").strip() or Path.home() / ".dhan_trader_bot" / "bb_risk",
            {key: os.getenv(f"PAPER_BB_{name}", "").strip() for key, name in {
                "equity": "STARTING_EQUITY", "gap": "GAP_BUFFER_POINTS",
                "slippage": "SLIPPAGE_BUFFER_POINTS", "entry_fee": "ENTRY_FEE_PER_LOT",
                "exit_fee": "EXIT_FEE_PER_LOT",
            }.items()},
        )

    def settings(self):
        return {key: str(amount(self.raw_settings.get(key), key.upper(), positive=key == "equity"))
                for key in ("equity", "gap", "slippage", "entry_fee", "exit_fee")}

    @property
    def path(self):
        if not self.directory.is_absolute():
            raise RiskError("RISK_DIRECTORY_MUST_BE_ABSOLUTE")
        return self.directory / "bb_risk.sqlite3"

    @contextmanager
    def transaction(self, now, initialize=False):
        day, stamp = clock(now)
        settings = self.settings()
        path = self.path
        if not initialize and not path.is_file():
            raise RiskError("RISK_STATE_MISSING_RUN_EXPLICIT_INIT")
        db = None
        try:
            existing_file = path.exists()
            if initialize:
                self.directory.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(str(path), timeout=0, isolation_level=None)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            if initialize:
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if existing_file and not {"sessions", "participants", "positions", "trades"} <= tables:
                    raise RiskError("RISK_SCHEMA_INCOMPLETE_RECONCILIATION_REQUIRED")
                db.execute("CREATE TABLE IF NOT EXISTS sessions (day TEXT PRIMARY KEY, settings TEXT NOT NULL, halted INTEGER NOT NULL)")
                db.execute("CREATE TABLE IF NOT EXISTS participants (day TEXT, name TEXT, heartbeat REAL, stopped INTEGER, PRIMARY KEY(day,name))")
                db.execute("CREATE TABLE IF NOT EXISTS positions (id TEXT PRIMARY KEY, day TEXT, name TEXT, status TEXT, data TEXT)")
                db.execute("CREATE TABLE IF NOT EXISTS trades (id TEXT PRIMARY KEY, day TEXT, name TEXT, pnl TEXT, fees TEXT)")
                existing = db.execute("SELECT 1 FROM sessions WHERE day=?", (day,)).fetchone()
                if existing is None:
                    if db.execute("SELECT 1 FROM positions LIMIT 1").fetchone():
                        raise RiskError("PREVIOUS_RISK_POSITIONS_UNRESOLVED")
                    db.execute("INSERT INTO sessions VALUES (?,?,0)", (day, json.dumps(settings, sort_keys=True)))
                    for index in INDICES:
                        db.execute("INSERT INTO participants VALUES (?,?,NULL,0)", (day, index))
            session = db.execute("SELECT settings FROM sessions WHERE day=?", (day,)).fetchone()
            if session is None:
                raise RiskError("RISK_DAY_NOT_INITIALIZED")
            stored = json.loads(session["settings"])
            if stored != settings:
                raise RiskError("RISK_SETTINGS_MISMATCH")
            yield db, day, stamp, {key: Decimal(value) for key, value in settings.items()}
            db.commit()
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, InvalidOperation) as error:
            if db is not None:
                db.rollback()
            raise RiskError(f"RISK_STATE_UNAVAILABLE_{type(error).__name__}") from None
        except BaseException:
            if db is not None:
                db.rollback()
            raise
        finally:
            if db is not None:
                db.close()

    def initialize(self, now):
        with self.transaction(now, initialize=True):
            pass

    @staticmethod
    def position(position):
        required = ("trade_id", "entry_price", "stop", "quantity", "lot_size",
                    "last_valid_bid", "last_quote_at", "security_id")
        if any(key not in position for key in required):
            raise RiskError("RISK_POSITION_REQUIRES_RECONCILIATION")
        qty, lot = position["quantity"], position["lot_size"]
        if (
            isinstance(qty, bool) or isinstance(lot, bool)
            or not isinstance(qty, int) or not isinstance(lot, int)
            or qty <= 0 or lot <= 0 or qty % lot
        ):
            raise RiskError("INVALID_RISK_QUANTITY")
        for key in ("entry_price", "stop", "last_valid_bid"):
            amount(position[key], key.upper(), positive=True)
        when = datetime.fromisoformat(position["last_quote_at"])
        clock(when)
        return position

    @staticmethod
    def totals(db, day, settings):
        net, open_risk = Decimal(0), Decimal(0)
        for row in db.execute("SELECT pnl,fees FROM trades WHERE day=?", (day,)):
            pnl = Decimal(row["pnl"])
            if not pnl.is_finite():
                raise RiskError("INVALID_RISK_REALIZED_PNL")
            net += pnl - amount(row["fees"], "FEES")
        for row in db.execute("SELECT data FROM positions WHERE day=?", (day,)):
            p = RiskCoordinator.position(json.loads(row["data"]))
            qty, lots = Decimal(p["quantity"]), Decimal(p["quantity"] // p["lot_size"])
            bid, entry, stop = (Decimal(str(p[key])) for key in ("last_valid_bid", "entry_price", "stop"))
            fees = (settings["entry_fee"] + settings["exit_fee"]) * lots
            net += (bid - entry) * qty - fees - settings["slippage"] * qty
            open_risk += max(Decimal(0), bid - stop + settings["gap"] + settings["slippage"]) * qty + settings["exit_fee"] * lots
        return net, open_risk

    def gate(self, db, day, stamp, settings):
        participants = list(db.execute("SELECT * FROM participants WHERE day=?", (day,)))
        if {row["name"] for row in participants} != set(INDICES):
            raise RiskError("RISK_PARTICIPANTS_MISSING")
        for row in participants:
            if row["heartbeat"] is None or not 0 <= stamp - row["heartbeat"] <= 30:
                return "RISK_PARTICIPANT_UNREADY_OR_STALE"
        for row in db.execute("SELECT status,data FROM positions WHERE day=?", (day,)):
            p = self.position(json.loads(row["data"]))
            age = stamp - datetime.fromisoformat(p["last_quote_at"]).timestamp()
            if row["status"] != "OPEN" or not 0 <= age <= 30:
                return "RISK_POSITION_UNPRICED_RESERVED_OR_STALE"
        net, risk = self.totals(db, day, settings)
        limit = min(Decimal(5000), settings["equity"] * Decimal(".01"))
        if net <= -limit:
            db.execute("UPDATE sessions SET halted=1 WHERE day=?", (day,))
        halted = db.execute("SELECT halted FROM sessions WHERE day=?", (day,)).fetchone()[0]
        if halted:
            return "PORTFOLIO_DAILY_LOSS_HALT"
        if risk > min(settings["equity"] * Decimal(".005"), max(Decimal(0), limit + net)):
            return "PORTFOLIO_OPEN_RISK_LIMIT"
        return None

    def check(self, now):
        with self.transaction(now) as (db, day, stamp, settings):
            reason = self.gate(db, day, stamp, settings)
        if reason:
            raise RiskError(reason)

    def reserve(self, index, position, now):
        self.position(position)
        if index not in INDICES:
            raise RiskError("UNSUPPORTED_RISK_INDEX")
        with self.transaction(now) as (db, day, stamp, settings):
            reason = self.gate(db, day, stamp, settings)
            fees = (settings["entry_fee"] + settings["exit_fee"]) * (position["quantity"] // position["lot_size"])
            if reason is None:
                if db.execute("SELECT 1 FROM positions WHERE id=?", (position["trade_id"],)).fetchone():
                    raise RiskError("DUPLICATE_RISK_RESERVATION")
                age = stamp - datetime.fromisoformat(position["last_quote_at"]).timestamp()
                if not 0 <= age <= 30:
                    raise RiskError("ENTRY_RISK_QUOTE_STALE")
                db.execute("INSERT INTO positions VALUES (?,?,?,?,?)", (
                    position["trade_id"], day, index, "RESERVED", json.dumps(position, allow_nan=False),
                ))
                net, risk = self.totals(db, day, settings)
                limit = min(Decimal(5000), settings["equity"] * Decimal(".01"))
                if net <= -limit or risk > min(settings["equity"] * Decimal(".005"), max(Decimal(0), limit + net)):
                    db.execute("DELETE FROM positions WHERE id=?", (position["trade_id"],))
                    reason = "PROJECTED_PORTFOLIO_RISK_OR_LOSS_LIMIT"
        if reason:
            raise RiskError(reason)
        return {
            "modeled_fees": str(fees),
            "modeled_slippage_cost": str(settings["slippage"] * position["quantity"]),
            "cost_model_status": "CONFIGURED_UNVERIFIED",
        }

    def sync(self, index, state, now, stopped=False):
        if (
            index not in INDICES or state["index"] != index
            or state["live_orders_enabled"] is not False or state["date"] != clock(now)[0]
        ):
            raise RiskError("INVALID_RISK_PARTICIPANT")
        positions = [p for p in state["positions"].values() if p is not None]
        for p in positions:
            self.position(p)
        with self.transaction(now) as (db, day, stamp, settings):
            for trade in state["closed_trades"]:
                if "trade_id" not in trade:
                    raise RiskError("LEGACY_TRADE_REQUIRES_RISK_RECONCILIATION")
                qty, lot = trade["quantity"], trade["lot_size"]
                if (
                    isinstance(qty, bool) or isinstance(lot, bool)
                    or not isinstance(qty, int) or not isinstance(lot, int)
                    or lot <= 0 or qty <= 0 or qty % lot
                ):
                    raise RiskError("INVALID_CLOSED_RISK_QUANTITY")
                pnl = Decimal(str(trade["gross_pnl"]))
                expected = (Decimal(str(trade["exit_price"])) - Decimal(str(trade["entry_price"]))) * qty
                if not pnl.is_finite() or abs(pnl - expected) > Decimal(".01"):
                    raise RiskError("INVALID_CLOSED_RISK_PNL")
                fees = (settings["entry_fee"] + settings["exit_fee"]) * (qty // lot) + settings["slippage"] * qty
                old = db.execute("SELECT pnl,fees FROM trades WHERE id=?", (trade["trade_id"],)).fetchone()
                if old is not None and (Decimal(old["pnl"]) != pnl or Decimal(old["fees"]) != fees):
                    raise RiskError("RISK_TRADE_HISTORY_CHANGED")
                db.execute("INSERT OR IGNORE INTO trades VALUES (?,?,?,?,?)",
                           (trade["trade_id"], day, index, str(pnl), str(fees)))
                db.execute("DELETE FROM positions WHERE id=? AND name=?", (trade["trade_id"], index))
            stored = {row["id"]: json.loads(row["data"]) for row in db.execute(
                "SELECT id,data FROM positions WHERE day=? AND name=?", (day, index),
            )}
            if set(stored) != {p["trade_id"] for p in positions}:
                raise RiskError("RISK_RESERVATIONS_REQUIRE_RECONCILIATION")
            for p in positions:
                old = stored[p["trade_id"]]
                if any(old[key] != p[key] for key in ("entry_price", "quantity", "lot_size", "security_id")):
                    raise RiskError("RISK_POSITION_IDENTITY_CHANGED")
                status = "UNPRICED" if p.get("pending_exit") or p.get("quote_unavailable") else "OPEN"
                db.execute("UPDATE positions SET status=?,data=? WHERE id=?",
                           (status, json.dumps(p, allow_nan=False), p["trade_id"]))
            db.execute("UPDATE participants SET heartbeat=?,stopped=? WHERE day=? AND name=?",
                       (stamp, int(stopped and not positions), day, index))
            net, _ = self.totals(db, day, settings)
            if net <= -min(Decimal(5000), settings["equity"] * Decimal(".01")):
                db.execute("UPDATE sessions SET halted=1 WHERE day=?", (day,))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--init", action="store_true", required=True,
                        help="Explicitly initialize today's PAPER coordinator; never resets a same-day halt")
    parser.parse_args()
    import config
    if config.TRADING_MODE != "PAPER" or not config.PAPER_TRADING or any((
        config.LIVE_TRADING_MODE, config.ALLOW_LIVE_ORDERS,
        config.LIVE_FEED_VALIDATED, config.LIVE_ORDER_GUARD_VALIDATED,
    )):
        raise RiskError("PAPER_GUARDS_REQUIRED")
    RiskCoordinator.from_env().initialize(datetime.now(IST))
    print("PAPER_RISK_INITIALIZED; all three Bollinger participants must publish state before entries")


if __name__ == "__main__":
    try:
        main()
    except (RiskError, ValueError, OSError) as error:
        print(str(error))
        raise SystemExit(1) from None
