"""Isolated, opt-in Bollinger PAPER runner. Never dispatches broker orders."""

import argparse
import json
import math
import os
import signal
import tempfile
import time
from datetime import datetime, time as clock_time, timedelta
from pathlib import Path

import pandas as pd
import requests

import config
import paper_live as paper
from bb_risk import RiskCoordinator, RiskError, risk_enabled
from utils import trading_deadline

SETUPS = ("reversal", "breakout")
MODE = "BB_PAPER_INDEX_SPOT"


def enabled():
    raw = os.getenv("PAPER_BB_ENABLED", "false").strip().lower()
    if raw not in {"true", "false"}:
        raise ValueError("PAPER_BB_ENABLED must be true or false")
    return raw == "true"


def check_guards():
    if (
        config.TRADING_MODE != "PAPER" or not config.PAPER_TRADING
        or any((config.LIVE_TRADING_MODE, config.ALLOW_LIVE_ORDERS,
                config.LIVE_FEED_VALIDATED, config.LIVE_ORDER_GUARD_VALIDATED))
        or os.getenv("DHAN_BASE_URL", "https://api.dhan.co").rstrip("/") != "https://api.dhan.co"
    ):
        raise ValueError("Bollinger runner requires PAPER mode and disabled LIVE guards")
    if config.INDEX_SYMBOL not in {"BANKNIFTY", "NIFTY", "SENSEX"}:
        raise ValueError("Unsupported Bollinger index")
    if (
        isinstance(config.NUM_LOTS, bool) or not isinstance(config.NUM_LOTS, int)
        or config.NUM_LOTS <= 0
        or any(not math.isfinite(value) or value <= 0 for value in (
            config.STOP_LOSS_POINTS, config.TARGET_POINTS,
            config.MAX_DAILY_LOSS, config.MAX_POSITION_HOLD_MINUTES,
        ))
    ):
        raise ValueError("Invalid Bollinger risk configuration")


def warmup_enabled():
    raw = os.getenv("PAPER_BB_HISTORICAL_WARMUP", "true").strip().lower()
    if raw not in {"true", "false"}:
        raise ValueError("PAPER_BB_HISTORICAL_WARMUP must be true or false")
    return raw == "true"


def five_minute_bars(payload, now, seed=None, source="LIVE_STREAM"):
    """Validate all observed minutes before aggregating exchange-aligned bars."""
    minutes = paper.completed_candles(payload, now)
    if (minutes.index.second != 0).any() or (minutes.index.microsecond != 0).any():
        raise ValueError("One-minute bars are not minute-aligned")
    grouped = minutes.resample("5min", origin="start_day", offset="9h15min")
    bars = grouped.agg({
        "Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum",
    })
    counts = grouped["Close"].count()
    completed = bars.index + pd.Timedelta(minutes=5) <= now
    if (counts[completed] != 5).any():
        raise ValueError("Incomplete five-minute bar")
    bars = bars[completed].copy()
    if bars.empty:
        raise ValueError("No completed five-minute bars")
    bars["bar_source"] = source
    if seed is not None:
        if (
            len(seed) < 50 or not (seed["bar_source"] == "WARMUP_HISTORICAL").all()
            or seed.index.tz is None or seed.index[-1].date() >= now.date()
            or seed.index.has_duplicates or not seed.index.is_monotonic_increasing
            or not seed[["Open", "High", "Low", "Close", "Volume"]].map(math.isfinite).all().all()
        ):
            raise ValueError("Invalid historical Bollinger seed")
        bars = pd.concat([seed, bars])
    bars["middle"] = bars["Close"].rolling(20, min_periods=20).mean()
    deviation = bars["Close"].rolling(20, min_periods=20).std(ddof=0)
    bars["upper"] = bars["middle"] + 2 * deviation
    bars["lower"] = bars["middle"] - 2 * deviation
    bars["ma50"] = bars["Close"].rolling(50, min_periods=50).mean()
    return bars


