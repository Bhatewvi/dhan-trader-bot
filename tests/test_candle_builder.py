"""
Tests for candle builder module.
"""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from candle_builder import CandleBuilder
from indicators import calculate_vwap
from models import Tick

IST = timezone(timedelta(hours=5, minutes=30))


class TestCandleBuilder:
    """Test cases for CandleBuilder class."""

    @pytest.fixture
    def candle_builder(self):
        """Create a CandleBuilder instance."""
        return CandleBuilder(timeframe_seconds=60)

    @pytest.fixture
    def sample_tick(self):
        """Create a sample tick."""
        return Tick(
            security_id="25",
            ltp=45000.0,
            timestamp=datetime.now(timezone.utc),
            volume=100,
            volume_kind="incremental",
        )

    def test_initialization(self, candle_builder):
        """Test candle builder initialization."""
        assert candle_builder.timeframe_seconds == 60
        assert candle_builder.candle_count == 0

    def test_process_tick(self, candle_builder, sample_tick):
        asyncio.run(candle_builder.process_tick(sample_tick))
        assert candle_builder.get_current_candle() is not None
        assert candle_builder.candle_count == 0

    def test_clear(self, candle_builder):
        candle_builder.clear()
        assert candle_builder.get_current_candle() is None
        assert candle_builder.candle_count == 0


def test_stale_tick_does_not_change_open_high_low_or_close():
    builder = CandleBuilder()
    start = datetime(2026, 11, 27, 9, 15, tzinfo=timezone(timedelta(hours=5, minutes=30)))

    async def run():
        await builder.process_tick(Tick("25", 100, start, 1, volume_kind="incremental"))
        await builder.process_tick(
            Tick("25", 101, start + timedelta(seconds=20), 1, volume_kind="incremental")
        )
        with pytest.raises(ValueError, match="out-of-order"):
            await builder.process_tick(
                Tick("25", 999, start + timedelta(seconds=10), 1, volume_kind="incremental")
            )

    asyncio.run(run())
    candle = builder.get_current_candle()
    assert (candle.open, candle.high, candle.low, candle.close) == (100, 101, 100, 101)


