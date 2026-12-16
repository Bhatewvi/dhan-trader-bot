"""Read-only Excel and Markdown analytics for recorded long-option trades."""

import argparse
import csv
import json
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Mapping
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
INDICES = ("BANKNIFTY", "NIFTY", "SENSEX")
WORKSPACES = {
    "BANKNIFTY": Path(r"F:\Playwright\Finance\Working\dhan-trader-bot"),
    "NIFTY": Path(r"F:\Playwright\Finance\WorkingNIFTY\dhan-trader-bot-NIFTY"),
    "SENSEX": Path(r"F:\Playwright\Finance\WorkingSENSEX\dhan-trader-bot-SENSEX"),
}
DEFAULT_OUTPUT = Path(__file__).resolve().parents[1] / "artifacts" / "reports"
NOT_OBSERVED = "NOT_OBSERVED"
UNVERIFIED = "UNVERIFIED"
FEE_BASIS = "ESTIMATED_DHAN_2026_SCHEDULE"
FEE_START = date(2026, 4, 1)
ZERO = Decimal("0")
CENT = Decimal("0.01")
FEE_COLUMNS = ("brokerage", "stt", "exchange", "sebi", "stamp", "gst", "total")
WINDOWS = (
    ("09:25-11:30", time(9, 25), time(11, 30)),
    ("11:30-13:30", time(11, 30), time(13, 30)),
    ("13:30-14:20", time(13, 30), time(14, 20)),
    ("14:20-15:30", time(14, 20), time(15, 30)),
)
HOLD_BUCKETS = ("<15m", "15-30m", "30-45m", "45-60m", ">60m")
Cell = str | int | bool | Decimal | None


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def number(value: object) -> Decimal | None:
    if value is None or (isinstance(value, str) and value.strip().upper() in {
        "", "NONE", "NULL", NOT_OBSERVED, UNVERIFIED,
    }):
        return None
    if isinstance(value, bool):
        raise ValueError("invalid numeric field")
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("invalid numeric field") from None
    if not result.is_finite():
        raise ValueError("non-finite numeric field")
    return result


def estimate_fees(entry: Decimal, exit_price: Decimal, quantity: int, exchange: str) -> dict[str, Decimal]:
    """Apply the requested schedule; rupee taxes and paise components use half-up."""
    if entry <= 0 or exit_price < 0 or isinstance(quantity, bool) or quantity <= 0 or int(quantity) != quantity:
        raise ValueError("invalid option turnover inputs")
    rates = {"NSE_FNO": Decimal("0.0003503"), "BSE_FNO": Decimal("0.0000325")}
    if exchange not in rates:
        raise ValueError("unsupported fee exchange")
    buy, sell = entry * quantity, exit_price * quantity
    turnover = buy + sell
    fees = {
        "brokerage": Decimal("40.00"),
        "stt": (sell * Decimal("0.0015")).quantize(Decimal("1"), rounding=ROUND_HALF_UP),
        "exchange": money(turnover * rates[exchange]),
        "sebi": money(turnover * Decimal("0.000001")),
        "stamp": (buy * Decimal("0.00003")).quantize(Decimal("1"), rounding=ROUND_HALF_UP),
    }
    fees["gst"] = money((fees["brokerage"] + fees["exchange"] + fees["sebi"]) * Decimal("0.18"))
    fees["total"] = money(sum(fees.values(), ZERO))
    return fees


def timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("missing timestamp")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("invalid timestamp") from None
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError("timestamp timezone not observed")
    return result.astimezone(IST)


def session_bucket(value: datetime) -> str:
    local = value.astimezone(IST).time()
    return next((name for name, start, end in WINDOWS if start <= local < end), "OUTSIDE_WINDOWS")


def hold_bucket(seconds: Decimal) -> str:
    minutes = seconds / 60
    return (
        "<15m" if minutes < 15 else "15-30m" if minutes < 30 else
        "30-45m" if minutes < 45 else "45-60m" if minutes <= 60 else ">60m"
    )


def object_dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def first(row: dict, *names: str) -> object:
    return next((row[name] for name in names if row.get(name) is not None), None)


@dataclass
class Trade:
    index: str
    entry_time: datetime
    exit_time: datetime
    entry_price: Decimal
    exit_price: Decimal
    quantity: int
    gross_pnl: Decimal
    source: str
    security_id: str = NOT_OBSERVED
    side: str = NOT_OBSERVED
    strike: Decimal | None = None
    expiry: str = NOT_OBSERVED
    exit_reason: str = NOT_OBSERVED
    observations: dict[str, Cell] = field(default_factory=dict)
    fees: dict[str, Decimal] | None = None
    nominal_stop: Decimal | None = None
    spread_points: Decimal | None = None
    spread_bps: Decimal | None = None
    itm_steps: Decimal | None = None
    sources: list[str] = field(default_factory=list)

    @property
    def points(self) -> Decimal:
        return self.exit_price - self.entry_price

    @property
    def hold_seconds(self) -> Decimal:
        return Decimal(str((self.exit_time - self.entry_time).total_seconds()))

    @property
    def estimated_net(self) -> Decimal | None:
        return money(self.gross_pnl - self.fees["total"]) if self.fees is not None else None

    @property
    def overshoot(self) -> Decimal | None:
        if self.exit_reason != "STOP_LOSS" or self.nominal_stop is None:
            return None
        return max(ZERO, -self.points - self.nominal_stop)

    def identity(self) -> tuple | None:
        if self.security_id == NOT_OBSERVED:
            return None
        return (
            self.index, self.security_id, self.entry_time, self.exit_time,
            self.quantity, self.entry_price, self.exit_price,
        )

    def ledger(self) -> dict[str, Cell]:
        row: dict[str, Cell] = {
            "entry_time_ist": self.entry_time.isoformat(), "exit_time_ist": self.exit_time.isoformat(),
            "index": self.index, "security_id": self.security_id, "strike": self.strike,
            "expiry": self.expiry, "side": self.side, "quantity": self.quantity,
            "hold_minutes": money(self.hold_seconds / 60), "session_window": session_bucket(self.entry_time),
            "hold_bucket": hold_bucket(self.hold_seconds), "entry_price": self.entry_price,
            "exit_price": self.exit_price, "exit_reason": self.exit_reason,
            "points": self.points, "gross_pnl": self.gross_pnl,
            "estimated_charges": self.fees["total"] if self.fees is not None else UNVERIFIED,
            "estimated_net_pnl": self.estimated_net if self.estimated_net is not None else UNVERIFIED,
            "fee_basis": FEE_BASIS if self.fees is not None else UNVERIFIED,
            "nominal_stop_points": self.nominal_stop,
            "nominal_stop_rupees": money(self.nominal_stop * self.quantity) if self.nominal_stop is not None else None,
            "stop_overshoot_points": self.overshoot,
            "stop_overshoot_rupees": money(self.overshoot * self.quantity) if self.overshoot is not None else None,
            "actual_stop_exit_loss_points": max(ZERO, -self.points) if self.exit_reason == "STOP_LOSS" else None,
            "actual_stop_exit_loss_rupees": money(max(ZERO, -self.points) * self.quantity)
            if self.exit_reason == "STOP_LOSS" else None,
            "entry_spread_points": self.spread_points, "entry_spread_bps": self.spread_bps,
            "itm_steps": self.itm_steps, **self.observations,
            "source": "; ".join(self.sources or [self.source]),
        }
        row.update({f"estimated_{key}": self.fees[key] if self.fees is not None else UNVERIFIED
                    for key in FEE_COLUMNS})
        return row