def historical_seed(payload, now):
    fields = ("timestamp", "open", "high", "low", "close", "volume")
    if any(not isinstance(payload.get(key), list) for key in fields):
        raise ValueError("Missing historical warm-up fields")
    if len({len(payload[key]) for key in fields}) != 1 or not payload["timestamp"]:
        raise ValueError("Invalid historical warm-up lengths")
    stamps = pd.to_datetime(payload["timestamp"], unit="s", utc=True).tz_convert(paper.IST)
    if any(day >= now.date() or day < now.date() - timedelta(days=7) for day in stamps.date):
        raise ValueError("Warm-up must contain only recent, closed prior sessions")
    frames = []
    for day in sorted(set(stamps.date)):
        selected = [i for i, stamp in enumerate(stamps) if stamp.date() == day]
        daily = {key: [payload[key][i] for i in selected] for key in fields}
        frame = five_minute_bars(
            daily, datetime.combine(day, clock_time(15, 30), tzinfo=paper.IST),
            source="WARMUP_HISTORICAL",
        )
        if len(frame) != 75:
            raise ValueError("Historical warm-up session is incomplete")
        frames.append(frame)
    seed = pd.concat(frames).tail(100)
    if len(seed) < 50:
        raise ValueError("Insufficient historical warm-up bars")
    return seed[["Open", "High", "Low", "Close", "Volume", "bar_source"]]


def entry_signal(setup, bar):
    if setup not in SETUPS:
        raise ValueError("Unknown Bollinger setup")
    required = ("Close", "upper", "lower", "middle") + (("ma50",) if setup == "breakout" else ())
    if any(not math.isfinite(float(bar[key])) for key in required):
        return None
    direction = "ce" if bar["Close"] > bar["upper"] else "pe" if bar["Close"] < bar["lower"] else None
    if direction is not None and setup == "reversal":
        direction = "pe" if direction == "ce" else "ce"
    return direction


def ma_exit(setup, side, bar):
    average = float(bar["middle" if setup == "reversal" else "ma50"])
    if not math.isfinite(average):
        return False
    above = side == "ce" if setup == "reversal" else side == "pe"
    return bar["Close"] > average if above else bar["Close"] < average


class ReadOnlyHTTP(paper.PaperMarketDataHTTP):
    def post(self, endpoint, payload):
        if endpoint not in {"/charts/intraday", "/marketfeed/quote",
                            "/optionchain", "/optionchain/expirylist"}:
            raise RuntimeError("Broker dispatch blocked by Bollinger read-only adapter")
        return super().post(endpoint, payload)

    def get(self, *args, **kwargs):
        raise RuntimeError("Unsupported Bollinger broker request")

    put = delete = get


