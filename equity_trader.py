"""Async, paper-first NSE cash-equity runner for BHARTIARTL and RELIANCE."""

import argparse
import asyncio
import json
import math
import os
import queue
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from candle_builder import CandleBuilder
from config import get_dhan_context, preflight_live_auth, validate_live_mode
from equity_config import DEFAULT_CONFIG, EquityConfig, SECURITY_SEGMENT, SYMBOLS
from equity_costs import compute_equity_qty, estimate_intraday_charges, fee_guard
from equity_pcr import PcrProvider, validate_stock_pcr
from equity_feed_health import (
    TRANSIENT,
    FeedHealth,
    backoff_delay,
    classify_feed_error,
)
from equity_strategy import EquityStrategy
from instrument_master import load_instrument_master, resolve_equity_security_id
from models import Tick
from utils import logger


IST = ZoneInfo("Asia/Kolkata")
RAW_BATCH_SIZE = 32
_TERMINAL_ORDER_STATES = {"REJECTED", "CANCELLED", "EXPIRED"}
DEFAULT_INDEX_WORKSPACES = (
    r"F:\Playwright\Finance\Working\dhan-trader-bot",
    r"F:\Playwright\Finance\WorkingNIF\dhan-trader-bot-NIFTY",
    r"F:\Playwright\Finance\WorkingSENSEX\dhan-trader-bot-SENSEX",
)


def _market_datetime(
    value: object, reference_time: Optional[datetime] = None
) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        epoch = float(value)
        if not math.isfinite(epoch):
            return None
        if abs(epoch) >= 100_000_000_000:
            epoch /= 1000
        try:
            return datetime.fromtimestamp(epoch, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        try:
            if value.isdigit():
                return _market_datetime(int(value), reference_time)
            if re.fullmatch(r"\d{2}:\d{2}:\d{2}", value):
                observed_time = time.fromisoformat(value)
                reference = reference_time or datetime.now(timezone.utc)
                reference = reference.astimezone(timezone.utc)
                candidates = [
                    datetime.combine(
                        reference.date() + timedelta(days=offset),
                        observed_time,
                        tzinfo=timezone.utc,
                    )
                    for offset in (-1, 0, 1)
                ]
                return min(
                    candidates,
                    key=lambda candidate: abs((reference - candidate).total_seconds()),
                )
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def normalize_equity_tick(
    message: dict,
    security_ids: dict[str, str],
    *,
    now: Optional[datetime] = None,
    expected_segment: object = 1,
    max_age_seconds: float = 3.0,
    future_tolerance_seconds: float = 0.5,
) -> Optional[Tick]:
    """Validate a subscribed NSE cash quote and tolerate only minor clock skew."""
    if not isinstance(message, dict) or not message:
        return None
    security_id = str(message.get("security_id", ""))
    if security_id not in security_ids.values():
        return None
    segment = message.get("exchange_segment")
    if str(segment).upper() not in {
        str(expected_segment).upper(),
        SECURITY_SEGMENT,
        "NSE",
    }:
        return None
    try:
        raw_price = message.get("LTP")
        if isinstance(raw_price, bool):
            return None
        price = float(raw_price)
        if not math.isfinite(price) or price <= 0:
            return None
    except (TypeError, ValueError):
        return None

    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None or current_time.utcoffset() is None:
        raise ValueError("Quote-validation clock must be timezone-aware")
    timestamp = _market_datetime(message.get("LTT"), current_time)
    if timestamp is None or timestamp.tzinfo is None or timestamp.utcoffset() is None:
        return None
    age = (current_time - timestamp).total_seconds()
    if age < -future_tolerance_seconds or age > max_age_seconds:
        return None
    if age < 0:
        timestamp = current_time

    volume = message.get("volume")
    volume_kind = "unverified"
    if volume is not None:
        if isinstance(volume, bool):
            return None
        if isinstance(volume, int):
            pass
        elif isinstance(volume, float) and math.isfinite(volume) and volume.is_integer():
            volume = int(volume)
        elif isinstance(volume, str) and volume.isdigit():
            volume = int(volume)
        else:
            return None
        if volume < 0:
            return None
        volume_kind = "cumulative"

    bid = ask = None
    depth = message.get("depth")
    if isinstance(depth, list) and depth and isinstance(depth[0], dict):
        try:
            raw_bid = depth[0].get("bid_price")
            raw_ask = depth[0].get("ask_price")
            bid = float(raw_bid) if raw_bid is not None else None
            ask = float(raw_ask) if raw_ask is not None else None
            if (
                bid is None
                or ask is None
                or not math.isfinite(bid)
                or not math.isfinite(ask)
                or bid <= 0
                or ask < bid
            ):
                bid = ask = None
        except (TypeError, ValueError):
            bid = ask = None

    return Tick(
        security_id=security_id,
        ltp=price,
        timestamp=timestamp.astimezone(IST),
        volume=volume,
        bid=bid,
        ask=ask,
        volume_kind=volume_kind,
    )


@dataclass
class EquityPosition:
    symbol: str
    security_id: str
    quantity: int
    entry_price: float
    entry_time: datetime
    stop_loss: float
    target: float
    high_water_mark: float

    def to_dict(self) -> dict:
        value = asdict(self)
        value["entry_time"] = self.entry_time.isoformat()
        return value

    @classmethod
    def from_dict(cls, value: dict) -> "EquityPosition":
        position = dict(value)
        position["entry_time"] = datetime.fromisoformat(position["entry_time"])
        return cls(**position)


class EquityStateStore:
    """Writes trade-state changes and event records off the event loop."""

    def __init__(self, directory: Path, symbol: str):
        self.directory = Path(directory)
        self.symbol = symbol
        self.state_path = self.directory / f"{symbol.lower()}_state.json"
        self.events_path = self.directory / f"{symbol.lower()}_events.jsonl"
        self._write_lock = asyncio.Lock()

    async def load(self) -> Optional[dict]:
        return await asyncio.to_thread(self._load_sync)

    def _load_sync(self) -> Optional[dict]:
        if not self.state_path.exists():
            return None
        try:
            value = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise RuntimeError(
                f"Could not load persisted equity state for {self.symbol}"
            ) from error
        if not isinstance(value, dict) or value.get("symbol") != self.symbol:
            raise RuntimeError(f"Persisted equity state is invalid for {self.symbol}")
        return value

    async def save(self, state: dict) -> None:
        async with self._write_lock:
            await asyncio.to_thread(self._save_sync, state)

    def _save_sync(self, state: dict) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_suffix(
            f".{uuid.uuid4().hex}.tmp"
        )
        try:
            temporary.write_text(
                json.dumps(state, indent=2, allow_nan=False),
                encoding="utf-8",
            )
            temporary.replace(self.state_path)
        finally:
            if temporary.exists():
                temporary.unlink()

    async def record_event(self, event: dict) -> None:
        await asyncio.to_thread(self._record_event_sync, event)

    def _record_event_sync(self, event: dict) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        with self.events_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, allow_nan=False) + "\n")


