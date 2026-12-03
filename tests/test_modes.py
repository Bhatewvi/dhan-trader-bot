import asyncio
import importlib
import json
from pathlib import Path
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

import config
import main
from main import ScalpingBot


def test_env_loading_uses_environment_precedence(monkeypatch):
    monkeypatch.setenv("TRADING_MODE", "PAPER_END")
    monkeypatch.setenv("PAPER_END_FLATTEN_POSITIONS", "false")
    monkeypatch.setenv("INDEX_SECURITY_ID", "ENV_ID")
    reloaded = importlib.reload(config)
    try:
        assert reloaded.TRADING_MODE == "PAPER_END"
        assert reloaded.PAPER_END_FLATTEN_POSITIONS is False
        assert reloaded.INDEX_SECURITY_ID == "ENV_ID"
    finally:
        monkeypatch.delenv("TRADING_MODE", raising=False)
        monkeypatch.delenv("PAPER_END_FLATTEN_POSITIONS", raising=False)
        monkeypatch.delenv("INDEX_SECURITY_ID", raising=False)
        importlib.reload(config)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("PAPER", "PAPER"),
        ("PAPER_END", "PAPER_END"),
        ("LIVE", "LIVE"),
    ],
)
def test_mode_resolution(value, expected):
    assert config.resolve_trading_mode(value) == expected


def test_invalid_mode_is_rejected():
    with pytest.raises(ValueError, match="PAPER"):
        config.resolve_trading_mode("REPLAY")


def test_live_mode_is_fail_closed_when_flags_are_missing(monkeypatch):
    monkeypatch.setattr(config, "LIVE_TRADING_MODE", False)
    monkeypatch.setattr(config, "ALLOW_LIVE_ORDERS", False)
    monkeypatch.setattr(config, "LIVE_FEED_VALIDATED", False)
    monkeypatch.setattr(config, "LIVE_ORDER_GUARD_VALIDATED", False)
    monkeypatch.setattr(config, "FEED_MODE", "PAPER")
    monkeypatch.setattr(config, "WS_SUBSCRIPTION_MODE", "FULL")
    monkeypatch.setattr(config, "CLIENT_ID", "client")
    monkeypatch.setattr(config, "ACCESS_TOKEN", "token")

    with pytest.raises(RuntimeError, match="fail-closed"):
        config.validate_live_mode("LIVE")


def test_live_bot_is_not_constructed_without_guards(monkeypatch):
    monkeypatch.setattr(main, "TRADING_MODE", "PAPER")
    with pytest.raises(RuntimeError, match="fail-closed"):
        ScalpingBot(paper_trading=False, trading_mode="LIVE")


def test_live_order_manager_is_not_constructed_without_guards():
    from order_manager import OrderManager

    with pytest.raises(RuntimeError, match="fail-closed"):
        OrderManager(paper_trading=False)


def test_sensex_env_example_has_paper_defaults_blank_credentials_and_fixed_risk():
    values = {}
    for line in (Path(__file__).resolve().parents[1] / ".env.example").read_text().splitlines():
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key] = value
    assert values["TRADING_MODE"] == "PAPER"
    assert values["PAPER_TRADING"] == "true"
    for flag in (
        "LIVE_TRADING_MODE", "ALLOW_LIVE_ORDERS",
        "LIVE_FEED_VALIDATED", "LIVE_ORDER_GUARD_VALIDATED",
    ):
        assert values[flag] == "false"
    for credential in (
        "DHAN_CLIENT_ID", "DHAN_ACCESS_TOKEN", "DHAN_PIN",
        "DHAN_TOTP_CODE", "DHAN_TOTP_SECRET",
    ):
        assert values[credential] == ""
    assert values["INDEX_SYMBOL"] == "SENSEX"
    assert values["INDEX_EXCHANGE_SEGMENT"] == "IDX_I"
    assert values["OPTION_EXCHANGE_SEGMENT"] == "BSE_FNO"
    assert values["FUTURES_EXCHANGE_SEGMENT"] == "BSE_FNO"
    assert values["STOP_LOSS_POINTS"] == "15.0"
    assert values["TARGET_POINTS"] == "25.0"
    assert values["TRAILING_STOP_ACTIVATION_POINTS"] == "20.0"
    assert values["TRAILING_STOP_DISTANCE_POINTS"] == "5.0"