class Broker:
    def __init__(self):
        check_guards()
        recovered = False
        try:
            context = config.get_dhan_context()
        except ValueError:
            credentials = paper.recover_access_token(paper.get_client_id(), interactive=False)
            context = paper.DhanContext(credentials.client_id, credentials.access_token)
            recovered = True
        try:
            profile = paper.verify_profile(context.get_client_id(), context.get_access_token())
        except paper.ExpiredTokenError:
            if recovered:
                raise
            credentials = paper.recover_access_token(
                context.get_client_id(), interactive=False,
                rejected_token=context.get_access_token(),
            )
            context = paper.DhanContext(credentials.client_id, credentials.access_token)
            profile = paper.verify_profile(context.get_client_id(), context.get_access_token())
        if str(profile.get("dhanClientId", "")) != context.get_client_id():
            raise ValueError("Bollinger profile identity mismatch")
        self.client = paper.dhanhq(context)
        self.client.dhan_http.session.close()
        self.client.dhan_http = ReadOnlyHTTP(context.get_client_id(), context.get_access_token())
        try:
            self.master = paper.load_master()
            self.index_id = (
                paper.resolve_index_security_id(self.master, config.INDEX_SYMBOL)
                if config.INDEX_SYMBOL == "SENSEX" else paper.select_index(self.master)
            )
        except (ValueError, RuntimeError, KeyError, TypeError, OSError, requests.RequestException):
            self.close()
            raise
        self.seed = None

    def close(self):
        self.client.dhan_http.session.close()

    def warmup(self, now):
        payload = paper.response_data(self.client.intraday_minute_data(
            str(self.index_id), "IDX_I", "INDEX",
            (now.date() - timedelta(days=7)).isoformat(),
            (now.date() - timedelta(days=1)).isoformat(), interval=1,
        ))
        self.seed = historical_seed(payload, now)
        return self.seed

    def bars(self, now, observation_only=False):
        today = now.date()
        result = paper.response_data(self.client.intraday_minute_data(
            str(self.index_id), "IDX_I", "INDEX", today.isoformat(),
            (today + timedelta(days=1)).isoformat(), interval=1,
        ))
        observed = datetime.now(paper.IST)
        reference = min(observed, datetime.combine(today, clock_time(15, 30), tzinfo=paper.IST))
        source = "POST_CUTOFF_OBSERVATION" if observation_only else "LIVE_STREAM"
        return five_minute_bars(
            result, reference if observation_only else observed, self.seed, source,
        )

    def quote(self, position, side):
        segment = "BSE_FNO" if config.INDEX_SYMBOL == "SENSEX" else "NSE_FNO"
        payload = paper.response_data(self.client.quote_data({
            segment: [int(position["security_id"])],
        }))
        details = {}
        kwargs = {}
        if config.INDEX_SYMBOL == "BANKNIFTY":
            kwargs["protective_exit"] = side == "sell"
        if config.INDEX_SYMBOL == "SENSEX":
            kwargs["max_spread_bps"] = position.get("max_spread_bps")
        bid, ask, _ = paper.executable_quote(
            payload, position["security_id"], position["quantity"],
            datetime.now(paper.IST), side, details, **kwargs,
        )
        if side == "buy" and risk_enabled():
            executable_bid, _, _ = paper.executable_quote(
                payload, position["security_id"], position["quantity"],
                datetime.now(paper.IST), "sell",
            )
            details["executable_bid"] = executable_bid
        details.update(
            quote_source="DhanHQ_v2_marketfeed_quote",
            local_receipt_time=datetime.now(paper.IST).isoformat(),
            depth_update_time="NOT_OBSERVED", requested_quantity=position["quantity"],
        )
        return (ask if side == "buy" else bid), details

    def contract(self, side, now):
        expiries = paper.response_data(self.client.expiry_list(
            int(self.index_id), "IDX_I",
        ))["data"]
        expiry = (
            paper.select_banknifty_monthly_expiry(expiries, now.date())
            if config.INDEX_SYMBOL == "BANKNIFTY"
            else paper.select_active_expiry(expiries, now.date())
        )
        expiry_day = expiry == now.date().isoformat()
        if expiry_day and config.PAPER_LIVE_SKIP_EXPIRY_DAY:
            raise ValueError("Expiry-day entry gate active")
        spread = config.PAPER_LIVE_MAX_SPREAD_BPS
        if config.INDEX_SYMBOL == "SENSEX" and expiry_day:
            mode = config.PAPER_LIVE_EXPIRY_DAY_MODE
            if mode == "skip":
                raise ValueError("SENSEX expiry-day entry gate active")
            if mode == "next_expiry":
                expiry = paper.select_active_expiry(expiries, now.date() + timedelta(days=1))
            spread = config.PAPER_LIVE_EXPIRY_DAY_MAX_SPREAD_BPS or spread
        chain = paper.response_data(self.client.option_chain(
            int(self.index_id), "IDX_I", expiry,
        ))["data"]
        itm = (
            config.PAPER_LIVE_EXPIRY_ITM_STEPS
            if expiry == now.date().isoformat() and config.PAPER_LIVE_EXPIRY_ITM_STEPS
            else config.PAPER_LIVE_ITM_STEPS
        )
        strike = paper.select_option_strike(chain["oc"], float(chain["last_price"]), side, itm)
        security_id = str(chain["oc"][strike][side]["security_id"])
        if config.INDEX_SYMBOL == "SENSEX":
            metadata = paper.resolve_option_metadata(
                self.master, security_id, config.INDEX_SYMBOL, expected_expiry=expiry,
                expected_strike=float(strike), expected_option_type=side.upper(),
            )
        else:
            metadata = paper.option_contract_metadata(
                self.master, security_id, config.INDEX_SYMBOL, expiry=expiry,
                strike=float(strike), option_type=side,
            )
        return {
            "security_id": security_id, "expiry": expiry, "strike": float(strike),
            "side": side, "quantity": metadata["lot_size"] * config.NUM_LOTS,
            "lot_size": metadata["lot_size"], "max_spread_bps": spread,
        }


