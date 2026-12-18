import asyncio
import json
import sys
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

import equity_trader
from equity_config import EquityConfig
from equity_strategy import EquityStrategy
from equity_trader import (
    DhanFeedSource,
    EquityBot,
    EquityExecution,
    EquityStateStore,
    EquityWorker,
    normalize_equity_tick,
)
from instrument_master import resolve_equity_security_id
from models import Tick


SYMBOL_IDS = {"BHARTIARTL": "1001", "RELIANCE": "1002"}
NOW = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)


def _config(tmp_path, **overrides):
    values = {
        "mode": "PAPER",
        "feed_mode": "MOCK",
        "timeframe_seconds": 60,
        "max_paper_shares": 1,
        "rsi_entry_threshold": 60,
        "stop_loss_pct": 0.005,
        "target_multiple": 2.0,
        "trailing_enabled": False,
        "trailing_pct": 0.005,
        "reentry_cooldown_seconds": 60,
        "max_tick_age_seconds": 3.0,
        "future_tick_tolerance_seconds": 0.5,
        "tick_queue_size": 8,
        "market_open": datetime.strptime("09:15", "%H:%M").time(),
        "entry_cutoff": datetime.strptime("15:00", "%H:%M").time(),
        "square_off": datetime.strptime("15:20", "%H:%M").time(),
        "capital_limits": {},
        "risk_limits": {},
        "state_directory": tmp_path,
    }
    values.update(overrides)
    return EquityConfig(**values)


def test_equity_resolver_selects_only_unique_nse_cash_symbol():
    master = pd.DataFrame(
        [
            {
                "SEM_EXM_EXCH_ID": "NSE",
                "SEM_SEGMENT": "E",
                "SEM_INSTRUMENT_NAME": "EQUITY",
                "SEM_TRADING_SYMBOL": "BHARTIARTL",
                "SEM_SMST_SECURITY_ID": "1001",
            },
            {
                "SEM_EXM_EXCH_ID": "NSE",
                "SEM_SEGMENT": "D",
                "SEM_INSTRUMENT_NAME": "OPTSTK",
                "SEM_TRADING_SYMBOL": "BHARTIARTL-26-DEC-2026-1500-CE",
                "SEM_SMST_SECURITY_ID": "2001",
            },
        ]
    )
    assert resolve_equity_security_id(master, "bhartiartl") == "1001"
    with pytest.raises(RuntimeError, match="missing or ambiguous"):
        resolve_equity_security_id(master, "RELIANCE")


def test_quote_validation_accepts_minor_future_skew_and_rejects_stale_or_invalid():
    packet = {
        "security_id": "1001",
        "exchange_segment": 1,
        "LTP": "100.25",
        "LTT": NOW + timedelta(milliseconds=250),
        "volume": 101,
        "depth": [{"bid_price": "100.20", "ask_price": "100.25"}],
    }
    tick = normalize_equity_tick(packet, SYMBOL_IDS, now=NOW)
    assert tick is not None
    assert tick.timestamp.astimezone(timezone.utc) == NOW
    assert tick.volume_kind == "cumulative"
    assert (tick.bid, tick.ask) == (100.2, 100.25)
    second_precision_tick = normalize_equity_tick(
        {**packet, "LTT": "10:00:00"}, SYMBOL_IDS, now=NOW
    )
    assert second_precision_tick is not None
    assert second_precision_tick.timestamp.astimezone(timezone.utc) == NOW
    assert normalize_equity_tick(
        {**packet, "LTT": NOW + timedelta(seconds=1)}, SYMBOL_IDS, now=NOW
    ) is None
    assert normalize_equity_tick(
        {**packet, "LTT": NOW - timedelta(seconds=4)}, SYMBOL_IDS, now=NOW
    ) is None
    assert normalize_equity_tick(
        {**packet, "exchange_segment": "NSE_FNO"}, SYMBOL_IDS, now=NOW
    ) is None