def normalize_trade(row: dict, index: str | None, source: str, notes: list[str]) -> Trade:
    def optional(value: object, label: str) -> Decimal | None:
        try:
            return number(value)
        except ValueError:
            notes.append(f"{source}: invalid optional {label}; {NOT_OBSERVED}")
            return None

    entry_time = timestamp(first(row, "entry_time", "entry_timestamp"))
    exit_time = timestamp(first(row, "exit_time", "exit_timestamp"))
    if exit_time < entry_time:
        raise ValueError("exit precedes entry")
    entry = number(first(row, "entry_price", "buy_price"))
    exit_price = number(first(row, "exit_price", "sell_price"))
    quantity = number(first(row, "quantity", "qty"))
    if entry is None or exit_price is None or quantity is None:
        raise ValueError("required fill fields not observed")
    if entry <= 0 or exit_price < 0 or quantity <= 0 or quantity != quantity.to_integral_value():
        raise ValueError("invalid recorded fill")
    if str(row.get("position_side", "")).upper() in {"SHORT", "SELL"}:
        raise ValueError("short-option fee model unsupported")
    recorded_gross = number(first(row, "gross_pnl", "pnl"))
    derived_gross = money((exit_price - entry) * quantity)
    gross = recorded_gross if recorded_gross is not None else derived_gross
    gross_basis = "RECORDED" if recorded_gross is not None else "DERIVED_FROM_RECORDED_FILLS"
    if recorded_gross is not None and abs(recorded_gross - derived_gross) > CENT:
        gross_basis = "RECORDED_UNRECONCILED"
        notes.append(f"{source}: recorded gross differs from fill arithmetic; retained recorded gross")
    side = str(first(row, "option_side", "option_type", "side") or "").upper()
    side = {"CALL": "CE", "PUT": "PE"}.get(side, side)
    side = side if side in {"CE", "PE"} else NOT_OBSERVED
    reason = str(row.get("exit_reason") or NOT_OBSERVED).upper().replace(" ", "_")
    if not re.fullmatch(r"[A-Z0-9_]{1,40}", reason):
        reason = UNVERIFIED
    reason = {
        "SL": "STOP_LOSS", "STOPLOSS": "STOP_LOSS",
        "SESSION_END": "EOD_SQUARE_OFF", "DAILY_CUTOFF": "EOD_SQUARE_OFF",
        "SESSION_CUTOFF": "EOD_SQUARE_OFF",
    }.get(reason, reason)
    security = str(row.get("security_id") or NOT_OBSERVED)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,50}", security):
        security = NOT_OBSERVED
    controls, quote = object_dict(row.get("entry_controls")), object_dict(row.get("entry_quote"))
    stop_value = first(controls, "stop_points")
    stop = optional(stop_value if stop_value is not None else row.get("stop_loss_points"), "stop points")
    initial_stop = optional(row.get("initial_stop_loss"), "initial stop")
    if stop is None and initial_stop is not None:
        stop = entry - initial_stop
    if stop is not None and stop <= 0:
        notes.append(f"{source}: non-positive nominal stop; {NOT_OBSERVED}")
        stop = None
    spread_points_raw = first(row, "entry_spread_points", "spread_points")
    if spread_points_raw is None:
        spread_points_raw = quote.get("spread_points")
    spread_points = optional(spread_points_raw, "spread points")
    bid, ask = optional(quote.get("best_bid"), "best bid"), optional(quote.get("best_ask"), "best ask")
    if spread_points is None and bid is not None and ask is not None and 0 < bid <= ask:
        spread_points = ask - bid
    spread_bps = optional(first(quote, "spread_bps") if quote.get("spread_bps") is not None else
                          first(row, "entry_spread_bps", "spread_bps"), "spread bps")
    if spread_bps is None and bid is not None and ask is not None and 0 < bid <= ask:
        spread_bps = (ask - bid) * 10000 / ((ask + bid) / 2)
    if spread_points is not None and spread_points < 0:
        spread_points = None
        notes.append(f"{source}: negative spread; {NOT_OBSERVED}")
    if spread_bps is not None and spread_bps < 0:
        spread_bps = None
        notes.append(f"{source}: negative spread bps; {NOT_OBSERVED}")
    selection = object_dict(row.get("strike_selection"))
    itm_steps = optional(first(selection, "itm_steps") if selection.get("itm_steps") is not None
                         else row.get("itm_steps"), "ITM steps")
    if itm_steps is not None and itm_steps != itm_steps.to_integral_value():
        notes.append(f"{source}: non-integral ITM steps; {NOT_OBSERVED}")
        itm_steps = None
    fee_metadata = object_dict(row.get("fees"))
    reported_net = optional(row.get("net_pnl"), "reported net")
    broker_net = optional(row.get("broker_net_pnl"), "broker net")
    confirmed = row.get("broker_confirmed") is True or str(
        row.get("fee_status", fee_metadata.get("status", ""))
    ).upper() == "BROKER_CONFIRMED"
    broker_fees = optional(first(fee_metadata, "total", "total_charges") if fee_metadata else
                           row.get("fees"), "broker fees")
    indicators = object_dict(row.get("entry_indicators"))
    setup = str(first(row, "entry_setup") or controls.get("entry_setup") or NOT_OBSERVED)
    if setup != NOT_OBSERVED and not re.fullmatch(r"[A-Za-z0-9_+.-]{1,60}", setup):
        setup = UNVERIFIED
    def quote_age(label: str, observed: datetime) -> tuple[Decimal | None, str]:
        details = object_dict(row.get(label + "_quote"))
        age = optional(details.get("ltt_age_seconds"), label + " LTT age")
        if age is not None:
            return age, "RECORDED"
        last_trade = first(details, "last_trade_time") or row.get(label + "_last_trade_time")
        if last_trade is None:
            return None, NOT_OBSERVED
        try:
            observed = timestamp(details["observed_at"]) if details.get("observed_at") else observed
            return Decimal(str((observed - timestamp(last_trade)).total_seconds())), "DERIVED_FROM_RECORDED_TIMESTAMPS"
        except ValueError:
            notes.append(f"{source}: invalid optional {label} quote timestamp; {NOT_OBSERVED}")
            return None, NOT_OBSERVED

    entry_age, entry_age_basis = quote_age("entry", entry_time)
    exit_age, exit_age_basis = quote_age("exit", exit_time)
    observations: dict[str, Cell] = {
        "gross_basis": gross_basis, "gross_reconciliation_delta": money(gross - derived_gross),
        "reported_net_pnl": reported_net,
        "broker_net_pnl": (broker_net if broker_net is not None else reported_net)
        if confirmed and (broker_net is not None or reported_net is not None) else UNVERIFIED,
        "broker_fees": broker_fees if confirmed and broker_fees is not None else UNVERIFIED,
        "broker_net_status": "BROKER_CONFIRMED" if confirmed and
        (broker_net is not None or reported_net is not None) else UNVERIFIED,
        "broker_fee_status": "BROKER_CONFIRMED" if confirmed and broker_fees is not None else UNVERIFIED,
        "leg_count": len(row.get("tranches", [])) if isinstance(row.get("tranches"), list) else 1,
        "blended_average_price": optional(row.get("blended_average_price"), "blended average price"),
        "pyramid_enabled": bool(controls.get("pyramid_enabled", False)),
        "entry_setup": setup,
        "mfe_points": optional(row.get("mfe_points"), "MFE"),
        "mae_points": optional(row.get("mae_points"), "MAE"),
        "entry_ema": optional(first(indicators, "ema_9", "ema"), "EMA"),
        "entry_rsi": optional(indicators.get("rsi"), "RSI"),
        "entry_vwap": optional(indicators.get("vwap"), "VWAP"),
        "entry_signal_close": optional(indicators.get("close"), "signal close"),
        "entry_ltt_age_seconds": entry_age, "entry_ltt_age_basis": entry_age_basis,
        "exit_ltt_age_seconds": exit_age, "exit_ltt_age_basis": exit_age_basis,
        "exit_spread_bps": optional(object_dict(row.get("exit_quote")).get("spread_bps"), "exit spread"),
        "entry_futures_atr": optional(indicators.get("futures_atr") if indicators.get("futures_atr") is not None
                                      else controls.get("futures_atr"), "ATR"),
    }
    exchange = "BSE_FNO" if index == "SENSEX" else "NSE_FNO"
    fees = estimate_fees(entry, exit_price, int(quantity), exchange) if (
        index in INDICES and entry_time.date() >= FEE_START
    ) else None
    if index in INDICES and fees is None:
        notes.append(f"{source}: trade predates supplied April 2026 fee schedule; fees {UNVERIFIED}")
    expiry = str(first(row, "expiry", "contract_expiry") or NOT_OBSERVED)
    if expiry != NOT_OBSERVED:
        try:
            date.fromisoformat(expiry)
        except ValueError:
            expiry = NOT_OBSERVED
    return Trade(
        index or NOT_OBSERVED, entry_time, exit_time, entry, exit_price, int(quantity), money(gross), source,
        security, side, optional(row.get("strike"), "strike"), expiry, reason, observations,
        fees, stop, spread_points, spread_bps, itm_steps,
    )