class Ledger:
    def __init__(self, path, now, risk=None):
        self.path = Path(path)
        self.risk = risk
        self.risk_error = None
        self.state = {
            "mode": MODE, "index": config.INDEX_SYMBOL, "date": now.date().isoformat(),
            "live_orders_enabled": False, "positions": {key: None for key in SETUPS},
            "last_bar": {key: None for key in SETUPS}, "closed_trades": [],
        }
        if self.path.exists():
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            if (
                saved.get("mode") != MODE or saved.get("index") != config.INDEX_SYMBOL
                or saved.get("date") != now.date().isoformat()
                or saved.get("live_orders_enabled") is not False
                or set(saved.get("positions", {})) != set(SETUPS)
                or set(saved.get("last_bar", {})) != set(SETUPS)
                or not isinstance(saved.get("closed_trades"), list)
            ):
                raise ValueError("Bollinger state is invalid; reconciliation required")
            for position in saved["positions"].values():
                if position is not None:
                    self.validate_position(position, now)
            for trade in saved["closed_trades"]:
                self.number(trade["gross_pnl"])
                exited = datetime.fromisoformat(trade["exit_time"])
                if exited.utcoffset() is None or exited > now:
                    raise ValueError("Invalid Bollinger exit timestamp")
            for stamp in saved["last_bar"].values():
                if stamp is not None:
                    observed = datetime.fromisoformat(stamp)
                    if observed.utcoffset() is None or observed > now:
                        raise ValueError("Invalid Bollinger bar timestamp")
            self.state = saved

    def sync_risk(self, now, stopped=False):
        if self.risk is None:
            return
        try:
            self.risk.sync(config.INDEX_SYMBOL, self.state, now, stopped=stopped)
            self.risk_error = None
        except (ValueError, RuntimeError) as error:
            self.risk_error = str(error)
            self.event("RISK_STATE_UNAVAILABLE", reason=str(error), entries_frozen=True,
                       protective_exits_eligible=True)

    @staticmethod
    def number(value):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError("Invalid Bollinger numeric value")
        return value

    @classmethod
    def validate_position(cls, position, now):
        for key in ("entry_price", "stop", "target", "quantity", "lot_size"):
            cls.number(position[key])
        for key in ("bid_peak", "bid_trough"):
            if position[key] is not None:
                cls.number(position[key])
        if (
            position["side"] not in {"ce", "pe"} or position["quantity"] <= 0
            or not isinstance(position["quantity"], int)
            or not isinstance(position["lot_size"], int)
            or position["lot_size"] <= 0 or position["quantity"] % position["lot_size"]
            or not 0 < position["stop"] < position["entry_price"] < position["target"]
            or not str(position["security_id"]).isascii()
            or not str(position["security_id"]).isdigit()
        ):
            raise ValueError("Invalid Bollinger position")
        entered = datetime.fromisoformat(position["entry_time"])
        if (
            entered.utcoffset() is None or entered > now
            or entered.astimezone(paper.IST).date() != now.date()
        ):
            raise ValueError("Invalid Bollinger entry timestamp")

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=".bb-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self.state, handle, allow_nan=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(name, self.path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def event(self, event, **fields):
        record = {"event": event, "index": config.INDEX_SYMBOL, "mode": MODE,
                  "observed_at": datetime.now(paper.IST).isoformat(), **fields}
        line = json.dumps(record, allow_nan=False)
        print(line, flush=True)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix(".jsonl").open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    def entry_allowed(self, now):
        if self.risk is not None:
            if self.risk_error is not None:
                return False
            try:
                self.risk.check(now)
            except (ValueError, RuntimeError) as error:
                self.event("SHARED_RISK_ENTRY_BLOCKED", reason=str(error))
                return False
        if self.state.get("entry_frozen", False):
            return False
        if any(position and position.get("pending_exit") for position in self.state["positions"].values()):
            return False
        window = object.__new__(paper.PaperLive)
        if not window.entry_window_open(now) or paper.weekly_option_entry_cutoff_active(config.INDEX_SYMBOL, now):
            return False
        trades = self.state["closed_trades"]
        if sum(item["gross_pnl"] for item in trades) <= -config.MAX_DAILY_LOSS:
            return False
        losing = [item for item in trades if item["gross_pnl"] < 0]
        if losing and (now - datetime.fromisoformat(losing[-1]["exit_time"])).total_seconds() < config.PAPER_LIVE_LOSS_COOLDOWN_SECONDS:
            return False
        streak = 0
        for item in reversed(trades):
            if item["gross_pnl"] >= 0:
                break
            streak += 1
        if config.PAPER_LIVE_MAX_CONSECUTIVE_LOSSES and streak >= config.PAPER_LIVE_MAX_CONSECUTIVE_LOSSES:
            return False
        limit = getattr(config, "PAPER_LIVE_MAX_TRADES_PER_DAY", 0)
        return not limit or len(trades) + sum(p is not None for p in self.state["positions"].values()) < limit

    def monitor(self, broker, now, force=None):
        for setup, position in self.state["positions"].items():
            if position is None:
                continue
            reason = (
                "DAILY_CUTOFF" if now >= trading_deadline(now, config.TRADING_END_TIME)
                else force or position.get("pending_exit")
            )
            if reason:
                position["pending_exit"] = reason
                self.save()
            try:
                bid, details = broker.quote(position, "sell")
                self.number(bid)
                if bid <= 0:
                    raise ValueError("Invalid executable sell bid")
            except (ValueError, RuntimeError, requests.RequestException) as error:
                position["quote_unavailable"] = True
                if reason:
                    self.state["entry_frozen"] = True
                    self.state["status"] = "OPEN_POSITION_UNPRICED"
                self.save()
                self.event("EXIT_UNPRICED", setup=setup, reason=getattr(error, "reason", type(error).__name__),
                           operator_alert=True, entries_frozen=bool(reason))
                continue
            now = datetime.now(paper.IST)
            position.update(last_valid_bid=bid, last_quote_at=now.isoformat(), quote_unavailable=False)
            if now >= trading_deadline(now, config.TRADING_END_TIME):
                reason = "DAILY_CUTOFF"
            position["bid_peak"] = bid if position["bid_peak"] is None else max(position["bid_peak"], bid)
            position["bid_trough"] = bid if position["bid_trough"] is None else min(position["bid_trough"], bid)
            held = (now - datetime.fromisoformat(position["entry_time"])).total_seconds()
            if not reason:
                reason = "STOP_LOSS" if bid <= position["stop"] else "TARGET" if bid >= position["target"] else None
            if not reason and held >= config.MAX_POSITION_HOLD_MINUTES * 60:
                extension = config.PAPER_LIVE_PROMISING_HOLD_MAX_SECONDS
                if not extension or held >= extension or bid <= position["entry_price"]:
                    reason = "MAX_HOLD"
            if reason:
                pnl = round((bid - position["entry_price"]) * position["quantity"], 2)
                trade = {
                    **position, "setup": setup, "exit_time": now.isoformat(),
                    "exit_price": bid, "exit_quote": details, "exit_reason": reason,
                    "gross_pnl": pnl, "net_pnl": None,
                    "sampled_bid_mfe_points": max(0.0, position["bid_peak"] - position["entry_price"]),
                    "sampled_bid_mae_points": max(0.0, position["entry_price"] - position["bid_trough"]),
                    "MFE": "NOT_OBSERVED", "MAE": "NOT_OBSERVED",
                    "tick_slippage": "NOT_OBSERVED", "modeled_slippage": "NOT_OBSERVED",
                    "broker_confirmed_fill": "NOT_OBSERVED", "estimated_fees": "UNVERIFIED",
                    "contract_note_fees": "UNVERIFIED",
                    "fee_components": {key: "UNVERIFIED" for key in
                                       ("brokerage", "exchange", "sebi", "gst", "stamp_duty", "stt")},
                }
                self.state["closed_trades"].append(trade)
                self.state["positions"][setup] = None
                if not any(self.state["positions"].values()):
                    self.state["entry_frozen"] = False
                self.state["last_bar"][setup] = self.current_bar(now).isoformat()
                self.save()
                self.event("PAPER_EXIT", setup=setup, reason=reason, gross_pnl=pnl)
            else:
                self.save()
                self.event("POSITION_QUOTE", setup=setup, quote=details)
        self.sync_risk(datetime.now(paper.IST))

    @staticmethod
    def current_bar(now):
        return now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0) - timedelta(minutes=5)

    def evaluate(self, bars, broker, now, allow_entries=True):
        stamp = bars.index[-1].to_pydatetime()
        bar = bars.iloc[-1]
        source = bar["bar_source"]
        if source != "LIVE_STREAM" or now >= trading_deadline(now, config.TRADING_END_TIME):
            if source not in {"LIVE_STREAM", "WARMUP_HISTORICAL", "POST_CUTOFF_OBSERVATION"}:
                raise ValueError("Unknown Bollinger bar provenance")
            self.state["last_observed_bar"] = stamp.isoformat()
            self.save()
            self.event("POST_CUTOFF_OBSERVATION" if source != "WARMUP_HISTORICAL" else "WARMUP_OBSERVATION",
                       bar_time=stamp.isoformat(), bar_source=source, entry_eligible=False,
                       active_trading=False, flatten_confirmed=False,
                       indicators={key: float(bar[key]) if math.isfinite(float(bar[key])) else "NOT_OBSERVED"
                                   for key in ("Close", "middle", "upper", "lower", "ma50")})
            return
        if stamp.tzinfo is None or not stamp + timedelta(minutes=5) <= now < stamp + timedelta(minutes=10):
            raise ValueError("Stale or incomplete Bollinger evaluation bar")
        for setup in SETUPS:
            previous = self.state["last_bar"][setup]
            if previous is not None and stamp <= datetime.fromisoformat(previous):
                continue
            self.state["last_bar"][setup] = stamp.isoformat()
            self.save()
            values = {key: float(bar[key]) if math.isfinite(float(bar[key])) else "NOT_OBSERVED"
                      for key in ("Close", "middle", "upper", "lower", "ma50")}
            side = entry_signal(setup, bar)
            self.event("BAR_EVALUATED", setup=setup, bar_time=stamp.isoformat(),
                       completed_bars=len(bars), bar_source=source, transport="REST_POLL",
                       active_trading=allow_entries,
                       entry_eligible=allow_entries and self.entry_allowed(now),
                       signal=side, indicators=values)
            position = self.state["positions"][setup]
            if position is not None:
                if ma_exit(setup, position["side"], bar):
                    position["pending_exit"] = "MA20" if setup == "reversal" else "MA50"
                    self.save()
                if side:
                    self.event("SIGNAL_SKIPPED", setup=setup, reason="POSITION_OPEN")
                continue
            if side is None:
                self.event("SIGNAL_SKIPPED", setup=setup, reason="WARMUP_OR_NO_SIGNAL")
                continue
            if not allow_entries or not self.entry_allowed(now):
                self.event("SIGNAL_SKIPPED", setup=setup, reason="ENTRY_GATE")
                continue
            try:
                position = broker.contract(side, now)
                for trade in reversed(self.state["closed_trades"]):
                    if trade["security_id"] == position["security_id"] and trade["exit_reason"] == "STOP_LOSS":
                        elapsed = (now - datetime.fromisoformat(trade["exit_time"])).total_seconds()
                        if elapsed < config.PAPER_LIVE_STOP_COOLDOWN_SECONDS:
                            raise ValueError("Stopped-contract cooldown active")
                        break
                ask, details = broker.quote(position, "buy")
                after = datetime.now(paper.IST)
                if not self.entry_allowed(after) or not stamp + timedelta(minutes=5) <= after < stamp + timedelta(minutes=10):
                    raise ValueError("Entry gate changed during quote acquisition")
                self.number(ask)
                if ask <= config.STOP_LOSS_POINTS or config.TARGET_POINTS <= 0:
                    raise ValueError("Invalid option stop or target")
                position.update(
                    entry_price=ask, entry_time=after.isoformat(), entry_quote=details,
                    entry_bar=stamp.isoformat(), stop=ask - config.STOP_LOSS_POINTS,
                    target=ask + config.TARGET_POINTS,
                    bid_peak=None, bid_trough=None, fill_model="observed_depth_paper_only",
                    trade_id=f"{config.INDEX_SYMBOL}:{setup}:{stamp.isoformat()}",
                )
                self.validate_position(position, after)
                if self.risk is not None:
                    position.update(last_valid_bid=details["executable_bid"],
                                    last_quote_at=after.isoformat(), quote_unavailable=False)
                    position.update(self.risk.reserve(config.INDEX_SYMBOL, position, after))
            except (ValueError, RuntimeError, requests.RequestException) as error:
                self.event("ENTRY_REJECTED", setup=setup, reason=str(error) if isinstance(error, RiskError)
                           else getattr(error, "reason", type(error).__name__))
                continue
            self.state["positions"][setup] = position
            self.save()
            self.sync_risk(after)
            self.event("PAPER_ENTRY", setup=setup, side=side, quote=details, quantity=position["quantity"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="One read-only live-bar evaluation; no entries")
    parser.add_argument("--max-cycles", type=int, default=0, help="Bounded operator-run PAPER check")
    args = parser.parse_args(argv)
    if args.max_cycles < 0:
        parser.error("--max-cycles cannot be negative")
    if not enabled() and not args.check:
        print("BB_DISABLED PAPER_BB_ENABLED=false; no broker requests", flush=True)
        return 0
    check_guards()
    now = datetime.now(paper.IST)
    directory = Path(__file__).resolve().parent / "artifacts" / config.INDEX_SYMBOL / "bb_paper"
    if args.check:
        directory = directory / "checks"
    with paper.session_lock(directory):
        for path in directory.glob("bb_paper_*.json"):
            saved = json.loads(path.read_text(encoding="utf-8"))
            if saved.get("date") != now.date().isoformat() and any(saved["positions"].values()):
                raise ValueError("Previous-day Bollinger position requires reconciliation")
        path = directory / f"bb_paper_{now:%Y%m%d}.json"
        ledger = Ledger(path, now, RiskCoordinator.from_env() if risk_enabled() and not args.check else None)
        if args.check and any(ledger.state["positions"].values()):
            raise ValueError("A read-only check cannot manage saved positions")
        ledger.state["run_kind"] = "READ_ONLY_CHECK" if args.check else "PAPER_TRADING"
        ledger.save()
        stopping = False

        def stop(_signum, _frame):
            nonlocal stopping
            stopping = True

        signal.signal(signal.SIGINT, stop)
        signal.signal(signal.SIGTERM, stop)
        broker = Broker()
        cycles = failures = 0
        seed_ready = not warmup_enabled()
        try:
            ledger.sync_risk(datetime.now(paper.IST))
            while not stopping:
                now = datetime.now(paper.IST)
                if not args.check:
                    ledger.monitor(broker, now)
                if now >= trading_deadline(now, config.TRADING_END_TIME) and not args.check:
                    ledger.event("CUTOFF_REACHED", entry_eligible=False,
                                 unresolved_positions=sum(p is not None for p in ledger.state["positions"].values()))
                    break
                try:
                    if not seed_ready:
                        seed = broker.warmup(now)
                        if len(seed) < 50:
                            raise ValueError("Historical warm-up is not ready")
                        ready_at = datetime.now(paper.IST).isoformat()
                        ledger.event("WARMUP_READY", bar_source="WARMUP_HISTORICAL",
                                     warmup_bars_loaded=len(seed), sma20_ready_at=ready_at,
                                     sma50_ready_at=ready_at, last_warmup_bar=seed.index[-1].isoformat(),
                                     simulated_trades=0)
                        seed_ready = True
                    now = datetime.now(paper.IST)
                    first_bar_ready = datetime.combine(
                        now.date(), paper.START, tzinfo=paper.IST,
                    ) + timedelta(minutes=5)
                    if not args.check and now < first_bar_ready:
                        ledger.event("PREOPEN_WAIT", first_completed_bar_at=first_bar_ready.isoformat(),
                                     entry_eligible=False, protective_exits_eligible=True)
                        cycles += 1
                        if args.max_cycles and cycles >= args.max_cycles:
                            break
                        time.sleep(min(5, (first_bar_ready - now).total_seconds()))
                        continue
                    bars = broker.bars(now, observation_only=args.check and now >= trading_deadline(now, config.TRADING_END_TIME))
                    ledger.evaluate(bars, broker, datetime.now(paper.IST), allow_entries=not args.check)
                    failures = 0
                except (ValueError, RuntimeError, requests.RequestException) as error:
                    failures += 1
                    ledger.event("DATA_REJECTED" if seed_ready else "WARMUP_DEGRADED",
                                 endpoint="/charts/intraday", attempt=failures, reason=type(error).__name__,
                                 warmup_bars_loaded=0 if not seed_ready else "ALREADY_LOADED",
                                 entries_frozen=True, protective_exits_eligible=True)
                    if failures >= 3 or args.check:
                        return 1
                if not args.check:
                    ledger.monitor(broker, datetime.now(paper.IST))
                cycles += 1
                if args.check or (args.max_cycles and cycles >= args.max_cycles):
                    break
                time.sleep(5)
        finally:
            if not args.check:
                ledger.monitor(broker, datetime.now(paper.IST), force="RUNNER_STOP")
            unresolved = any(ledger.state["positions"].values())
            ledger.state["status"] = "OBSERVATION_ONLY" if args.check else "OPEN_POSITION_UNPRICED" if unresolved else "STOPPED"
            ledger.state["flatten_status"] = "NOT_APPLICABLE_READ_ONLY" if args.check else "UNRESOLVED" if unresolved else "FLAT"
            ledger.save()
            ledger.sync_risk(datetime.now(paper.IST), stopped=not unresolved)
            broker.close()
            ledger.event("SHUTDOWN", status=ledger.state["status"], live_orders_enabled=False)
        return 1 if any(ledger.state["positions"].values()) else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, RuntimeError, KeyError, TypeError, OSError, requests.RequestException) as error:
        print(json.dumps({"event": "BB_FAILED", "index": config.INDEX_SYMBOL,
                          "reason": type(error).__name__, "live_orders_enabled": False}), flush=True)
        raise SystemExit(1) from None