def test_equity_strategy_generates_only_long_cash_signal():
    timestamps = pd.date_range(
        "2026-12-17 09:15", periods=20, freq="min", tz="Asia/Kolkata"
    )
    close = list(range(100, 120))
    candles = pd.DataFrame(
        {
            "Open": close,
            "High": [value + 0.2 for value in close],
            "Low": [value - 0.2 for value in close],
            "Close": close,
            "Volume": [100] * len(close),
        },
        index=timestamps,
    )
    signal = EquityStrategy().evaluate("BHARTIARTL", candles)
    assert signal is not None
    assert signal.symbol == "BHARTIARTL"
    assert signal.price == 119
    no_verified_volume = candles.copy()
    no_verified_volume["Volume"] = float("nan")
    assert EquityStrategy().evaluate("BHARTIARTL", no_verified_volume) is not None
    bearish = candles.copy()
    bearish["Close"] = list(range(120, 100, -1))
    bearish["Open"] = bearish["Close"]
    bearish["High"] = bearish["Close"] + 0.2
    bearish["Low"] = bearish["Close"] - 0.2
    assert EquityStrategy().evaluate("RELIANCE", bearish) is None


def test_paper_worker_enters_exits_persists_and_allows_midday_flow(tmp_path):
    async def run():
        clock = [datetime(2026, 12, 17, 9, 15, tzinfo=equity_trader.IST)]
        config = _config(tmp_path)
        store = EquityStateStore(tmp_path, "BHARTIARTL")
        worker = EquityWorker(
            "BHARTIARTL",
            "1001",
            config,
            EquityExecution("PAPER"),
            clock_fn=lambda: clock[0],
            state_store=store,
        )
        for minute in range(16):
            clock[0] = datetime(2026, 12, 17, 9, 15, tzinfo=equity_trader.IST) + timedelta(
                minutes=minute
            )
            price = 100 + minute
            await worker.process_tick(
                Tick(
                    "1001",
                    price,
                    clock[0],
                    volume=100,
                    bid=price - 0.05,
                    ask=price + 0.05,
                    volume_kind="incremental",
                )
            )
        assert worker.position is not None
        assert worker.position.quantity == 1
        entry = worker.position.entry_price
        assert worker.position.stop_loss == pytest.approx(entry * 0.995)
        assert worker.position.target == pytest.approx(entry * 1.01)
        assert worker._entries_allowed(
            datetime(2026, 12, 17, 12, 30, tzinfo=equity_trader.IST)
        )

        restored = EquityWorker(
            "BHARTIARTL",
            "1001",
            config,
            EquityExecution("PAPER"),
            clock_fn=lambda: clock[0],
            state_store=store,
        )
        await restored.restore()
        assert restored.position is not None
        assert restored.position.entry_price == entry

        clock[0] += timedelta(minutes=1)
        target_quote = restored.position.target + 0.01
        await restored.process_tick(
            Tick(
                "1001",
                target_quote,
                clock[0],
                volume=100,
                bid=target_quote,
                ask=target_quote + 0.05,
                volume_kind="incremental",
            )
        )
        assert restored.position is None
        state = await store.load()
        assert state["position"] is None
        events = store.events_path.read_text(encoding="utf-8").splitlines()
        assert [json.loads(row)["event"] for row in events] == ["ENTRY", "EXIT"]

    asyncio.run(run())


