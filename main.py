"""
Main application for NIFTY options trading.
Orchestrates all components with async event-driven architecture.
"""

import asyncio
import json
import signal
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from candle_builder import CandleBuilder
from config import (
    CANDLE_TIMEFRAME_SECONDS,
    INDEX_SECURITY_ID,
    INDEX_SYMBOL,
    PAPER_END_FINALIZE_METRICS,
    PAPER_END_FLATTEN_POSITIONS,
    PAPER_END_SAVE_SUMMARY,
    PAPER_END_SUMMARY_PATH,
    PAPER_TRADING,
    TRADING_MODE,
    TRADING_END_TIME,
    TRADING_START_TIME,
    preflight_live_auth,
    resolve_trading_mode,
    validate_live_mode,
)
from market_feed import MarketFeedHandler, MockMarketFeed
from instrument_master import load_instrument_master, resolve_index_security_id
from models import Candle, Signal, Tick
from order_manager import OrderManager
from strategy import AlphaEngine
from utils import is_market_hours, logger, time_to_market_open, trading_deadline


IST = ZoneInfo("Asia/Kolkata")


class ScalpingBot:
    """
    Main orchestrator for the configured index options bot.

    Architecture:
    ┌─────────────────┐    ┌─────────────────┐    ┌─────────────────┐
    │  Market Feed    │───▶│  Candle Builder │───▶│  Alpha Engine   │
    │  (Producer)     │    │  (Aggregator)   │    │  (Strategy)     │
    └─────────────────┘    └─────────────────┘    └─────────────────┘
                                                           │
                                                           ▼
    ┌─────────────────┐    ┌─────────────────┐    ┌─────────────────┐
    │  Position Mgr   │◀───│  Order Manager  │◀───│  Signal Queue   │
    │  (Risk)         │    │  (Executor)     │    │  (Consumer)     │
    └─────────────────┘    └─────────────────┘    └─────────────────┘
    """

    def __init__(
        self,
        paper_trading: bool = PAPER_TRADING,
        trading_mode: str = TRADING_MODE,
    ):
        """
        Initialize the scalping bot.

        Args:
            paper_trading: If True, run in simulation mode
        """
        self.trading_mode = resolve_trading_mode(trading_mode)
        if self.trading_mode == "LIVE":
            validate_live_mode("LIVE")
            paper_trading = False
        else:
            paper_trading = True
        self.paper_trading = paper_trading
        self._paper_end_active = self.trading_mode == "PAPER_END"
        self._paper_end_finalized = False
        self._session_started_at = datetime.now().isoformat()
        self._running = False
        self._shutdown_event = asyncio.Event()
        self.index_security_id = (
            INDEX_SECURITY_ID if INDEX_SECURITY_ID else f"PAPER_{INDEX_SYMBOL}"
        )
        self._option_subscription_id: str | None = None

        # Initialize queues for async communication
        self.tick_queue: asyncio.Queue[Tick] = asyncio.Queue(maxsize=1000)
        self.candle_queue: asyncio.Queue[Candle] = asyncio.Queue(maxsize=100)
        self.signal_queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=10)

        # Initialize components
        self.candle_builder = CandleBuilder(
            timeframe_seconds=CANDLE_TIMEFRAME_SECONDS,
            on_candle_complete=self._on_candle_complete_sync,
        )

        # Market feed (mock for paper trading)
        if paper_trading:
            self.market_feed = MockMarketFeed(
                self.tick_queue, security_id=self.index_security_id
            )
        else:
            self.market_feed = MarketFeedHandler(self.tick_queue)

        # Strategy engine
        self.alpha_engine = AlphaEngine(
            candle_builder=self.candle_builder, on_signal=self._on_signal
        )
        self.alpha_engine.set_entries_enabled(not self._paper_end_active)

        # Order manager
        self.order_manager = OrderManager(paper_trading=paper_trading)

        # Tasks
        self._tasks: list[asyncio.Task] = []

    def _on_candle_complete_sync(self, candle: Candle) -> None:
        """Sync callback when candle completes (puts to queue)."""
        try:
            self.candle_queue.put_nowait(candle)
        except asyncio.QueueFull:
            logger.warning("Candle queue full, dropping candle")

    async def _on_signal(
        self, signal: Signal, spot_price: float, atm_strike: int
    ) -> None:
        """Async callback when signal is generated."""
        await self.signal_queue.put(
            {
                "signal": signal,
                "spot_price": spot_price,
                "atm_strike": atm_strike,
                "timestamp": datetime.now(),
            }
        )

    async def _tick_processor(self) -> None:
        """
        Consumer coroutine: Processes ticks and builds candles.
        """
        logger.info("📊 Tick processor started")

        try:
            while self._running:
                try:
                    tick = await asyncio.wait_for(self.tick_queue.get(), timeout=1.0)

                    try:
                        if tick.security_id == self.index_security_id:
                            await self.candle_builder.process_tick(tick)
                        elif self.order_manager.has_open_position:
                            position = self.order_manager.current_position
                            if position and tick.security_id == str(position.security_id):
                                await self.order_manager.check_exit_conditions(tick.ltp)
                                if (
                                    not self.order_manager.has_open_position
                                    and not self.paper_trading
                                ):
                                    await self.market_feed.unsubscribe_option(
                                        position.security_id
                                    )
                    finally:
                        self.tick_queue.task_done()

                except asyncio.TimeoutError:
                    continue
                except Exception as e:
                    logger.error(f"Tick processor error: {e}")

        except asyncio.CancelledError:
            logger.info("Tick processor cancelled")
            raise

    async def _signal_processor(self) -> None:
        """
        Consumer coroutine: Processes completed candles and generates signals.
        """
        logger.info("🧠 Signal processor started")

        try:
            while self._running:
                try:
                    candle = await asyncio.wait_for(
                        self.candle_queue.get(), timeout=1.0
                    )

                    if self._paper_end_active:
                        self.candle_queue.task_done()
                        continue

                    # Update alpha engine's position status
                    self.alpha_engine.set_position_open(
                        self.order_manager.has_open_position
                    )

                    # Process candle for signals
                    await self.alpha_engine.process_candle(candle)

                    self.candle_queue.task_done()

                except asyncio.TimeoutError:
                    continue
                except Exception as e:
                    logger.error(f"Signal processor error: {e}")

        except asyncio.CancelledError:
            logger.info("Signal processor cancelled")
            raise

    async def _order_executor(self) -> None:
        """
        Consumer coroutine: Executes orders from signal queue.
        """
        logger.info("💰 Order executor started")

        try:
            while self._running:
                try:
                    await self.order_manager.reconcile_pending_orders()
                    position = self.order_manager.current_position
                    active_option_id = (
                        str(position.security_id)
                        if position is not None
                        else self.order_manager.pending_entry_security_id
                    )
                    if not self.paper_trading:
                        if active_option_id:
                            await self.market_feed.subscribe_option(active_option_id)
                            self._option_subscription_id = active_option_id
                        elif self._option_subscription_id:
                            await self.market_feed.unsubscribe_option(
                                self._option_subscription_id
                            )
                            self._option_subscription_id = None

                    signal_data = await asyncio.wait_for(
                        self.signal_queue.get(), timeout=1.0
                    )

                    signal = signal_data["signal"]
                    spot_price = signal_data["spot_price"]
                    atm_strike = signal_data["atm_strike"]

                    if self._paper_end_active or self.trading_mode == "PAPER_END":
                        self.signal_queue.task_done()
                        continue

                    # Execute the signal
                    position = await self.order_manager.execute_signal(
                        signal, spot_price, atm_strike
                    )

                    if position:
                        logger.info(f"Position opened: {position.symbol}")
                        if not self.paper_trading:
                            try:
                                await self.market_feed.subscribe_option(
                                    position.security_id
                                )
                            except Exception:
                                self.request_shutdown()
                                raise
                    elif not self.paper_trading:
                        pending_option_id = self.order_manager.pending_entry_security_id
                        if pending_option_id:
                            await self.market_feed.subscribe_option(pending_option_id)
                            self._option_subscription_id = pending_option_id

                    self.signal_queue.task_done()

                except asyncio.TimeoutError:
                    continue
                except Exception as e:
                    logger.error(f"Order executor error: {e}")

        except asyncio.CancelledError:
            logger.info("Order executor cancelled")
            raise

    async def _session_cutoff(self) -> None:
        now = datetime.now(IST)
        deadline = trading_deadline(now, TRADING_END_TIME)
        await asyncio.sleep(max(0.0, (deadline - now).total_seconds()))
        self.alpha_engine.set_entries_enabled(False)
        logger.warning("Session cutoff reached; stopping entries and closing positions")
        self.request_shutdown()

    async def _heartbeat(self) -> None:
        """
        Periodic heartbeat for monitoring and maintenance.
        """
        logger.info("💓 Heartbeat started")

        try:
            while self._running:
                await asyncio.sleep(60)  # Every minute

                # Log status
                stats = self.order_manager.daily_stats
                logger.info(
                    f"📈 Status: "
                    f"Candles: {self.candle_builder.candle_count} | "
                    f"Trades: {stats.total_trades} | "
                    f"P&L: {stats.total_pnl:+.2f} | "
                    f"Orders: {stats.orders_placed}"
                )

                if self._paper_end_active:
                    continue

                try:
                    end_hour, end_minute = map(int, TRADING_END_TIME.split(":", 1))
                    now = datetime.now()
                    if now.hour > end_hour or (
                        now.hour == end_hour and now.minute >= end_minute
                    ):
                        await self.enter_paper_end("TRADING_END_TIME")
                        continue
                except (TypeError, ValueError):
                    logger.error("Invalid TRADING_END_TIME; using market-close shutdown")

                # Check if market is still open
                if not is_market_hours():
                    logger.info("Market closed. Shutting down...")
                    await self.shutdown()

        except asyncio.CancelledError:
            raise

    async def start(self) -> None:
        """Start the scalping bot."""
        logger.info("=" * 60)

        if datetime.now().weekday() > 4:
            logger.warning(
                "Weekend detected; refusing to start market workers. "
                "Next market session is 09:15 IST on the next weekday."
            )
            self._running = False
            await self.enter_paper_end("WEEKEND_SAFE_DEFAULT")
            self._shutdown_event.set()
            return
        now = datetime.now(IST)
        if now >= trading_deadline(now, TRADING_END_TIME):
            logger.warning("Session cutoff reached; refusing to start market workers")
            await self.shutdown()
            return
        if not self.paper_trading:
            master = await asyncio.to_thread(load_instrument_master)
            self.index_security_id = resolve_index_security_id(master, INDEX_SYMBOL)
            self.market_feed.add_index(self.index_security_id)
            self.order_manager.index_security_id = self.index_security_id
            self.order_manager.instrument_master = master
        logger.info(f"{INDEX_SYMBOL} SCALPING BOT STARTING")
        logger.info(
            f"   Mode: {'PAPER TRADING' if self.paper_trading else 'LIVE TRADING'}"
        )
        logger.info("=" * 60)

        # Check market hours
        if not is_market_hours():
            time_to_open = time_to_market_open()
            if time_to_open:
                logger.info(f"Market closed. Opening in: {time_to_open}")
                now = datetime.now()
                if (now + time_to_open).date() == now.date():
                    logger.info("Waiting for market to open...")
                    try:
                        await asyncio.wait_for(
                            self._shutdown_event.wait(),
                            timeout=time_to_open.total_seconds(),
                        )
                        return
                    except asyncio.TimeoutError:
                        pass

        self._running = True

        # Start all coroutines
        self._tasks = [
            asyncio.create_task(self.market_feed.start(), name="market_feed"),
            asyncio.create_task(self._tick_processor(), name="tick_processor"),
            asyncio.create_task(self._signal_processor(), name="signal_processor"),
            asyncio.create_task(self._order_executor(), name="order_executor"),
            asyncio.create_task(self._heartbeat(), name="heartbeat"),
            asyncio.create_task(self._session_cutoff(), name="session_cutoff"),
        ]

        # Wait for shutdown signal
        try:
            await self._shutdown_event.wait()
        except asyncio.CancelledError:
            pass
        finally:
            await self.shutdown()

    async def enter_paper_end(self, reason: str) -> None:
        """Stop paper entries and perform a configured paper wind-down."""
        if self.trading_mode not in {"PAPER", "PAPER_END"}:
            return
        self.trading_mode = "PAPER_END"
        self._paper_end_active = True
        self.alpha_engine.set_entries_enabled(False)
        logger.info(f"[PAPER_END] Entry generation disabled ({reason})")

        if PAPER_END_FLATTEN_POSITIONS and self.order_manager.has_open_position:
            await self.order_manager.close_all_positions("PAPER_END")

        await self._finalize_paper_end(reason)

    async def _finalize_paper_end(self, reason: str) -> None:
        """Close active candle state and write one structured paper summary."""
        if self._paper_end_finalized:
            return
        self._paper_end_finalized = True

        active_candle = self.candle_builder.get_current_candle()
        completed_candles = self.candle_builder.candle_count
        if active_candle is not None:
            logger.info(
                "[PAPER_END] Active candle is being flushed without fabricated ticks"
            )
        self.candle_builder.flush_active_candle()

        if not PAPER_END_FINALIZE_METRICS:
            return

        stats = self.order_manager.daily_stats
        summary = {
            "mode": "PAPER_END",
            "reason": reason,
            "session_window": {
                "start": TRADING_START_TIME,
                "end": TRADING_END_TIME,
                "started_at": self._session_started_at,
                "ended_at": datetime.now().isoformat(),
            },
            "simulated": True,
            "completed_candles": completed_candles,
            "active_candle_discarded": active_candle is not None,
            "signals": self.alpha_engine.stats,
            "trades": {
                "total": stats.total_trades,
                "winning": stats.winning_trades,
                "losing": stats.losing_trades,
                "modeled_pnl": stats.total_pnl,
                "fees": "NOT_OBSERVED",
                "slippage": "NOT_OBSERVED",
            },
            "live_metrics": {
                "ltt": "NOT_OBSERVED",
                "volume_semantics": "UNVERIFIED",
                "scrip_master": "UNVERIFIED",
                "live_websocket": "NOT_OBSERVED",
                "live_reconnect": "NOT_OBSERVED",
                "live_queue_overflow": "NOT_OBSERVED",
            },
            "live_orders_enabled": False,
        }

        if PAPER_END_SAVE_SUMMARY:
            output = Path(PAPER_END_SUMMARY_PATH)
            if not output.is_absolute():
                output = Path(__file__).resolve().parent / output
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(
                json.dumps(summary, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            logger.info(f"[PAPER_END] Summary saved to {output}")

    async def shutdown(self) -> None:
        """Gracefully shutdown the bot."""
        logger.info("🛑 Initiating shutdown...")

        self._running = False

        if self._paper_end_active:
            await self._finalize_paper_end("SHUTDOWN")

        # Close any open positions
        if self.order_manager.has_open_position:
            logger.info("Closing open positions...")
            await self.order_manager.close_all_positions("SHUTDOWN")
            if self.order_manager.has_open_position:
                logger.error("Shutdown could not confirm position closure; position remains open")

        # Stop market feed
        await self.market_feed.stop()

        # Cancel all tasks
        for task in self._tasks:
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        # Log final stats
        stats = self.order_manager.daily_stats
        logger.info("=" * 60)
        logger.info("📊 FINAL SESSION STATISTICS")
        logger.info(f"   Total Trades: {stats.total_trades}")
        logger.info(f"   Winning: {stats.winning_trades}")
        logger.info(f"   Losing: {stats.losing_trades}")
        logger.info(f"   Win Rate: {stats.win_rate:.1f}%")
        logger.info(f"   Total P&L: {stats.total_pnl:+.2f}")
        logger.info(f"   Orders Placed: {stats.orders_placed}")
        logger.info("=" * 60)
        logger.info("Bot shutdown complete.")

        self._shutdown_event.set()

    def request_shutdown(self) -> None:
        """Request async shutdown (can be called from signal handler)."""
        self._shutdown_event.set()


def setup_signal_handlers(bot: ScalpingBot) -> None:
    """Setup OS signal handlers for graceful shutdown."""

    def signal_handler(signum, frame):
        logger.info(f"Received signal {signum}")
        bot.request_shutdown()

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)


async def test_connection() -> bool:
    """Test API connection before starting."""
    try:
        from dhanhq import dhanhq

        from config import get_dhan_context

        dhan_context = get_dhan_context()
        dhan = dhanhq(dhan_context)

        # Try to fetch fund limits as a test
        result = dhan.get_fund_limits()

        if result and "status" in result:
            logger.info("[OK] API connection successful")
            return True
        else:
            logger.error(f"API test failed: {result}")
            return False

    except Exception as e:
        logger.error(f"API connection test failed: {e}")
        return False


async def main():
    """Main entry point."""
    import argparse

    parser = argparse.ArgumentParser(description=f"{INDEX_SYMBOL} options bot")
    parser.add_argument(
        "--paper",
        action="store_true",
        help="Run the existing paper-trading flow",
    )
    parser.add_argument(
        "--paper-end",
        action="store_true",
        help="Run PAPER_END wind-down and summary mode",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Request live mode (still requires all fail-closed environment guards)",
    )
    parser.add_argument(
        "--test-connection", action="store_true", help="Test API connection and exit"
    )

    args = parser.parse_args()

    # Test connection mode
    if args.test_connection:
        success = await test_connection()
        sys.exit(0 if success else 1)

    if args.live:
        requested_mode = "LIVE"
    elif args.paper_end:
        requested_mode = "PAPER_END"
    elif args.paper:
        requested_mode = "PAPER"
    else:
        requested_mode = resolve_trading_mode()

    paper_trading = requested_mode != "LIVE"

    if requested_mode == "LIVE":
        validate_live_mode("LIVE")
        try:
            preflight_live_auth()
        except RuntimeError as error:
            logger.error(str(error))
            raise
        logger.warning("⚠️  LIVE TRADING MODE - Real money at risk!")
        logger.warning("Press Ctrl+C within 5 seconds to cancel...")
        await asyncio.sleep(5)

    # Create and start bot
    bot = ScalpingBot(
        paper_trading=paper_trading,
        trading_mode=requested_mode,
    )

    # Setup signal handlers
    setup_signal_handlers(bot)

    # Run the bot
    try:
        await bot.start()
    except KeyboardInterrupt:
        logger.info("Keyboard interrupt received")
        await bot.shutdown()
    except Exception as e:
        logger.error(f"Bot crashed: {e}")
        await bot.shutdown()
        raise


if __name__ == "__main__":
    # Run the async main function
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