@dataclass
class ReportData:
    trades: list[Trade] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    duplicates: int = 0
    excluded: int = 0
    unknown_index: int = 0
    open_positions: int = 0
    rejections: Counter = field(default_factory=Counter)


def recorded_index(row: dict, metadata: dict, relative: Path) -> str | None:
    candidates = [first(row, "index_symbol", "index"), metadata.get("index_symbol")]
    candidates += [part.upper() for part in relative.parts[:-1] if part.upper() in INDICES]
    values = {str(value).upper() for value in candidates if value is not None}
    if values - set(INDICES) or len(values) > 1:
        raise ValueError("conflicting or unsupported recorded index")
    return next(iter(values), None)


def scan_artifacts(
    workspaces: Mapping[str, Path] | None = None, start: date | None = None,
    end: date | None = None, index: str = "ALL",
) -> ReportData:
    workspaces = WORKSPACES if workspaces is None else workspaces
    result = ReportData()
    candidates: list[Trade] = []
    seen_rejections: set[tuple] = set()
    found_directory = False
    for workspace, root in workspaces.items():
        directory = root / "artifacts"
        if not directory.is_dir():
            result.notes.append(f"{workspace}: artifact directory unavailable")
            continue
        found_directory = True
        for path in sorted(directory.rglob("*")):
            relative = path.relative_to(directory)
            if not path.is_file() or path.is_symlink() or any(
                part.lower() in {"reports", "research"} for part in relative.parts[:-1]
            ) or path.name.startswith("trade_report_"):
                continue
            source = workspace + "/" + relative.as_posix()
            suffix = path.suffix.lower()
            if suffix == ".log" and path.name.startswith("paper_runner_"):
                try:
                    raw = path.read_bytes()
                    text = raw.decode("utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
                except (OSError, UnicodeError):
                    result.notes.append(f"{source}: unreadable rejection log; coverage {UNVERIFIED}")
                    continue
                for line_number, line in enumerate(text.splitlines(), 1):
                    if "PAPER_QUOTE_REJECTED " not in line:
                        continue
                    try:
                        payload = json.loads(line.split("PAPER_QUOTE_REJECTED ", 1)[1])
                        observed = timestamp(payload.get("local_time_ist"))
                        if (start and observed.date() < start) or (end and observed.date() > end):
                            continue
                        log_index = recorded_index({}, {}, relative)
                        if log_index is None or (index != "ALL" and index != log_index):
                            continue
                        reason = str(payload.get("reason", ""))
                        repeats = number(payload.get("suppressed_repeats", 0))
                        if (not re.fullmatch(r"[A-Z0-9_]{1,40}", reason) or repeats is None
                                or repeats < 0 or repeats != repeats.to_integral_value()):
                            raise ValueError("invalid rejection record")
                        key = (log_index, observed, reason, str(payload.get("security_id")), repeats)
                        if key not in seen_rejections:
                            result.rejections[(log_index, reason)] += 1 + int(repeats)
                            seen_rejections.add(key)
                    except (ValueError, TypeError, AttributeError):
                        result.notes.append(
                            f"{source}:{line_number}: invalid/incomplete rejection record; coverage {UNVERIFIED}"
                        )
                continue
            metadata: dict = {}
            try:
                if suffix == ".json" and (path.name.startswith("paper_live_") or path.stem in {
                    "paper_end_summary", "trades", "closed_trades", "trade_log",
                }):
                    data = json.loads(path.read_text(encoding="utf-8-sig"))
                    metadata = object_dict(data)
                    rows = first(metadata, "closed_trades", "trades") if metadata else data
                    if not isinstance(rows, list):
                        result.notes.append(f"{source}: aggregate/non-ledger JSON excluded")
                        continue
                    if metadata.get("open_position"):
                        result.open_positions += 1
                elif suffix == ".csv" and path.stem.startswith(("trades", "trade_", "closed_trades")):
                    with path.open(encoding="utf-8-sig", newline="") as stream:
                        rows = [{str(key).strip().lower().replace(" ", "_"): value
                                 for key, value in row.items()} for row in csv.DictReader(stream)]
                else:
                    continue
            except (OSError, UnicodeError, ValueError, csv.Error):
                result.notes.append(f"{source}: unreadable/malformed artifact excluded")
                result.excluded += 1
                continue
            for position, row in enumerate(rows, 1):
                origin = f"{source}#{position}"
                try:
                    if not isinstance(row, dict):
                        raise ValueError("trade record is not an object")
                    entry = timestamp(first(row, "entry_time", "entry_timestamp"))
                    if (start and entry.date() < start) or (end and entry.date() > end):
                        continue
                    symbol = recorded_index(row, metadata, relative)
                    if index != "ALL" and symbol is not None and symbol != index:
                        continue
                    candidates.append(normalize_trade(row, symbol, origin, result.notes))
                except ValueError as error:
                    result.excluded += 1
                    result.notes.append(f"{origin}: {error}; excluded")
    if not found_directory:
        raise ValueError("no artifact directories available")
    unique: dict[tuple, Trade] = {}
    for trade in sorted(candidates, key=lambda item: (item.index == NOT_OBSERVED, item.source)):
        identity = trade.identity()
        if identity is not None and identity in unique:
            original = unique[identity]
            result.duplicates += 1
            original.sources.append(trade.source)
            if (original.gross_pnl, original.observations) != (trade.gross_pnl, trade.observations):
                result.notes.append(f"{trade.source}: duplicate fills with differing metadata; first record retained")
            continue
        trade.sources = [trade.source]
        if identity is not None:
            unique[identity] = trade
        if trade.index == NOT_OBSERVED:
            result.unknown_index += 1
            result.excluded += 1
            result.notes.append(f"{trade.source}: INDEX={NOT_OBSERVED}; excluded, not assigned from workspace name")
        else:
            result.trades.append(trade)
    result.trades.sort(key=lambda item: (item.entry_time, item.exit_time, item.index, item.security_id))
    return result


def average(values: list[Decimal]) -> Decimal | None:
    return money(sum(values, ZERO) / len(values)) if values else None


def summarize(trades: list[Trade]) -> dict[str, Cell]:
    wins = [trade for trade in trades if trade.gross_pnl > 0]
    losses = [trade for trade in trades if trade.gross_pnl < 0]
    gross_win = sum((trade.gross_pnl for trade in wins), ZERO)
    gross_loss = -sum((trade.gross_pnl for trade in losses), ZERO)
    gross = sum((trade.gross_pnl for trade in trades), ZERO)
    equity, peak, drawdown = ZERO, ZERO, ZERO
    streak = max_streak = 0
    for trade in sorted(trades, key=lambda item: (item.exit_time, item.entry_time, item.index, item.security_id)):
        equity += trade.gross_pnl
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
        streak = streak + 1 if trade.gross_pnl < 0 else 0
        max_streak = max(max_streak, streak)
    complete_fees = all(trade.fees is not None for trade in trades)
    charges = sum((trade.fees["total"] for trade in trades if trade.fees is not None), ZERO)
    return {
        "trades": len(trades), "wins": len(wins), "losses": len(losses),
        "breakeven": len(trades) - len(wins) - len(losses),
        "win_rate_percent": money(Decimal(len(wins) * 100) / len(trades)) if trades else None,
        "gross_pnl": gross, "estimated_charges": charges if complete_fees else UNVERIFIED,
        "estimated_net_pnl": money(gross - charges) if complete_fees else UNVERIFIED,
        "fee_coverage": f"{sum(trade.fees is not None for trade in trades)}/{len(trades)}",
        "profit_factor": money(gross_win / gross_loss) if gross_loss else ("INFINITE" if gross_win else None),
        "gross_expectancy": money(gross / len(trades)) if trades else None,
        "estimated_net_expectancy": money((gross - charges) / len(trades)) if complete_fees and trades else None,
        "average_win_rupees": average([trade.gross_pnl for trade in wins]),
        "average_win_points": average([trade.points for trade in wins]),
        "average_loss_rupees": average([trade.gross_pnl for trade in losses]),
        "average_loss_points": average([trade.points for trade in losses]),
        "largest_win": max((trade.gross_pnl for trade in wins), default=None),
        "largest_loss": min((trade.gross_pnl for trade in losses), default=None),
        "max_drawdown_rupees": drawdown, "max_consecutive_losses": max_streak,
    }


def setup_breakdowns(trades: list[Trade]) -> list[dict[str, Cell]]:
    grouped: dict[tuple[str, str], list[Trade]] = defaultdict(list)
    for trade in trades:
        setup = trade.observations.get("entry_setup", NOT_OBSERVED)
        grouped[(trade.index, str(setup or NOT_OBSERVED))].append(trade)

    rows = []
    for (index, setup), group in sorted(grouped.items()):
        wins = [trade for trade in group if trade.gross_pnl > 0]
        losses = [trade for trade in group if trade.gross_pnl < 0]
        fees_complete = all(trade.fees is not None for trade in group)
        costs = [trade.fees["total"] for trade in group if trade.fees is not None]
        avg_cost = average(costs) if fees_complete else UNVERIFIED
        net_values = [trade.estimated_net for trade in group]
        if fees_complete:
            net_wins = [value for value in net_values if value is not None and value > 0]
            net_losses = [value for value in net_values if value is not None and value < 0]
            net_equity = peak = drawdown = ZERO
            for value in sorted(
                zip(group, net_values),
                key=lambda pair: (pair[0].exit_time, pair[0].entry_time, pair[0].security_id),
            ):
                net_equity += value[1] or ZERO
                peak = max(peak, net_equity)
                drawdown = max(drawdown, peak - net_equity)
            avg_net_win = average(net_wins) if net_wins else NOT_OBSERVED
            avg_net_loss = average(net_losses) if net_losses else NOT_OBSERVED
            net_win_rate: Cell = money(Decimal(len(net_wins) * 100) / len(group))
            net_expectancy = average([value for value in net_values if value is not None])
            net_drawdown: Cell = drawdown
        else:
            avg_net_win = avg_net_loss = net_win_rate = net_expectancy = net_drawdown = UNVERIFIED

        gross_win = average([trade.gross_pnl for trade in wins])
        gross_loss = average([-trade.gross_pnl for trade in losses])
        breakeven = (
            money((gross_loss + avg_cost) / (gross_win + gross_loss) * 100)
            if isinstance(avg_cost, Decimal) and gross_win is not None
            and gross_loss is not None and gross_win + gross_loss > 0
            else UNVERIFIED
        )
        spreads = [trade.spread_points for trade in group if trade.spread_points is not None]
        spread_bps = [
            trade.spread_bps for trade in group if trade.spread_bps is not None
        ]
        rows.append({
            "index": index,
            "entry_setup": setup,
            "trades": len(group),
            "win_rate_percent": money(Decimal(len(wins) * 100) / len(group)),
            "estimated_net_win_rate_percent": net_win_rate,
            "average_net_win_rupees": avg_net_win,
            "average_net_loss_rupees": avg_net_loss,
            "average_round_trip_cost_rupees": avg_cost,
            "net_expectancy_rupees": net_expectancy,
            "net_drawdown_rupees": net_drawdown,
            "average_entry_spread_points": average(spreads) if spreads else NOT_OBSERVED,
            "average_entry_spread_bps": average(spread_bps) if spread_bps else NOT_OBSERVED,
            "entry_spread_coverage": f"{len(spreads)}/{len(group)}",
            "stop_loss_frequency_percent": money(
                Decimal(sum(trade.exit_reason == "STOP_LOSS" for trade in group) * 100)
                / len(group)
            ),
            "cost_adjusted_breakeven_win_rate_percent": breakeven,
        })
    return rows


def display(value: Cell) -> str:
    if value is None:
        return NOT_OBSERVED
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value)