def test_busy_stock_order_does_not_block_other_stock_worker(tmp_path):
    async def run():
        started = asyncio.Event()
        release = asyncio.Event()

        class Executor:
            async def execute(self, *, security_id, side, quantity, price):
                if security_id == "1001":
                    started.set()
                    await release.wait()
                return price

        config = _config(tmp_path)
        airtel = EquityWorker(
            "BHARTIARTL",
            "1001",
            config,
            Executor(),
            clock_fn=lambda: NOW.astimezone(equity_trader.IST),
        )
        reliance = EquityWorker(
            "RELIANCE",
            "1002",
            config,
            Executor(),
            clock_fn=lambda: NOW.astimezone(equity_trader.IST),
        )
        slow_order = asyncio.create_task(
            airtel._enter(1, 100, NOW.astimezone(equity_trader.IST), Tick(
                "1001", 100, NOW.astimezone(equity_trader.IST)
            ))
        )
        await started.wait()
        await asyncio.wait_for(
            reliance.process_tick(
                Tick("1002", 100, NOW.astimezone(equity_trader.IST))
            ),
            timeout=0.1,
        )
        assert reliance.last_tick is not None
        release.set()
        await slow_order

        for index in range(20):
            airtel.offer_tick(Tick("1001", 100 + index, NOW.astimezone(equity_trader.IST)))
        reliance.offer_tick(Tick("1002", 101, NOW.astimezone(equity_trader.IST)))
        assert airtel.tick_queue.qsize() == config.tick_queue_size
        assert airtel.dropped_ticks > 0
        assert reliance.tick_queue.qsize() == 1

    asyncio.run(run())


def test_bot_dispatches_live_feed_to_both_workers_and_stops_cleanly(tmp_path):
    async def run():
        class ShortFeed:
            async def run(self, on_message, stopping):
                now = datetime.now(timezone.utc)
                for index in range(300):
                    on_message(
                        {
                            "security_id": SYMBOL_IDS["BHARTIARTL"],
                            "exchange_segment": 1,
                            "LTP": str(100 + index),
                            "LTT": now,
                            "volume": 10,
                        }
                    )
                on_message(
                    {
                        "security_id": SYMBOL_IDS["RELIANCE"],
                        "exchange_segment": 1,
                        "LTP": "200",
                        "LTT": now,
                        "volume": 10,
                    }
                )
                await asyncio.sleep(0.05)
                stopping.set()

        config = _config(tmp_path, tick_queue_size=8)
        bot = EquityBot(
            config,
            security_ids=SYMBOL_IDS,
            feed_source=ShortFeed(),
            executor=EquityExecution("PAPER"),
        )
        await asyncio.wait_for(bot.run(), timeout=1)
        assert bot.workers["BHARTIARTL"].last_tick is not None
        assert bot.workers["RELIANCE"].last_tick is not None
        assert bot.raw_dropped["BHARTIARTL"] > 0
        assert bot.workers["RELIANCE"].dropped_ticks == 0

    asyncio.run(run())


def test_live_sizing_requires_explicit_capital_and_risk_limits(tmp_path):
    config = _config(tmp_path, mode="LIVE", feed_mode="LIVE")
    with pytest.raises(RuntimeError, match="EQUITY_MAX_NOTIONAL_BHARTIARTL"):
        config.validate_live()
    configured = _config(
        tmp_path,
        mode="LIVE",
        feed_mode="LIVE",
        capital_limits={"BHARTIARTL": 10000, "RELIANCE": 20000},
        risk_limits={"BHARTIARTL": 100, "RELIANCE": 200},
    )
    configured.validate_live()
    assert configured.quantity_for("BHARTIARTL", 1000) == 10


def test_live_executor_fails_closed_without_existing_safety_guards(monkeypatch):
    def reject_live(_mode):
        raise RuntimeError("fail-closed")

    monkeypatch.setattr(equity_trader, "validate_live_mode", reject_live)
    with pytest.raises(RuntimeError, match="fail-closed"):
        EquityExecution("LIVE", client=object())