def test_main_option_trailing_stop_activates_at_twenty_and_never_widens(monkeypatch):
    import order_manager
    from order_manager import OrderManager

    monkeypatch.setattr(order_manager, "TRAILING_STOP_ENABLED", True)

    async def run():
        manager = OrderManager.__new__(OrderManager)
        position = SimpleNamespace(
            entry_price=100.0, stop_loss=85.0, target=125.0, trailing_peak=None,
        )
        manager._current_position = position
        await manager.update_trailing_sl(119.99)
        assert position.stop_loss == 85.0
        await manager.update_trailing_sl(120.0)
        assert position.stop_loss == 115.0
        await manager.update_trailing_sl(130.0)
        assert position.stop_loss == 125.0
        await manager.update_trailing_sl(126.0)
        assert position.stop_loss == 125.0

    asyncio.run(run())


@pytest.mark.parametrize(
    ("price", "reason"), [(85.0, "STOP_LOSS"), (125.0, "TARGET")]
)
def test_order_manager_option_premium_stop_and_target(price, reason):
    from order_manager import OrderManager
    from models import OptionType, Position

    async def run():
        manager = OrderManager.__new__(OrderManager)
        position = Position(
            security_id="OPTION",
            symbol="SENSEX 84000 CE",
            option_type=OptionType.CALL,
            strike=84000,
            quantity=20,
            entry_price=100.0,
            entry_time=datetime.now(),
            order_id="paper-order",
            stop_loss=85.0,
            target=125.0,
        )
        manager._current_position = position
        manager._exit_position = AsyncMock()
        await manager.check_exit_conditions(price)
        manager._exit_position.assert_awaited_once_with(price, reason)

    asyncio.run(run())


def test_paper_end_stops_entries_and_writes_summary(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "PAPER_END_FLATTEN_POSITIONS", False)
    monkeypatch.setattr(main, "PAPER_END_FINALIZE_METRICS", True)
    monkeypatch.setattr(main, "PAPER_END_SAVE_SUMMARY", True)
    monkeypatch.setattr(
        main,
        "PAPER_END_SUMMARY_PATH",
        str(tmp_path / "paper_end_summary.json"),
    )

    async def run():
        bot = ScalpingBot(paper_trading=True, trading_mode="PAPER_END")
        bot.order_manager = SimpleNamespace(
            has_open_position=False,
            daily_stats=SimpleNamespace(
                total_trades=2,
                winning_trades=1,
                losing_trades=1,
                total_pnl=25.0,
            ),
            close_all_positions=AsyncMock(),
        )
        await bot.enter_paper_end("TEST")
        return bot

    bot = asyncio.run(run())
    assert bot.trading_mode == "PAPER_END"
    assert bot.alpha_engine._entries_enabled is False

    summary_path = tmp_path / "paper_end_summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["mode"] == "PAPER_END"
    assert summary["simulated"] is True
    assert summary["live_orders_enabled"] is False
    assert summary["trades"]["modeled_pnl"] == 25.0
    assert summary["live_metrics"]["ltt"] == "NOT_OBSERVED"


def test_paper_end_closeout_calls_paper_exit_only_when_enabled(monkeypatch):
    monkeypatch.setattr(main, "PAPER_END_FLATTEN_POSITIONS", True)
    monkeypatch.setattr(main, "PAPER_END_FINALIZE_METRICS", False)
    monkeypatch.setattr(main, "PAPER_END_SAVE_SUMMARY", False)

    async def run():
        bot = ScalpingBot(paper_trading=True, trading_mode="PAPER_END")
        bot.order_manager = SimpleNamespace(
            has_open_position=True,
            daily_stats=SimpleNamespace(
                total_trades=0,
                winning_trades=0,
                losing_trades=0,
                total_pnl=0,
            ),
            close_all_positions=AsyncMock(),
        )
        await bot.enter_paper_end("TEST_FLATTEN")
        bot.order_manager.close_all_positions.assert_awaited_once_with("PAPER_END")

    asyncio.run(run())


def test_pre_market_start_waits_and_can_be_cancelled(monkeypatch):
    class BeforeOpen(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 30, 9, 10, tzinfo=tz)

    monkeypatch.setattr(main, "datetime", BeforeOpen)
    monkeypatch.setattr(main, "is_market_hours", lambda: False)
    monkeypatch.setattr(main, "time_to_market_open", lambda: timedelta(minutes=5))

    async def run():
        bot = ScalpingBot(trading_mode="PAPER")
        bot.market_feed.start = AsyncMock()
        task = asyncio.create_task(bot.start())
        await asyncio.sleep(0.01)
        assert not task.done()
        bot.market_feed.start.assert_not_awaited()
        bot.request_shutdown()
        await asyncio.wait_for(task, timeout=1)
        bot.market_feed.start.assert_not_awaited()

    asyncio.run(run())