def test_missing_volume_is_not_counted_as_one():
    builder = CandleBuilder()
    start = datetime(2026, 11, 27, 9, 15, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    asyncio.run(builder.process_tick(Tick("25", 100, start)))
    candle = builder.get_current_candle()
    assert candle.volume == 0
    assert not candle.volume_complete


def test_cumulative_volume_is_not_assigned_across_a_minute_boundary():
    builder = CandleBuilder()
    start = datetime(2026, 11, 27, 9, 15, tzinfo=IST)

    async def run():
        await builder.process_tick(Tick("25", 100, start, 100, volume_kind="cumulative"))
        await builder.process_tick(
            Tick("25", 101, start + timedelta(seconds=30), 105, volume_kind="cumulative")
        )
        return await builder.process_tick(
            Tick("25", 102, start + timedelta(minutes=1), 110, volume_kind="cumulative")
        )

    completed = asyncio.run(run())
    assert completed.volume == 5
    assert not completed.volume_complete
    assert builder.get_current_candle().volume == 0
    assert not builder.get_current_candle().volume_complete
    assert completed.session_vwap is None


def test_session_vwap_survives_history_eviction_and_resets_next_day():
    builder = CandleBuilder(max_candles=2)
    start = datetime(2026, 11, 27, 9, 15, tzinfo=IST)

    async def run():
        for offset, price in enumerate((100, 110, 120, 130)):
            await builder.process_tick(
                Tick("25", price, start + timedelta(minutes=offset), 1, volume_kind="incremental")
            )
        frame = builder.get_candles_df()
        assert len(frame) == 2
        assert calculate_vwap(frame).iloc[-1] == pytest.approx(110)
        next_day = start + timedelta(days=1)
        await builder.process_tick(Tick("25", 200, next_day, 1, volume_kind="incremental"))
        await builder.process_tick(
            Tick("25", 210, next_day + timedelta(minutes=1), 1, volume_kind="incremental")
        )
        assert calculate_vwap(builder.get_candles_df()).iloc[-1] == pytest.approx(200)

    asyncio.run(run())


def test_gap_is_flagged_and_makes_later_session_vwap_unavailable():
    builder = CandleBuilder()
    start = datetime(2026, 11, 27, 9, 15, tzinfo=IST)

    async def run():
        await builder.process_tick(Tick("25", 100, start, 1, volume_kind="incremental"))
        before_gap = await builder.process_tick(
            Tick("25", 101, start + timedelta(minutes=2), 1, volume_kind="incremental")
        )
        after_gap = await builder.process_tick(
            Tick("25", 102, start + timedelta(minutes=3), 1, volume_kind="incremental")
        )
        assert before_gap.gap_after
        assert after_gap.gap_before
        assert after_gap.session_vwap is None
        assert builder.candle_count == 2

    asyncio.run(run())


@pytest.mark.parametrize("price", [0, -1, float("nan"), float("inf")])
def test_invalid_price_is_rejected(price):
    builder = CandleBuilder()
    timestamp = datetime(2026, 11, 27, 9, 15, tzinfo=IST)
    with pytest.raises(ValueError, match="LTP"):
        asyncio.run(builder.process_tick(Tick("25", price, timestamp)))


def test_naive_timestamp_and_other_security_are_rejected():
    builder = CandleBuilder()
    with pytest.raises(ValueError, match="timezone-aware"):
        asyncio.run(builder.process_tick(Tick("25", 100, datetime(2026, 11, 27))))

    async def run():
        timestamp = datetime(2026, 11, 27, 9, 15, tzinfo=IST)
        await builder.process_tick(Tick("25", 100, timestamp))
        with pytest.raises(ValueError, match="one security"):
            await builder.process_tick(Tick("13", 101, timestamp))

    asyncio.run(run())


def test_duplicate_is_ignored_and_callback_fires_once():
    completed = []
    builder = CandleBuilder(on_candle_complete=completed.append)
    start = datetime(2026, 11, 27, 9, 15, tzinfo=IST)
    first = Tick("25", 100, start, 3, volume_kind="incremental")

    async def run():
        await builder.process_tick(first)
        await builder.process_tick(first)
        await builder.process_tick(
            Tick("25", 102, start + timedelta(minutes=1), 2, volume_kind="incremental")
        )

    asyncio.run(run())
    assert len(completed) == builder.candle_count == 1
    assert completed[0].volume == 3
    assert builder.get_candles_df().iloc[0]["Close"] == 100


def test_incomplete_volume_is_missing_in_dataframe():
    builder = CandleBuilder()
    start = datetime(2026, 11, 27, 9, 15, tzinfo=IST)

    async def run():
        await builder.process_tick(Tick("25", 100, start))
        await builder.process_tick(Tick("25", 101, start + timedelta(minutes=1)))

    asyncio.run(run())
    assert builder.get_candles_df()["Volume"].isna().iloc[0]
    assert calculate_vwap(builder.get_candles_df()).isna().iloc[0]


@pytest.mark.parametrize("seconds", [300, 900])
def test_multiminute_boundary_completes_once(seconds):
    completed = []
    builder = CandleBuilder(timeframe_seconds=seconds, on_candle_complete=completed.append)
    start = datetime(2026, 11, 27, 9, 15, tzinfo=IST)

    async def run():
        await builder.process_tick(Tick("25", 100, start, 1, volume_kind="incremental"))
        await builder.process_tick(
            Tick("25", 105, start + timedelta(seconds=seconds - 1), 2, volume_kind="incremental")
        )
        await builder.process_tick(
            Tick("25", 103, start + timedelta(seconds=seconds), 3, volume_kind="incremental")
        )

    asyncio.run(run())
    assert len(completed) == 1
    assert (completed[0].open, completed[0].high, completed[0].low, completed[0].close) == (
        100, 105, 100, 105
    )
    assert completed[0].volume == 3


def test_callback_failure_does_not_duplicate_completed_candle():
    def fail(_candle):
        raise RuntimeError("queue unavailable")

    builder = CandleBuilder(on_candle_complete=fail)
    start = datetime(2026, 11, 27, 9, 15, tzinfo=IST)

    async def run():
        await builder.process_tick(Tick("25", 100, start, 1, volume_kind="incremental"))
        with pytest.raises(RuntimeError, match="queue unavailable"):
            await builder.process_tick(
                Tick("25", 101, start + timedelta(minutes=1), 1, volume_kind="incremental")
            )
        await builder.process_tick(
            Tick("25", 102, start + timedelta(minutes=1, seconds=1), 1, volume_kind="incremental")
        )

    asyncio.run(run())
    assert builder.candle_count == 1
    assert builder.get_current_candle().close == 102