class EquityExecution:
    """Paper fills use observed quotes; live orders use guarded NSE_EQ IOC limits."""

    def __init__(self, mode: str, client=None, *, poll_attempts: int = 10):
        self.mode = mode
        self.client = client
        self.poll_attempts = poll_attempts
        if mode == "LIVE":
            validate_live_mode("LIVE")
            if self.client is None:
                from dhanhq import dhanhq

                self.client = dhanhq(get_dhan_context())

    async def execute(
        self, *, security_id: str, side: str, quantity: int, price: float
    ) -> float:
        if side not in {"BUY", "SELL"} or quantity < 1:
            raise ValueError("Equity orders require a side and positive share quantity")
        if not math.isfinite(price) or price <= 0:
            raise ValueError("Equity orders require a finite positive observed price")
        if self.mode == "PAPER":
            return price
        if self.mode != "LIVE" or self.client is None:
            raise RuntimeError("Equity execution mode is not available")

        correlation_id = uuid.uuid4().hex[:20]
        response = await asyncio.to_thread(
            self.client.place_order,
            security_id=security_id,
            exchange_segment=SECURITY_SEGMENT,
            transaction_type=side,
            quantity=quantity,
            order_type="LIMIT",
            price=price,
            product_type="INTRA",
            validity="IOC",
            tag=correlation_id,
        )
        order = self._response_data(response)
        order_id = str(order.get("orderId", order.get("order_id", "")))
        if not order_id:
            raise RuntimeError(
                "Dhan accepted no identifiable order ID; reconcile before retrying"
            )

        for attempt in range(self.poll_attempts):
            snapshot = await asyncio.to_thread(self.client.get_order_by_id, order_id)
            data = self._response_data(snapshot)
            status = str(data.get("orderStatus", data.get("status", ""))).upper()
            filled = self._integer(data.get("filledQty", data.get("filled_quantity", 0)))
            if status in {"TRADED", "FILLED"}:
                average = float(
                    data.get(
                        "averageTradedPrice",
                        data.get("average_price", 0),
                    )
                )
                if filled != quantity or not math.isfinite(average) or average <= 0:
                    raise RuntimeError(
                        "Dhan returned a partial or invalid fill; manual reconciliation required"
                    )
                return average
            if status in _TERMINAL_ORDER_STATES:
                raise RuntimeError(f"Dhan equity order ended with status {status}")
            if attempt + 1 < self.poll_attempts:
                await asyncio.sleep(0.2)

        try:
            await asyncio.to_thread(self.client.cancel_order, order_id)
        except Exception as error:
            raise RuntimeError(
                "Dhan order fill is unresolved and cancellation failed; reconcile manually"
            ) from error
        raise RuntimeError(
            "Dhan order fill is unresolved after IOC; reconcile before retrying"
        )

    @staticmethod
    def _response_data(response) -> dict:
        if not isinstance(response, dict):
            raise RuntimeError("Dhan returned an invalid order response")
        if str(response.get("status", "")).lower() == "failure":
            raise RuntimeError("Dhan rejected the equity order request")
        data = response.get("data", response)
        if isinstance(data, list):
            data = data[0] if data else {}
        if not isinstance(data, dict):
            raise RuntimeError("Dhan returned an invalid order payload")
        return data

    @staticmethod
    def _integer(value) -> int:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            return -1
        return parsed