def test_stop_loss_trailing_stop_and_reentry_cooldown(tmp_path):
    async def run():
        clock = [datetime(2026, 12, 17, 10, 0, tzinfo=equity_trader.IST)]
        config = _config(tmp_path, trailing_enabled=True)
        worker = EquityWorker(
            "RELIANCE",
            "1002",
            config,
            EquityExecution("PAPER"),
            clock_fn=lambda: clock[0],
        )
        worker.position = equity_trader.EquityPosition(
            symbol="RELIANCE",
            security_id="1002",
            quantity=1,
            entry_price=100,
            entry_time=clock[0],
            stop_loss=99,
            target=120,
            high_water_mark=100,
        )
        await worker.process_tick(
            Tick(
                "1002",
                110,
                clock[0],
                bid=110,
                ask=110.05,
            )
        )
        assert worker.position is not None
        assert worker.position.stop_loss == pytest.approx(110 * 0.995)
        clock[0] += timedelta(seconds=1)
        await worker.process_tick(
            Tick("1002", 109, clock[0], bid=109, ask=109.05)
        )
        assert worker.position is None
        assert worker.last_exit_time == clock[0]
        assert not worker._cooldown_complete(clock[0] + timedelta(seconds=59))
        assert worker._cooldown_complete(clock[0] + timedelta(seconds=60))

        stopped = EquityWorker(
            "BHARTIARTL",
            "1001",
            _config(tmp_path),
            EquityExecution("PAPER"),
            clock_fn=lambda: clock[0],
        )
        stopped.position = equity_trader.EquityPosition(
            symbol="BHARTIARTL",
            security_id="1001",
            quantity=1,
            entry_price=100,
            entry_time=clock[0],
            stop_loss=99,
            target=120,
            high_water_mark=100,
        )
        await stopped.process_tick(
            Tick("1001", 98, clock[0], bid=98, ask=98.05)
        )
        assert stopped.position is None

    asyncio.run(run())


def test_live_executor_uses_cash_segment_and_requires_confirmed_fill(monkeypatch):
    monkeypatch.setattr(equity_trader, "validate_live_mode", lambda _mode: None)

    class Client:
        def __init__(self):
            self.kwargs = None

        def place_order(self, **kwargs):
            self.kwargs = kwargs
            return {"status": "success", "data": {"orderId": "o-1"}}

        def get_order_by_id(self, order_id):
            return {
                "status": "success",
                "data": {
                    "orderStatus": "TRADED",
                    "filledQty": 2,
                    "averageTradedPrice": 123.45,
                },
            }

    async def run():
        client = Client()
        fill = await EquityExecution("LIVE", client).execute(
            security_id="1001", side="BUY", quantity=2, price=123.4
        )
        assert fill == 123.45
        assert client.kwargs["exchange_segment"] == "NSE_EQ"
        assert client.kwargs["validity"] == "IOC"
        assert client.kwargs["quantity"] == 2

    asyncio.run(run())


def test_feed_source_reconnects_after_transient_disconnect(monkeypatch):
    async def run():
        stopping = threading.Event()
        attempts = []
        seen = []

        class FakeFeed:
            NSE = 1
            Full = 2

            def __init__(self, context, instruments, version):
                self.attempt = len(attempts) + 1
                attempts.append(instruments)
                self.loop = None

            def run_forever(self):
                if self.attempt == 1:
                    raise ConnectionError("temporary")

            def get_data(self):
                stopping.set()
                return {
                    "security_id": "1001",
                    "exchange_segment": 1,
                    "LTP": "100",
                    "LTT": NOW,
                }

        monkeypatch.setitem(
            sys.modules,
            "dhanhq",
            SimpleNamespace(MarketFeed=FakeFeed),
        )
        monkeypatch.setattr(equity_trader, "get_dhan_context", lambda: object())
        source = DhanFeedSource(SYMBOL_IDS, retry_seconds=0)
        await asyncio.wait_for(
            asyncio.to_thread(source._read_loop, seen.append, stopping),
            timeout=1,
        )
        assert len(attempts) == 2
        assert seen[0]["security_id"] == "1001"

    asyncio.run(run())


def test_unresolved_persisted_live_state_blocks_restart(tmp_path):
    async def run():
        store = EquityStateStore(tmp_path, "RELIANCE")
        await store.save(
            {
                "symbol": "RELIANCE",
                "session_date": datetime.now(equity_trader.IST).date().isoformat(),
                "position": None,
                "pending_order": True,
            }
        )
        worker = EquityWorker(
            "RELIANCE",
            "1002",
            _config(tmp_path, mode="LIVE"),
            EquityExecution("PAPER"),
            state_store=store,
        )
        with pytest.raises(RuntimeError, match="unresolved order"):
            await worker.restore()

    asyncio.run(run())