def test_pre_market_start_launches_workers_after_open(monkeypatch):
    class BeforeOpen(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 30, 9, 10, tzinfo=tz)

    monkeypatch.setattr(main, "datetime", BeforeOpen)
    monkeypatch.setattr(main, "is_market_hours", lambda: False)
    monkeypatch.setattr(main, "time_to_market_open", lambda: timedelta(milliseconds=10))

    async def run():
        bot = ScalpingBot(trading_mode="PAPER")

        async def feed_start():
            bot.request_shutdown()

        bot.market_feed.start = AsyncMock(side_effect=feed_start)
        bot.market_feed.stop = AsyncMock()
        await asyncio.wait_for(bot.start(), timeout=1)
        bot.market_feed.start.assert_awaited_once()

    asyncio.run(run())


def test_three_pm_cutoff_timer_stops_entries_and_square_off_ignores_optional_flatten(
    monkeypatch,
):
    class BeforeCutoff(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 30, 14, 59, 59, tzinfo=tz)

    monkeypatch.setattr(main, "datetime", BeforeCutoff)
    monkeypatch.setattr(main, "TRADING_END_TIME", "15:30")
    monkeypatch.setattr(main, "PAPER_END_FLATTEN_POSITIONS", False)
    sleep = AsyncMock()
    monkeypatch.setattr(main.asyncio, "sleep", sleep)

    async def run():
        bot = ScalpingBot(trading_mode="PAPER")
        bot.order_manager = SimpleNamespace(
            has_open_position=True, close_all_positions=AsyncMock(),
            daily_stats=SimpleNamespace(
                total_trades=0, winning_trades=0, losing_trades=0,
                win_rate=0, total_pnl=0, orders_placed=0,
            ),
        )
        bot.market_feed.stop = AsyncMock()
        await bot._session_cutoff()
        sleep.assert_awaited_once_with(1.0)
        assert not bot.alpha_engine._entries_enabled
        assert bot._shutdown_event.is_set()
        await bot.shutdown()
        bot.order_manager.close_all_positions.assert_awaited_once_with("SHUTDOWN")

    asyncio.run(run())


def test_three_pm_cutoff_refuses_to_start_market_workers(monkeypatch):
    class AfterCutoff(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 30, 15, 0, tzinfo=tz)

    monkeypatch.setattr(main, "datetime", AfterCutoff)

    async def run():
        bot = ScalpingBot(trading_mode="PAPER")
        bot.market_feed.start = AsyncMock()
        bot.market_feed.stop = AsyncMock()
        await bot.start()
        bot.market_feed.start.assert_not_awaited()
        assert bot._shutdown_event.is_set()

    asyncio.run(run())


def test_three_pm_cutoff_blocks_buys_but_allows_risk_reducing_exits(monkeypatch):
    import order_manager

    class AfterCutoff(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 30, 15, 0, tzinfo=tz)

    monkeypatch.setattr(order_manager, "datetime", AfterCutoff)

    async def run():
        manager = order_manager.OrderManager(paper_trading=True)
        manager._daily_stats.total_pnl = -order_manager.MAX_DAILY_LOSS
        manager.get_option_ltp = AsyncMock()
        assert await manager.place_order("fixture", "BUY", quantity=1, price=100) is None
        manager.get_option_ltp.assert_not_awaited()
        exit_order = await manager.place_order("fixture", "SELL", quantity=1, price=100)
        assert exit_order is not None
        assert exit_order.filled_quantity == 1
        assert manager.dhan is None

    asyncio.run(run())


def test_three_pm_cutoff_blocks_buy_when_ltp_returns_late(monkeypatch):
    import order_manager

    clock = [datetime(2026, 11, 30, 14, 59, 59, tzinfo=ZoneInfo("Asia/Kolkata"))]

    class CutoffClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    async def run():
        manager = order_manager.OrderManager(paper_trading=True)

        async def late_ltp(_security_id):
            clock[0] = clock[0].replace(hour=15, minute=0, second=0)
            return 100

        monkeypatch.setattr(order_manager, "datetime", CutoffClock)
        manager.get_option_ltp = AsyncMock(side_effect=late_ltp)
        manager._simulate_order = AsyncMock()
        assert await manager.place_order("fixture", "BUY", quantity=1) is None
        manager._simulate_order.assert_not_awaited()

    asyncio.run(run())


def test_failed_square_off_retains_the_position():
    import order_manager

    async def run():
        manager = order_manager.OrderManager(paper_trading=True)
        position = SimpleNamespace(
            security_id="fixture", quantity=1, entry_price=100, order_id="entry",
        )
        manager._current_position = position
        manager._positions["entry"] = position
        manager.place_order = AsyncMock(return_value=None)
        await manager._exit_position(110, "SESSION_CUTOFF")
        assert manager.current_position is position
        assert manager._positions["entry"] is position
        assert manager.daily_stats.total_trades == 0

    asyncio.run(run())