def _dhan_client():
    from dhanhq import dhanhq

    return dhanhq(get_dhan_context())


def _fetch_available_margin() -> Optional[float]:
    response = _dhan_client().get_fund_limits()
    data = response.get("data") if isinstance(response, dict) else None
    if not isinstance(data, dict):
        return None
    for key in ("availabelBalance", "availableBalance"):  # Dhan spells the first one this way
        try:
            value = float(data[key])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(value) and value > 0:
            return value
    return None


def validate_equity_isolation(
    state_directory: Path, index_roots: Optional[list[Path]] = None
) -> None:
    """Refuse to share a state directory (and its files/locks) with an index runner."""
    if index_roots is None:
        raw = os.getenv("EQUITY_INDEX_WORKSPACES", "")
        index_roots = [Path(item) for item in raw.split(os.pathsep) if item.strip()] or [
            Path(item) for item in DEFAULT_INDEX_WORKSPACES
        ]
    state = Path(state_directory).resolve()
    for root in index_roots:
        resolved = Path(root).resolve()
        if state == resolved or resolved in state.parents or state in resolved.parents:
            raise RuntimeError(
                f"Equity state directory {state} overlaps index workspace {resolved}"
            )


class EquityWorker:
    """Independent queue, candle builder, strategy, risk, and state for one stock."""

    def __init__(
        self,
        symbol: str,
        security_id: str,
        config: EquityConfig,
        executor: EquityExecution,
        *,
        clock_fn: Callable[[], datetime] | None = None,
        state_store: EquityStateStore | None = None,
        queue_size: int | None = None,
        feed_gate: Callable[[], bool] | None = None,
        pcr_provider: Callable[[str], object] | None = None,
        margin_fn: Callable[[], Optional[float]] | None = None,
    ):
        if symbol not in SYMBOLS:
            raise ValueError(f"Unsupported equity symbol: {symbol}")
        self.symbol = symbol
        self.security_id = str(security_id)
        self.config = config
        self.executor = executor
        self.clock_fn = clock_fn or (lambda: datetime.now(IST))
        self.store = state_store or EquityStateStore(config.state_directory, symbol)
        self.tick_queue: asyncio.Queue[Tick] = asyncio.Queue(
            maxsize=queue_size or config.tick_queue_size
        )
        self.candle_builder = CandleBuilder(
            timeframe_seconds=config.timeframe_seconds,
            max_fill_periods=config.max_candle_fill_periods,
        )
        self.strategy = EquityStrategy(config.rsi_entry_threshold)
        self.position: Optional[EquityPosition] = None
        self.last_exit_time: Optional[datetime] = None
        self.pending_order = False
        self.halted = False
        self.dropped_ticks = 0
        self.last_tick: Optional[Tick] = None
        # Entries only; protective exits never consult the feed gate.
        self.feed_gate = feed_gate
        self.entries_blocked_by_feed = 0
        # pcr_provider=None skips PCR evaluation (unit use); the bot always wires one.
        self.pcr_provider = pcr_provider
        self.margin_fn = margin_fn
        self.skips: dict[str, int] = {}

    def offer_tick(self, tick: Tick) -> None:
        if tick.security_id != self.security_id:
            return
        if self.tick_queue.full():
            try:
                self.tick_queue.get_nowait()
                self.tick_queue.task_done()
                self.dropped_ticks += 1
            except asyncio.QueueEmpty:
                pass
        self.tick_queue.put_nowait(tick)

    async def restore(self) -> None:
        saved = await self.store.load()
        if saved is None:
            return
        position_data = saved.get("position")
        if saved.get("pending_order"):
            raise RuntimeError(
                f"{self.symbol} has a persisted unresolved order; operator reconciliation is required"
            )
        if self.config.mode == "LIVE" and position_data is not None:
            raise RuntimeError(
                f"{self.symbol} has persisted LIVE state; broker reconciliation is required"
            )
        if saved.get("session_date") != self.clock_fn().astimezone(IST).date().isoformat():
            if position_data is not None and self.config.mode != "LIVE":
                # Paper positions are intraday and have no broker side to reconcile.
                logger.warning(
                    "%s: discarding stale paper position from prior session %s",
                    self.symbol,
                    saved.get("session_date"),
                )
                await self._persist()
                return
            if position_data is not None or saved.get("pending_order"):
                raise RuntimeError(
                    f"{self.symbol} has prior-session state; operator reconciliation is required"
                )
            return
        if position_data is not None:
            self.position = EquityPosition.from_dict(position_data)
        last_exit = saved.get("last_exit_time")
        if last_exit:
            self.last_exit_time = datetime.fromisoformat(last_exit)
        self.halted = bool(saved.get("halted", False))

    async def run(self) -> None:
        while True:
            tick = await self.tick_queue.get()
            try:
                await self.process_tick(tick)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Equity worker failed for %s", self.symbol)
            finally:
                self.tick_queue.task_done()

    async def process_tick(self, tick: Tick) -> None:
        now = self.clock_fn().astimezone(IST)
        timestamp = tick.timestamp.astimezone(IST)
        age = (now - timestamp).total_seconds()
        if (
            age > self.config.max_tick_age_seconds
            or age < -self.config.future_tick_tolerance_seconds
        ):
            return
        if age < 0:
            timestamp = now
            tick = Tick(
                security_id=tick.security_id,
                ltp=tick.ltp,
                timestamp=timestamp,
                volume=tick.volume,
                oi=tick.oi,
                bid=tick.bid,
                ask=tick.ask,
                volume_kind=tick.volume_kind,
            )
        self.last_tick = tick

        if self.position is not None:
            await self._manage_position(tick, now)
            return
        if (
            self.pending_order
            or self.halted
            or not self._entries_allowed(now)
            or not self._cooldown_complete(now)
        ):
            return
        if self.feed_gate is not None and not self.feed_gate():
            self.entries_blocked_by_feed += 1
            return

        completed = await self.candle_builder.process_tick(tick)
        if completed is None or completed.gap_after:
            return
        candles = self.candle_builder.get_candles_df()
        signal = await asyncio.to_thread(self.strategy.evaluate, self.symbol, candles)
        if signal is None:
            return
        price = tick.ask or tick.ltp
        stop_price = price * (1 - self.config.stop_loss_pct)
        target_price = price * (
            1 + self.config.stop_loss_pct * self.config.target_multiple
        )
        pcr = None
        if self.pcr_provider is not None:
            allowed, reason, pcr = validate_stock_pcr(
                "LONG", self.pcr_provider(self.symbol), self.config.pcr
            )
            if not allowed:
                await self._skip(tick, reason, pcr, price=price)
                return
        margin = self.margin_fn() if self.margin_fn else self.config.paper_capital
        quantity = compute_equity_qty(
            price,
            stop_price,
            available_margin=margin,
            risk_per_trade_inr=self.config.risk_per_trade_inr,
            mis_leverage=self.config.leverage_for(self.symbol),
            max_capital_pct=self.config.max_capital_pct,
            min_qty=self.config.min_qty,
        )
        if quantity and self.config.mode == "PAPER" and self.config.max_paper_shares:
            quantity = min(quantity, self.config.max_paper_shares)
        elif quantity and self.config.mode == "LIVE":
            quantity = min(quantity, self.config.quantity_for(self.symbol, price))
        if quantity < self.config.min_qty:
            reason = "MARGIN_UNAVAILABLE" if margin is None else "QTY_BELOW_MIN"
            await self._skip(tick, reason, pcr, price=price, margin=margin)
            return
        guard = fee_guard(
            price, target_price, quantity, self.config.max_charge_to_target_ratio
        )
        if not guard["ok"]:
            await self._skip(
                tick,
                "FEE_GUARD",
                pcr,
                price=price,
                quantity=quantity,
                gross_target_pnl=round(guard["gross_target_pnl"], 2),
                est_charges=round(guard["est_charges"], 2),
            )
            return
        await self._enter(
            quantity,
            price,
            now,
            tick,
            entry_context={
                "risk_per_share": abs(price - stop_price),
                "est_charges": guard["est_charges"],
                "net_target_pnl": guard["net_target_pnl"],
                "pcr": pcr,
            },
        )

    async def _skip(
        self, tick: Tick, reason: str, pcr: Optional[float], **context
    ) -> None:
        self.skips[reason] = self.skips.get(reason, 0) + 1
        logger.info(
            "%s SKIP mode=%s side=LONG reason=%s pcr=%s %s",
            self.symbol,
            self.config.mode,
            reason,
            "NA" if pcr is None else f"{pcr:.2f}",
            " ".join(f"{key}={value}" for key, value in context.items()),
        )
        await self._event("SKIP", tick, reason=reason)

    def _entries_allowed(self, now: datetime) -> bool:
        local_time = now.timetz().replace(tzinfo=None)
        return self.config.market_open <= local_time < self.config.entry_cutoff

    def _cooldown_complete(self, now: datetime) -> bool:
        if self.last_exit_time is None:
            return True
        return (
            now - self.last_exit_time
        ).total_seconds() >= self.config.reentry_cooldown_seconds

    async def _enter(
        self,
        quantity: int,
        price: float,
        now: datetime,
        tick: Tick,
        entry_context: dict | None = None,
    ) -> None:
        self.pending_order = True
        await self._persist()
        try:
            fill = await self.executor.execute(
                security_id=self.security_id,
                side="BUY",
                quantity=quantity,
                price=price,
            )
        except Exception:
            self.halted = True
            await self._persist()
            await self._event("ENTRY_UNRESOLVED", tick, quantity=quantity)
            raise
        self.position = EquityPosition(
            symbol=self.symbol,
            security_id=self.security_id,
            quantity=quantity,
            entry_price=fill,
            entry_time=now,
            stop_loss=fill * (1 - self.config.stop_loss_pct),
            target=fill * (1 + self.config.stop_loss_pct * self.config.target_multiple),
            high_water_mark=fill,
        )
        self.pending_order = False
        await self._persist()
        await self._event("ENTRY", tick, quantity=quantity, fill=fill)
        context = entry_context or {}
        risk_per_share = context.get("risk_per_share", fill - self.position.stop_loss)
        pcr = context.get("pcr")
        logger.info(
            "%s ENTRY mode=%s quantity=%s fill=%.2f stop=%.2f target=%.2f "
            "risk_per_share=%.2f risk_inr=%.2f est_charges=%s net_target_pnl=%s pcr=%s",
            self.symbol,
            self.config.mode,
            quantity,
            fill,
            self.position.stop_loss,
            self.position.target,
            risk_per_share,
            risk_per_share * quantity,
            "NA" if "est_charges" not in context else f"{context['est_charges']:.2f}",
            "NA" if "net_target_pnl" not in context else f"{context['net_target_pnl']:.2f}",
            "NA" if pcr is None else f"{pcr:.2f}",
        )

    async def _manage_position(self, tick: Tick, now: datetime) -> None:
        position = self.position
        if position is None:
            return
        price = tick.bid or tick.ltp
        stop_changed = False
        if price > position.high_water_mark:
            position.high_water_mark = price
        if self.config.trailing_enabled:
            new_stop = position.high_water_mark * (1 - self.config.trailing_pct)
            if new_stop > position.stop_loss:
                position.stop_loss = new_stop
                stop_changed = True

        reason = None
        if now.timetz().replace(tzinfo=None) >= self.config.square_off:
            reason = "SQUARE_OFF"
        elif price <= position.stop_loss:
            reason = "STOP_LOSS"
        elif price >= position.target:
            reason = "TARGET"
        if reason:
            await self._exit(price, now, reason, tick)
        elif stop_changed:
            await self._persist()

    async def _exit(
        self, price: float, now: datetime, reason: str, tick: Tick
    ) -> None:
        position = self.position
        if position is None or self.pending_order:
            return
        self.pending_order = True
        await self._persist()
        try:
            fill = await self.executor.execute(
                security_id=position.security_id,
                side="SELL",
                quantity=position.quantity,
                price=price,
            )
        except Exception:
            self.halted = True
            await self._persist()
            await self._event("EXIT_UNRESOLVED", tick, reason=reason)
            raise
        gross_pnl = round((fill - position.entry_price) * position.quantity, 2)
        charges = round(
            estimate_intraday_charges(
                position.entry_price, fill, position.quantity
            )["total_charges"],
            2,
        )
        pnl = round(gross_pnl - charges, 2)
        self.position = None
        self.pending_order = False
        self.last_exit_time = now
        await self._persist()
        await self._event(
            "EXIT",
            tick,
            reason=reason,
            fill=fill,
            pnl=gross_pnl,
            gross_pnl=gross_pnl,
            charges=charges,
            net_pnl=pnl,
        )
        logger.info(
            "%s EXIT mode=%s reason=%s quantity=%s entry=%.2f fill=%.2f "
            "gross_pnl=%.2f charges=%.2f net_pnl=%.2f",
            self.symbol,
            self.config.mode,
            reason,
            position.quantity,
            position.entry_price,
            fill,
            gross_pnl,
            charges,
            pnl,
        )

    async def _persist(self) -> None:
        position = self.position.to_dict() if self.position else None
        await self.store.save(
            {
                "symbol": self.symbol,
                "security_id": self.security_id,
                "session_date": self.clock_fn().astimezone(IST).date().isoformat(),
                "position": position,
                "last_exit_time": (
                    self.last_exit_time.isoformat() if self.last_exit_time else None
                ),
                "pending_order": self.pending_order,
                "halted": self.halted,
            }
        )

    async def _event(self, event: str, tick: Tick, **details) -> None:
        await self.store.record_event(
            {
                "timestamp": tick.timestamp.isoformat(),
                "symbol": self.symbol,
                "event": event,
                **details,
            }
        )

    async def square_off(self) -> None:
        if self.position is None:
            return
        tick = self.last_tick
        if tick is None:
            logger.error("%s square-off skipped: no observed quote", self.symbol)
            return
        now = self.clock_fn().astimezone(IST)
        age = (now - tick.timestamp.astimezone(IST)).total_seconds()
        if (
            age < -self.config.future_tick_tolerance_seconds
            or age > self.config.max_tick_age_seconds
        ):
            logger.error("%s square-off skipped: last quote is stale", self.symbol)
            return
        await self._exit(tick.bid or tick.ltp, now, "SQUARE_OFF", tick)


