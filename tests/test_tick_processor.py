import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from main import ScalpingBot
from models import Tick


def test_stale_tick_cannot_trigger_exit_and_queue_is_acknowledged():
    async def run():
        bot = ScalpingBot(paper_trading=True)
        bot.index_security_id = "25"
        bot.order_manager = SimpleNamespace(
            has_open_position=True,
            current_position=SimpleNamespace(security_id="OPTION"),
            check_exit_conditions=AsyncMock(),
        )
        start = datetime(2026, 11, 27, 9, 15, tzinfo=timezone(timedelta(hours=5, minutes=30)))
        bot._running = True
        processor = asyncio.create_task(bot._tick_processor())
        await bot.tick_queue.put(Tick("25", 100, start, 1, volume_kind="incremental"))
        await bot.tick_queue.put(Tick("25", 200, start - timedelta(seconds=1), 1, volume_kind="incremental"))
        await bot.tick_queue.put(Tick(
            "OPTION", 150, start + timedelta(seconds=1), 1,
            volume_kind="incremental",
        ))
        await asyncio.wait_for(bot.tick_queue.join(), timeout=1)
        bot._running = False
        processor.cancel()
        try:
            await processor
        except asyncio.CancelledError:
            pass
        bot.order_manager.check_exit_conditions.assert_awaited_once_with(150)

    asyncio.run(run())