def markdown_table(headers: list[str], rows: list[list[Cell]]) -> str:
    def cell(value: Cell) -> str:
        return display(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |"]
    lines += ["| " + " | ".join(cell(value) for value in row) + " |" for row in rows]
    return "\n".join(lines)


def reentries_after_loss(trades: list[Trade]) -> list[tuple[Trade, Trade, Decimal]]:
    result = []
    for current in trades:
        prior = max((
            trade for trade in trades if trade is not current and trade.index == current.index
            and trade.exit_time <= current.entry_time
            and trade.exit_time.date() == current.entry_time.date()
        ), key=lambda trade: (trade.exit_time, trade.entry_time, trade.source), default=None)
        if prior is not None and prior.gross_pnl < 0:
            gap = Decimal(str((current.entry_time - prior.exit_time).total_seconds())) / 60
            result.append((prior, current, gap))
    return sorted(result, key=lambda pair: pair[1].entry_time)


def overshoot_correlation(trades: list[Trade], field_name: str) -> tuple[int, Cell]:
    pairs = [
        (trade.overshoot, value)
        for trade in trades
        if trade.overshoot is not None
        and isinstance(value := (trade.spread_bps if field_name == "entry_spread_bps"
                                 else trade.observations.get(field_name)), Decimal)
    ]
    if len(pairs) < 3:
        return len(pairs), UNVERIFIED
    xs = [x for x, _ in pairs if x is not None]
    ys = [y for _, y in pairs]
    mean_x, mean_y = sum(xs, ZERO) / len(xs), sum(ys, ZERO) / len(ys)
    xx = sum(((x - mean_x) ** 2 for x in xs), ZERO)
    yy = sum(((y - mean_y) ** 2 for y in ys), ZERO)
    if not xx or not yy:
        return len(pairs), UNVERIFIED
    covariance = sum(((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)), ZERO)
    return len(pairs), money(covariance / (xx * yy).sqrt())


def loss_diagnosis(trades: list[Trade]) -> dict[str, Cell]:
    summary = summarize(trades)
    wins = [trade for trade in trades if trade.gross_pnl > 0]
    losses = [trade for trade in trades if trade.gross_pnl < 0]
    gross_wins = sum((trade.gross_pnl for trade in wins), ZERO)
    fees = summary["estimated_charges"]
    average_win = average([trade.gross_pnl for trade in wins])
    average_loss = average([-trade.gross_pnl for trade in losses])
    observed_stops = [trade for trade in trades if trade.overshoot is not None]
    reentries = reentries_after_loss(trades)
    return {
        "trades": len(trades), "estimated_charges": fees,
        "average_fee_rupees": money(fees / len(trades)) if isinstance(fees, Decimal) and trades else UNVERIFIED,
        "fees_percent_of_gross_wins": money(fees / gross_wins * 100)
        if isinstance(fees, Decimal) and gross_wins else UNVERIFIED,
        "gross_winners_consumed_by_fees": sum(
            trade.estimated_net is not None and trade.estimated_net <= 0 for trade in wins
        ) if all(trade.estimated_net is not None for trade in wins) else UNVERIFIED,
        "gross_breakeven_win_rate_percent": money(average_loss / (average_win + average_loss) * 100)
        if average_win is not None and average_loss is not None else UNVERIFIED,
        "gross_payoff_ratio": money(average_win / average_loss)
        if average_win is not None and average_loss else UNVERIFIED,
        "known_stop_overshoot_rupees": money(sum(
            (trade.overshoot * trade.quantity for trade in observed_stops if trade.overshoot is not None), ZERO
        )) if observed_stops else NOT_OBSERVED,
        "reentries_after_loss": len(reentries),
        "reentries_within_15m": sum(gap <= 15 for _, _, gap in reentries),
        "reentry_estimated_net_pnl": summarize([current for _, current, _ in reentries])["estimated_net_pnl"],
        "midday_entries": sum(session_bucket(trade.entry_time) == "11:30-13:30" for trade in trades),
        "midday_estimated_net_pnl": summarize([
            trade for trade in trades if session_bucket(trade.entry_time) == "11:30-13:30"
        ])["estimated_net_pnl"],
        "post_1420_entries": sum(session_bucket(trade.entry_time) == "14:20-15:30" for trade in trades),
        "post_1420_estimated_net_pnl": summarize([
            trade for trade in trades if session_bucket(trade.entry_time) == "14:20-15:30"
        ])["estimated_net_pnl"],
    }


def diagnosis_markdown(data: ReportData) -> str:
    groups = {name: [trade for trade in data.trades if trade.index == name] for name in INDICES}
    groups["TOTAL"] = data.trades
    diagnostics = {name: loss_diagnosis(trades) for name, trades in groups.items()}
    sections = [
        "## Loss Root-Cause & Optimization Diagnosis",
        "Descriptive associations, not causal proof or guaranteed profits. Samples may be small, incomplete and regime-dependent; do not optimize thresholds on this sample alone.",
        markdown_table(["Diagnostic", *groups], [
            [key] + [values[key] for values in diagnostics.values()]
            for key in diagnostics["TOTAL"]
        ]),
        "Gross breakeven win rate = average gross loss / (average gross win + average gross loss). "
        "It excludes costs and uses pooled, unweighted trade rupees, not a forecast. "
        "Fees are an additional net drain; stop overshoot is ALREADY INCLUDED in gross losses, not additive. "
        "Re-entry/session subsets can overlap and must not be added together as independent loss causes.",
        "### Next observed same-index entry after a loss (same IST day)",
        markdown_table(
            ["Index", "Prior exit IST", "Next entry IST", "Gap min", "Same contract", "Same strike/side",
             "Next gross INR", "Next est net INR"],
            [[current.index, prior.exit_time.isoformat(), current.entry_time.isoformat(), money(gap),
              prior.security_id == current.security_id
              if NOT_OBSERVED not in (prior.security_id, current.security_id) else NOT_OBSERVED,
              prior.strike == current.strike and prior.side == current.side
              if prior.strike is not None and current.strike is not None
              and NOT_OBSERVED not in (prior.side, current.side) else NOT_OBSERVED,
              current.gross_pnl, current.estimated_net if current.estimated_net is not None else UNVERIFIED]
             for prior, current, gap in reentries_after_loss(data.trades)],
        ),
        "A later entry is not automatically an error. The 15-minute count is descriptive, not an enabled filter. "
        "The prior trade may be outside the selected date/index range; absence is not proof of no re-entry.",
        "### Quote observations at stop exits",
        markdown_table(["Index", "Exit IST", "Overshoot pts", "Entry spread bps", "Exit spread bps",
                        "Entry LTT age s", "Exit LTT age s"], [
            [trade.index, trade.exit_time.isoformat(), trade.overshoot, trade.spread_bps,
             trade.observations.get("exit_spread_bps"), trade.observations.get("entry_ltt_age_seconds"),
             trade.observations.get("exit_ltt_age_seconds")]
            for trade in data.trades if trade.exit_reason == "STOP_LOSS"
        ]),
        markdown_table(["Index", "Overshoot association", "Paired STOP_LOSS trades", "Pearson r"], [
            [name, label, *overshoot_correlation(trades, key)]
            for name, trades in groups.items()
            for label, key in (("Entry spread bps", "entry_spread_bps"),
                               ("Exit LTT age seconds", "exit_ltt_age_seconds"))
        ]),
        "Pearson r requires >=3 paired observations and non-zero variance; it is descriptive, not statistically "
        "validated or causal. LTT age is NOT HTTP/queue latency or depth-update age. Derived ages use recorded "
        "timestamps; negative ages reflect recorded clock differences, not negative latency. "
        "Tick-level slippage/depth-update timing: NOT_OBSERVED. Matched LTT-rejection, HTTP 429 or 10054 "
        "request-to-stop timeline: UNVERIFIED. Aggregate rejection counts cannot establish a delay cause.",
        "### Prioritized PAPER-only experiments (not deployed settings)",
        "1. Preserve stops/MAX_DAILY_LOSS. Inspect gross win rate against the observed payoff and breakeven "
        "rate before blaming fees alone. Record new entry indicators; validate on multiple out-of-sample days.",
        "2. Trial PAPER_LIVE_LOSS_COOLDOWN_SECONDS=600 or 900 and PAPER_LIVE_MAX_CONSECUTIVE_LOSSES=2 "
        "per index; compare lost winners as well as avoided losses. Existing same-contract stop cooldown remains separate.",
        "3. Trial PAPER_LIVE_EXIT_PRIORITY=true to avoid chart REST calls while holding a position. "
        "Keep sequential pacing, quote freshness/depth validation and all protective exits; never invent fills "
        "when data is rejected. This cannot guarantee stop execution at the configured level.",
        "4. The hard PAPER entry windows are 09:25-11:30 and 13:30-14:20; configured windows can only narrow them. "
        "Compare narrower windows only as separate experiments. Use the session/hold tables below; "
        "do not infer midday loss causation when no midday entries were observed.",
        "5. Compare PAPER_LIVE_ITM_STEPS=0/1/2, entry spread bps caps 15/25/40 and point caps 0.5/1/2 "
        "as separate PAPER experiments, including the disabled-filter baseline. ITM is not proven superior "
        "when its observations are missing. Include estimated costs and rejected opportunities; do not "
        "remove loss caps, widen stops or raise lots to recover losses.",
        "6. Broker contract notes/fee ledger: UNVERIFIED until explicitly confirmed. Keep the requested "
        "ESTIMATED_DHAN_2026_SCHEDULE separate from broker-confirmed net; MFE/MAE and historical "
        "entry indicators remain NOT_OBSERVED where absent.",
    ]
    return "\n\n".join(sections)


def report_markdown(data: ReportData, period: str) -> str:
    groups = {name: [trade for trade in data.trades if trade.index == name] for name in INDICES}
    groups["TOTAL"] = data.trades
    summaries = {name: summarize(trades) for name, trades in groups.items()}
    sections = [
        f"# Multi-index trade report: {period}",
        f"Generated {datetime.now(IST).isoformat()} | INR | {FEE_BASIS}",
        "## Basis and limitations",
        "- Read-only recorded long-option closed fills; no trading imports, API calls or credentials.",
        "- Rates are the USER-SUPPLIED April 2026 schedule, not verified against a broker contract note.",
        "- Assumes two executed orders: INR 20 buy + INR 20 sell. Additional orders/exercise/other levies are unverified.",
        "- STT 0.0015 sell turnover; exchange NSE 0.0003503 / BSE 0.0000325 total turnover; SEBI 0.000001 total; stamp 0.00003 buy.",
        "- STT/stamp round to whole INR half-up. Exchange/SEBI round to paise; GST is 18% of brokerage + rounded exchange + rounded SEBI, rounded to paise. Total sums displayed components.",
        "- Broker net/fees remain UNVERIFIED unless explicitly marked BROKER_CONFIRMED. Comparative estimated net is not broker-confirmed net.",
        "- Wins, losses, profit factor, drawdown and streaks use GROSS P&L. Drawdown/streaks use exit chronology from zero equity; point averages are unweighted.",
        "- Dates filter ENTRY date in IST; session windows are start-inclusive/end-exclusive. Holds: <15, [15,30), [30,45), [45,60], >60 minutes.",
        "- Missing observations are NOT_OBSERVED. No MFE/MAE is reconstructed from trailing peaks, candles or sparse quotes.",
        "- Initial stop uses recorded entry_controls.stop_points or initial_stop_loss only; mutable/legacy stop_loss is not assumed to be the configured initial stop.",
        "- Gross uses the recorded value, or explicitly labeled arithmetic from recorded fills if missing. Source flags and files are never changed.",
        "## Portfolio and per-index summary",
        markdown_table(["Index", "Trades", "Wins", "Losses", "Breakeven", "Win %", "Gross INR", "Est charges INR", "Est net INR"],
                       [[name] + [summary[key] for key in (
                           "trades", "wins", "losses", "breakeven", "win_rate_percent",
                           "gross_pnl", "estimated_charges", "estimated_net_pnl",
                       )] for name, summary in summaries.items()]),
        "### Detailed performance metrics",
        markdown_table(["Metric", *groups], [
            [key] + [summary[key] for summary in summaries.values()]
            for key in next(iter(summaries.values())) if key not in {
                "trades", "wins", "losses", "breakeven", "win_rate_percent", "gross_pnl",
                "estimated_charges", "estimated_net_pnl",
            }
        ]),
        "### Per-setup breakdown",
        "Rows are grouped by index and recorded entry setup. Net P&L, round-trip costs and "
        "drawdown use the estimated fee schedule only; broker fees and tick slippage remain "
        "UNVERIFIED/NOT_OBSERVED when not explicitly confirmed. Cost-adjusted breakeven is "
        "(L + C) / (W + L), where W and L are average gross winning/loss rupees and C is "
        "average estimated round-trip cost; it is descriptive, not a forecast.",
        markdown_table(
            ["Index", "Entry setup", "Trades", "Gross win rate (%)",
             "Estimated net win rate (%)", "Average net win INR",
             "Average net loss INR", "Average round-trip cost INR", "Net expectancy INR",
             "Net drawdown INR", "Average entry spread points", "Average entry spread bps",
             "Spread coverage", "STOP_LOSS frequency (%)",
             "Cost-adjusted breakeven win rate (%)"],
            [[row[key] for key in (
                "index", "entry_setup", "trades", "win_rate_percent",
                "estimated_net_win_rate_percent",
                "average_net_win_rupees", "average_net_loss_rupees",
                "average_round_trip_cost_rupees", "net_expectancy_rupees",
                "net_drawdown_rupees", "average_entry_spread_points",
                "average_entry_spread_bps", "entry_spread_coverage",
                "stop_loss_frequency_percent", "cost_adjusted_breakeven_win_rate_percent",
            )] for row in setup_breakdowns(data.trades)],
        ),
        "### Estimated statutory and brokerage breakdown (INR)",
        markdown_table(["Index", *FEE_COLUMNS], [
            [name] + [sum((trade.fees[key] for trade in trades if trade.fees is not None), ZERO)
                      if all(trade.fees is not None for trade in trades) else UNVERIFIED
                      for key in FEE_COLUMNS] for name, trades in groups.items()
        ]),
        diagnosis_markdown(data),
        "## Execution quality and stop-loss overshoot",
    ]
    execution_rows: list[list[Cell]] = []
    for name, trades in groups.items():
        stops = [trade for trade in trades if trade.exit_reason == "STOP_LOSS"]
        observed = [trade for trade in stops if trade.overshoot is not None]
        execution_rows.append([
            name, len(stops), len(observed),
            average([trade.overshoot for trade in observed if trade.overshoot is not None]),
            money(sum((trade.overshoot * trade.quantity for trade in observed if trade.overshoot is not None), ZERO))
            if observed else None,
            max((trade.overshoot for trade in observed if trade.overshoot is not None), default=None),
            average([trade.spread_bps for trade in trades if trade.spread_bps is not None]),
            average([trade.spread_points for trade in trades if trade.spread_points is not None]),
            f"{sum(trade.spread_bps is not None for trade in trades)}/{len(trades)}",
        ])
    sections.append(markdown_table(
        ["Index", "SL trades", "Known initial stops", "Mean overshoot pts", "Total overshoot INR",
         "Max overshoot pts", "Mean entry spread bps", "Mean spread pts", "Spread coverage"], execution_rows,
    ))
    sections += [
        "Overshoot = max(0, entry price - exit price - nominal stop points), only for STOP_LOSS. This is not a full tick-by-tick slippage/MFE/MAE audit.",
        "### Individual stop-loss diagnostics",
        markdown_table(
            ["Index", "Entry IST", "Nominal pts", "Exit loss pts", "Nominal INR",
             "Exit loss INR", "Overshoot pts", "Overshoot INR"],
            [[trade.index, trade.entry_time.isoformat(), trade.nominal_stop, max(ZERO, -trade.points),
              money(trade.nominal_stop * trade.quantity) if trade.nominal_stop is not None else None,
              money(max(ZERO, -trade.points) * trade.quantity), trade.overshoot,
              money(trade.overshoot * trade.quantity) if trade.overshoot is not None else None]
             for trade in data.trades if trade.exit_reason == "STOP_LOSS"],
        ),
        "### Exit reasons",
    ]
    reasons = sorted({"STOP_LOSS", "TARGET", "TRAILING_STOP", "EOD_SQUARE_OFF", "MAX_HOLD"} |
                     {trade.exit_reason for trade in data.trades})
    for heading, labels, classifier in (
        ("Exit reason performance", reasons, lambda trade: trade.exit_reason),
        ("ITM vs ATM", ["ATM", "ITM", "OTM", NOT_OBSERVED], lambda trade:
         NOT_OBSERVED if trade.itm_steps is None else "ATM" if trade.itm_steps == 0 else
         "ITM" if trade.itm_steps > 0 else "OTM"),
        ("IST entry windows", [name for name, _, _ in WINDOWS] + ["OUTSIDE_WINDOWS"],
         lambda trade: session_bucket(trade.entry_time)),
        ("Hold durations", list(HOLD_BUCKETS), lambda trade: hold_bucket(trade.hold_seconds)),
    ):
        rows: list[list[Cell]] = []
        for name, trades in groups.items():
            for label in labels:
                selected = [trade for trade in trades if classifier(trade) == label]
                summary = summarize(selected)
                rows.append([name, label, len(selected), summary["wins"], summary["losses"],
                             summary["gross_pnl"], summary["estimated_charges"], summary["estimated_net_pnl"]])
        sections += ["### " + heading, markdown_table(
            ["Index", "Bucket", "Trades", "Wins", "Losses", "Gross INR", "Est charges INR", "Est net INR"], rows,
        )]
    midday = sum(session_bucket(trade.entry_time) == "11:30-13:30" for trade in data.trades)
    sections += [
        f"Observed closed-trade midday entries: **{midday}**. This does not prove completeness of missing/open trades.",
        "## Trade-by-trade ledger (entry chronology, IST)",
        markdown_table(
            ["Entry IST", "Exit IST", "Index", "Contract", "Strike", "Side", "Qty", "Hold min",
             "Entry", "Exit", "Reason", "Gross INR", "Est charges INR", "Est net INR",
             "Broker net INR", "SL overshoot pts"],
            [[trade.entry_time.isoformat(), trade.exit_time.isoformat(), trade.index, trade.security_id,
              trade.strike, trade.side, trade.quantity, money(trade.hold_seconds / 60),
              trade.entry_price, trade.exit_price, trade.exit_reason, trade.gross_pnl,
              trade.fees["total"] if trade.fees is not None else UNVERIFIED,
              trade.estimated_net if trade.estimated_net is not None else UNVERIFIED,
              trade.observations["broker_net_pnl"], trade.overshoot]
             for trade in data.trades],
        ),
        "### Observation coverage",
        markdown_table(["Field", "Observed / trades"], [
            [key, ("" if any(trade.observations.get(key) is not None for trade in data.trades)
                   else NOT_OBSERVED + " ") +
             f"{sum(trade.observations.get(key) is not None for trade in data.trades)}/{len(data.trades)}"]
            for key in ("mfe_points", "mae_points", "entry_ema", "entry_rsi", "entry_futures_atr")
        ]),
        "## Recorded quote rejections",
        "UNVERIFIED coverage: only attributable artifact runner logs are scanned; "
        "workspace logs\\trading.log and other logs are not scanned. Counts are not total rejections.",
        markdown_table(["Index", "Reason", "Observed events including suppressed repeats"],
                       [[index, reason, count] for (index, reason), count in sorted(data.rejections.items())])
        if data.rejections else NOT_OBSERVED + " (no attributable rejection events in scanned artifact logs)",
        "## Data quality and exclusions",
        f"- Identical copied trade rows deduplicated: {data.duplicates}",
        f"- Excluded records/artifacts: {data.excluded}; unique unidentifiable-index trades: {data.unknown_index}",
        f"- Open-position records in all scanned source sessions (not realized trades): {data.open_positions}",
        "- Aggregate research CSVs/pickles, non-ledger summaries and generated reports are not counted as executed trades.",
        "- Duplicate rows retain the first known-index source; differing metadata is flagged. Unidentified legacy index is never guessed from the workspace name.",
        *("- " + note for note in dict.fromkeys(data.notes)),
    ]
    return "\n\n".join(sections) + "\n"


def executive_summary(data: ReportData) -> str:
    confirmed = sum(trade.observations.get("broker_fees") not in {None, UNVERIFIED}
                    for trade in data.trades)
    lines = [FEE_BASIS + f" | INR | broker fee coverage: {confirmed}/{len(data.trades)}; "
             + ("UNVERIFIED" if confirmed < len(data.trades) or not data.trades else "BROKER_CONFIRMED"),
             f"{'Index':<12} {'Trades':>6} {'Gross':>14} {'Est charges':>14} {'Est net':>14}"]
    for name in (*INDICES, "TOTAL"):
        trades = data.trades if name == "TOTAL" else [trade for trade in data.trades if trade.index == name]
        summary = summarize(trades)
        lines.append(f"{name:<12} {len(trades):>6} {display(summary['gross_pnl']):>14} "
                     f"{display(summary['estimated_charges']):>14} {display(summary['estimated_net_pnl']):>14}")
    stops = [trade for trade in data.trades if trade.overshoot is not None]
    lines.append("STOP_LOSS overshoot: " + (
        f"{len(stops)} observed; total INR {display(money(sum((trade.overshoot * trade.quantity for trade in stops if trade.overshoot is not None), ZERO)))}; "
        f"max points {display(max(trade.overshoot for trade in stops if trade.overshoot is not None))}"
        if stops else NOT_OBSERVED
    ))
    lines.append(f"Deduplicated {data.duplicates}; excluded {data.excluded} "
                 f"(unknown index {data.unknown_index}); diagnostics: {len(data.notes)}.")
    if not data.trades:
        lines.append("No attributable closed trades matched the requested period/index.")
    return "\n".join(lines)


def export_reports(data: ReportData, output: Path, period: str) -> tuple[Path, Path]:
    if __package__:
        from .trade_report_excel import build_workbook
    else:
        from trade_report_excel import build_workbook

    output.mkdir(parents=True, exist_ok=True)
    stem = "trade_report_" + datetime.now(IST).strftime("%Y%m%d_%H%M%S_%f")
    markdown_path, excel_path = output / (stem + ".md"), output / (stem + ".xlsx")
    records = [trade.ledger() for trade in data.trades]
    markdown = report_markdown(data, period)
    workbook = build_workbook(markdown, records, period)
    with excel_path.open("xb") as stream:
        workbook.save(stream)
    with markdown_path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(markdown)
    return markdown_path, excel_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, help="Entry date in IST, YYYY-MM-DD")
    parser.add_argument("--start-date", type=date.fromisoformat)
    parser.add_argument("--end-date", type=date.fromisoformat)
    parser.add_argument("--index", choices=(*INDICES, "ALL"), default="ALL")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)
    if args.date and (args.start_date or args.end_date):
        parser.error("--date cannot be combined with --start-date/--end-date")
    start, end = args.date or args.start_date, args.date or args.end_date
    if start and end and start > end:
        parser.error("--start-date must not follow --end-date")
    period = f"{start or 'beginning'} through {end or 'latest'}; index={args.index}"
    try:
        data = scan_artifacts(start=start, end=end, index=args.index)
        markdown_path, excel_path = export_reports(data, args.output_dir, period)
    except ModuleNotFoundError as error:
        if error.name not in {"openpyxl", "et_xmlfile"}:
            raise
        print('Excel export requires openpyxl. Run: py -3.13 -m pip install "openpyxl>=3.1.5"',
              file=sys.stderr)
        return 1
    except (OSError, ValueError, csv.Error) as error:
        print(f"Report generation failed ({type(error).__name__}): invalid/unavailable input or output. "
              "No source artifacts were modified.",
              file=sys.stderr)
        return 1
    print(executive_summary(data))
    for note in dict.fromkeys(data.notes):
        print("WARNING: " + note, file=sys.stderr)
    print(f"Excel: {excel_path}\nMarkdown: {markdown_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