class DhanFeedSource:
    """Runs the blocking Dhan SDK in its own dedicated thread and reconnects there.

    The thread comes from a private single-worker executor, so DNS/disconnect
    loops never occupy the event loop or its default thread pool. Every
    reconnect builds a brand-new credentials context and MarketFeed (new
    websocket and event loop) after a bounded, jittered exponential backoff.
    """

    def __init__(
        self,
        security_ids: dict[str, str],
        retry_seconds: float = 1.0,
        *,
        max_retry_seconds: float = 30.0,
        connect_timeout: float = 15.0,
        recv_timeout: float = 30.0,
        health: FeedHealth | None = None,
        rng: Callable[[], float] | None = None,
    ):
        self.security_ids = security_ids
        self.retry_seconds = retry_seconds
        self.max_retry_seconds = max_retry_seconds
        self.connect_timeout = connect_timeout
        self.recv_timeout = recv_timeout
        self.health = health
        self.rng = rng
        self.connect_attempts = 0
        self._active_feed = None
        self._feed_lock = threading.Lock()
        self._disconnect_requested = False

    async def run(
        self,
        on_message: Callable[[dict], None],
        stopping: threading.Event,
    ) -> None:
        loop = asyncio.get_running_loop()
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="equity-feed")
        reader = loop.run_in_executor(
            executor, self._read_loop, on_message, stopping
        )
        try:
            while True:
                done, _ = await asyncio.wait({reader}, timeout=0.25)
                if stopping.is_set() and not self._disconnect_requested:
                    self._disconnect_requested = True
                    self._request_disconnect()
                if done:
                    break
            await reader
        finally:
            executor.shutdown(wait=False)

    def _connect(self, feed) -> None:
        loop = getattr(feed, "loop", None)
        if loop is not None and not loop.is_running() and hasattr(feed, "connect"):
            loop.run_until_complete(
                asyncio.wait_for(feed.connect(), self.connect_timeout)
            )
        else:
            feed.run_forever()

    def _next_packet(self, feed):
        loop = getattr(feed, "loop", None)
        if (
            loop is not None
            and not loop.is_running()
            and hasattr(feed, "get_instrument_data")
        ):
            return loop.run_until_complete(
                asyncio.wait_for(feed.get_instrument_data(), self.recv_timeout)
            )
        return feed.get_data()

    def _read_loop(
        self,
        on_message: Callable[[dict], None],
        stopping: threading.Event,
    ) -> None:
        attempt = 0
        while not stopping.is_set():
            feed = None
            self.connect_attempts += 1
            try:
                from dhanhq import MarketFeed

                instruments = [
                    (MarketFeed.NSE, self.security_ids[symbol], MarketFeed.Full)
                    for symbol in SYMBOLS
                ]
                feed = MarketFeed(
                    get_dhan_context(), instruments, version="v2"
                )
                with self._feed_lock:
                    self._active_feed = feed
                    self._disconnect_requested = False
                self._connect(feed)
                logger.info("DhanHQ v2 equity feed connected for NSE cash equities")
                while not stopping.is_set():
                    packet = self._next_packet(feed)
                    if not isinstance(packet, dict):
                        continue
                    if self.health is not None and self.health.fault is not None:
                        self.health.record_recovery()
                        logger.info("Dhan equity feed recovered after %d retries", attempt)
                    attempt = 0
                    on_message(packet)
            except Exception as error:
                if not stopping.is_set():
                    kind = classify_feed_error(error)
                    if self.health is not None:
                        self.health.record_fault(f"{kind}:{type(error).__name__}")
                    if kind == TRANSIENT:
                        logger.warning(
                            "Dhan equity feed transient fault (%s: %s); "
                            "entries gated, reconnecting with backoff",
                            type(error).__name__,
                            error,
                        )
                    else:
                        logger.exception(
                            "Dhan equity feed failed unexpectedly; "
                            "entries gated, reconnecting with backoff"
                        )
            finally:
                if feed is not None:
                    self._disconnect_feed(feed)
                with self._feed_lock:
                    if self._active_feed is feed:
                        self._active_feed = None
            if not stopping.is_set():
                stopping.wait(
                    backoff_delay(
                        attempt,
                        self.retry_seconds,
                        self.max_retry_seconds,
                        rng=self.rng,
                    )
                )
                attempt += 1

    def _request_disconnect(self) -> None:
        with self._feed_lock:
            feed = self._active_feed
        if feed is None:
            return
        feed_loop = getattr(feed, "loop", None)
        if feed_loop is not None and feed_loop.is_running():
            def schedule_disconnect():
                asyncio.create_task(feed.disconnect())

            feed_loop.call_soon_threadsafe(schedule_disconnect)

    @staticmethod
    def _disconnect_feed(feed) -> None:
        feed_loop = getattr(feed, "loop", None)
        if feed_loop is not None and not feed_loop.is_running():
            try:
                feed_loop.run_until_complete(
                    asyncio.wait_for(feed.disconnect(), 5.0)
                )
            except Exception as error:
                logger.warning(
                    "Could not close the Dhan equity feed cleanly (%s)",
                    type(error).__name__,
                )
            finally:
                try:
                    feed_loop.close()
                except Exception:
                    pass


class MockFeedSource:
    """Synthetic feed for PAPER smoke checks; it never submits broker orders."""

    def __init__(self, security_ids: dict[str, str]):
        self.security_ids = security_ids

    async def run(
        self,
        on_message: Callable[[dict], None],
        stopping: threading.Event,
    ) -> None:
        prices = {"BHARTIARTL": 1500.0, "RELIANCE": 1400.0}
        volumes = dict.fromkeys(SYMBOLS, 0)
        while not stopping.is_set():
            now = datetime.now(timezone.utc)
            for symbol in SYMBOLS:
                volumes[symbol] += 1
                packet = {
                    "security_id": self.security_ids[symbol],
                    "exchange_segment": 1,
                    "LTP": prices[symbol],
                    "LTT": now,
                    "volume": volumes[symbol],
                    "depth": [
                        {
                            "bid_price": prices[symbol] - 0.05,
                            "ask_price": prices[symbol] + 0.05,
                        }
                    ],
                }
                on_message(packet)
            await asyncio.sleep(0.1)


class EquityBot:
    """Top-level runner wiring one feed to two isolated stock workers."""

    def __init__(
        self,
        config: EquityConfig = DEFAULT_CONFIG,
        *,
        security_ids: Optional[dict[str, str]] = None,
        feed_source=None,
        executor: Optional[EquityExecution] = None,
        clock_fn: Callable[[], datetime] | None = None,
    ):
        self.config = config
        self.security_ids = security_ids
        self.feed_source = feed_source
        self.executor = executor
        self.clock_fn = clock_fn or (lambda: datetime.now(IST))
        self.stopping = threading.Event()
        self.feed_health = FeedHealth(
            stale_after_seconds=max(10.0, config.max_tick_age_seconds * 3)
        )
        self.raw_queues = {
            symbol: queue.Queue(maxsize=config.tick_queue_size)
            for symbol in SYMBOLS
        }
        self.raw_dropped = dict.fromkeys(SYMBOLS, 0)
        self.workers: dict[str, EquityWorker] = {}
        self._tasks: list[asyncio.Task] = []

    async def run(self) -> None:
        self.config.validate_live()
        validate_equity_isolation(self.config.state_directory)
        if self.config.mode == "LIVE":
            validate_live_mode("LIVE")
            await asyncio.to_thread(preflight_live_auth)
        if self.executor is None:
            self.executor = EquityExecution(self.config.mode)
        self.security_ids = self.security_ids or await self._resolve_security_ids()
        if set(self.security_ids) != set(SYMBOLS):
            raise RuntimeError("Equity security IDs must contain only both target symbols")
        if any(not str(self.security_ids[symbol]).strip() for symbol in SYMBOLS):
            raise RuntimeError("Equity security IDs cannot be empty")
        if len({str(self.security_ids[symbol]) for symbol in SYMBOLS}) != len(SYMBOLS):
            raise RuntimeError("Equity target symbols must resolve to distinct security IDs")
        if self.feed_source is None:
            self.feed_source = (
                MockFeedSource(self.security_ids)
                if self.config.feed_mode == "MOCK"
                else DhanFeedSource(self.security_ids)
            )
        if getattr(self.feed_source, "health", False) is None:
            self.feed_source.health = self.feed_health
        pcr_provider = PcrProvider(self.security_ids, _dhan_client)
        self.pcr_provider = pcr_provider
        self.available_margin: Optional[float] = (
            self.config.paper_capital if self.config.mode == "PAPER" else None
        )
        for symbol in SYMBOLS:
            worker = EquityWorker(
                symbol,
                self.security_ids[symbol],
                self.config,
                self.executor,
                clock_fn=self.clock_fn,
                feed_gate=self.feed_health.entries_allowed,
                pcr_provider=pcr_provider.get if self.config.pcr.enabled else None,
                margin_fn=lambda: self.available_margin,
            )
            await worker.restore()
            self.workers[symbol] = worker
        logger.info(
            "Starting equity runner mode=%s symbols=%s segment=%s",
            self.config.mode,
            ",".join(SYMBOLS),
            SECURITY_SEGMENT,
        )
        self._tasks = [
            asyncio.create_task(worker.run(), name=f"equity-{symbol.lower()}")
            for symbol, worker in self.workers.items()
        ]
        loop = asyncio.get_running_loop()
        ready = {symbol: asyncio.Event() for symbol in SYMBOLS}

        def accept_packet(message):
            security_id = str(message.get("security_id", "")) if isinstance(message, dict) else ""
            symbol = next(
                (
                    candidate
                    for candidate in SYMBOLS
                    if self.security_ids[candidate] == security_id
                ),
                None,
            )
            if symbol is None:
                return
            raw_queue = self.raw_queues[symbol]
            was_empty = raw_queue.empty()
            if raw_queue.full():
                try:
                    raw_queue.get_nowait()
                    self.raw_dropped[symbol] += 1
                except queue.Empty:
                    pass
            try:
                raw_queue.put_nowait(message)
            except queue.Full:
                self.raw_dropped[symbol] += 1
                return
            if was_empty:
                try:
                    loop.call_soon_threadsafe(ready[symbol].set)
                except RuntimeError:
                    pass  # event loop already closed during shutdown

        dispatchers = [
            asyncio.create_task(
                self._dispatch_raw_feed(symbol, ready[symbol]),
                name=f"equity-feed-dispatch-{symbol.lower()}",
            )
            for symbol in SYMBOLS
        ]
        feed = asyncio.create_task(
            self.feed_source.run(
                accept_packet, self.stopping
            )
        )
        squareoff = asyncio.create_task(self._square_off_at_cutoff())
        refreshers = []
        if self.config.feed_mode == "LIVE":
            if self.config.pcr.enabled:
                refreshers.append(asyncio.create_task(self._refresh_pcr()))
            if self.config.mode == "LIVE":
                refreshers.append(asyncio.create_task(self._refresh_margin()))
        elif self.config.pcr.enabled:
            logger.warning("MOCK feed has no option chain; PCR will skip entries (PCR_NO_DATA)")
        stop_waiter = asyncio.create_task(self._wait_stopping())
        try:
            done, _ = await asyncio.wait(
                {feed, stop_waiter}, return_when=asyncio.FIRST_COMPLETED
            )
            if feed in done and not self.stopping.is_set():
                error = feed.exception()
                if error is not None:
                    raise RuntimeError("Equity feed task terminated unexpectedly") from error
                raise RuntimeError("Equity feed task returned unexpectedly")
        finally:
            self.stopping.set()
            self._cancel_tasks([*dispatchers, squareoff, *refreshers, *self._tasks])
            if not feed.done():
                self._notify_feed_stop()
            if not stop_waiter.done():
                stop_waiter.cancel()
            await asyncio.gather(feed, return_exceptions=True)
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _refresh_pcr(self) -> None:
        # One slow, paced fetch per interval on a private thread; failures only skip entries.
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="equity-pcr")
        loop = asyncio.get_running_loop()
        try:
            while not self.stopping.is_set():
                await loop.run_in_executor(executor, self.pcr_provider.refresh)
                await asyncio.sleep(self.config.pcr.refresh_seconds)
        finally:
            executor.shutdown(wait=False)

    async def _refresh_margin(self) -> None:
        while not self.stopping.is_set():
            try:
                self.available_margin = await asyncio.to_thread(_fetch_available_margin)
            except Exception as error:
                self.available_margin = None
                logger.warning("Funds fetch failed (%s); LIVE entries will skip", type(error).__name__)
            await asyncio.sleep(60)

    async def _wait_stopping(self) -> None:
        # Polling avoids parking a default-executor thread on a blocking wait.
        while not self.stopping.is_set():
            await asyncio.sleep(0.1)

    async def _resolve_security_ids(self) -> dict[str, str]:
        if self.config.feed_mode == "MOCK":
            return {symbol: f"PAPER_{symbol}" for symbol in SYMBOLS}
        master = await asyncio.to_thread(load_instrument_master)
        return {
            symbol: resolve_equity_security_id(master, symbol)
            for symbol in SYMBOLS
        }

    async def _dispatch_raw_feed(
        self, symbol: str, ready: asyncio.Event
    ) -> None:
        raw_queue = self.raw_queues[symbol]
        worker = self.workers[symbol]
        while not self.stopping.is_set():
            processed = 0
            while processed < RAW_BATCH_SIZE:
                try:
                    message = raw_queue.get_nowait()
                except queue.Empty:
                    break
                processed += 1
                tick = normalize_equity_tick(
                    message,
                    self.security_ids or {},
                    expected_segment=1,
                    max_age_seconds=self.config.max_tick_age_seconds,
                    future_tolerance_seconds=self.config.future_tick_tolerance_seconds,
                )
                if tick is not None:
                    self.feed_health.record_packet()
                    worker.offer_tick(tick)
            if processed == RAW_BATCH_SIZE:
                await asyncio.sleep(0)
                continue
            ready.clear()
            if not raw_queue.empty():
                continue
            await ready.wait()

    async def _square_off_at_cutoff(self) -> None:
        now = self.clock_fn().astimezone(IST)
        cutoff = now.replace(
            hour=self.config.square_off.hour,
            minute=self.config.square_off.minute,
            second=0,
            microsecond=0,
        )
        if cutoff < now:
            for worker in self.workers.values():
                await worker.square_off()
            return
        await asyncio.sleep((cutoff - now).total_seconds())
        for worker in self.workers.values():
            await worker.square_off()

    def _notify_feed_stop(self) -> None:
        if isinstance(self.feed_source, DhanFeedSource):
            self.feed_source._request_disconnect()

    @staticmethod
    def _cancel_tasks(tasks: list[asyncio.Task]) -> None:
        for task in tasks:
            if not task.done():
                task.cancel()


def _print_check(config: EquityConfig) -> None:
    config.validate_live()
    print("NSE cash-equity runner configuration check")
    print(f"Mode: {config.mode}; feed: {config.feed_mode}")
    print(f"Symbols: {', '.join(SYMBOLS)}; segment: {SECURITY_SEGMENT}")
    print(
        f"Hours: {config.market_open.strftime('%H:%M')}-"
        f"{config.square_off.strftime('%H:%M')} IST; "
        f"entry cutoff: {config.entry_cutoff.strftime('%H:%M')}"
    )
    print(f"State/reports: {config.state_directory}")
    if config.mode == "LIVE":
        validate_live_mode("LIVE")
        print("Existing LIVE safety guards passed; no orders were submitted.")
    else:
        print("PAPER mode: broker orders are disabled.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="check configuration only")
    parser.add_argument(
        "--mock-feed",
        action="store_true",
        help="use synthetic feed (PAPER only; no broker orders)",
    )
    parser.add_argument("--live", action="store_true", help="request guarded LIVE mode")
    args = parser.parse_args()
    config = DEFAULT_CONFIG
    if args.live:
        config = replace(config, mode="LIVE", feed_mode="LIVE")
    if args.mock_feed:
        if config.mode == "LIVE":
            parser.error("--mock-feed cannot be used with LIVE mode")
        config = replace(config, feed_mode="MOCK")
    if args.check:
        _print_check(config)
        return

    bot = EquityBot(config)
    try:
        asyncio.run(bot.run())
    except KeyboardInterrupt:
        bot.stopping.set()


if __name__ == "__main__":
    main()
