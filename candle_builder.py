"""
Candle Builder for NIFTY options trading.
Aggregates tick data into OHLCV candles.
"""

import asyncio
import math
from collections import deque
from datetime import datetime, time, timedelta
from typing import Callable, List, Optional
from zoneinfo import ZoneInfo

import pandas as pd

from config import CANDLE_TIMEFRAME_SECONDS, MIN_CANDLES_FOR_INDICATORS
from models import Candle, Tick
from utils import logger


class CandleBuilder:
    """
    Aggregates tick data into time-based OHLCV candles.
    Maintains a rolling window of candles for indicator calculation.
    """

    def __init__(
        self,
        timeframe_seconds: int = CANDLE_TIMEFRAME_SECONDS,
        max_candles: int = 100,
        on_candle_complete: Optional[Callable[[Candle], None]] = None,
        max_fill_periods: int = 0,
    ):
        """
        Initialize the candle builder.

        Args:
            timeframe_seconds: Candle timeframe in seconds (default: 60 for 1-min)
            max_candles: Maximum number of candles to keep in memory
            on_candle_complete: Callback when a new candle is completed
        """
        if (
            isinstance(timeframe_seconds, bool)
            or not isinstance(timeframe_seconds, int)
            or not 0 < timeframe_seconds <= 86400
        ):
            raise ValueError("timeframe_seconds must be an integer from 1 to 86400")
        if isinstance(max_candles, bool) or not isinstance(max_candles, int) or max_candles < 1:
            raise ValueError("max_candles must be a positive integer")
        self.timeframe_seconds = timeframe_seconds
        self.max_candles = max_candles
        self.max_fill_periods = max(0, int(max_fill_periods))
        self.on_candle_complete = on_candle_complete

        # Current candle being built
        self._current_candle: Optional[Candle] = None
        self._current_candle_start: Optional[datetime] = None
        self._ticks_in_candle: int = 0
        self._security_id: Optional[str] = None
        self._last_timestamp: Optional[datetime] = None
        self._last_tick: Optional[Tick] = None
        self._volume_anchor: Optional[tuple[datetime, int]] = None
        self._session_date = None
        self._session_price_volume = 0.0
        self._session_volume = 0
        self._session_complete = False

        # Completed candles (using deque for efficient O(1) operations)
        self._candles: deque[Candle] = deque(maxlen=max_candles)

        # Lock for thread safety
        self._lock = asyncio.Lock()

    def _get_candle_start_time(self, timestamp: datetime) -> datetime:
        """
        Calculate the start time of the candle period for a given timestamp.

        Args:
            timestamp: Tick timestamp

        Returns:
            datetime: Start of the candle period
        """
        # Align to candle boundaries
        seconds = timestamp.second + timestamp.minute * 60 + timestamp.hour * 3600
        candle_start_seconds = (
            seconds // self.timeframe_seconds
        ) * self.timeframe_seconds

        hours = candle_start_seconds // 3600
        minutes = (candle_start_seconds % 3600) // 60
        secs = candle_start_seconds % 60

        return timestamp.replace(hour=hours, minute=minutes, second=secs, microsecond=0)

    async def process_tick(self, tick: Tick) -> Optional[Candle]:
        """
        Process a new tick and update/complete candles.

        Args:
            tick: Incoming tick data

        Returns:
            Candle if a new candle was completed, None otherwise
        """
        async with self._lock:
            if (
                not isinstance(tick.timestamp, datetime)
                or tick.timestamp.tzinfo is None
                or tick.timestamp.utcoffset() is None
            ):
                raise ValueError("Tick timestamp must be timezone-aware")
            if (
                isinstance(tick.ltp, bool)
                or not isinstance(tick.ltp, (float, int))
                or not math.isfinite(tick.ltp)
                or tick.ltp <= 0
            ):
                raise ValueError("Tick LTP must be finite and positive")
            if not tick.security_id or (
                self._security_id is not None and tick.security_id != self._security_id
            ):
                raise ValueError("Candle builder requires one security ID")
            if tick.volume_kind not in {"incremental", "cumulative", "unverified"}:
                raise ValueError("Unknown tick volume semantics")
            if tick.volume is not None and (
                isinstance(tick.volume, bool)
                or not isinstance(tick.volume, int)
                or tick.volume < 0
            ):
                raise ValueError("Tick volume must be a non-negative integer")
            timestamp = tick.timestamp.astimezone(ZoneInfo("Asia/Kolkata"))
            if self._last_timestamp is not None and timestamp < self._last_timestamp:
                raise ValueError("Rejected out-of-order tick")
            if tick == self._last_tick:
                return None
            candle_start = self._get_candle_start_time(timestamp)
            delta, volume_complete, crosses_boundary = self._volume_delta(
                tick, timestamp, candle_start
            )
            completed_candle = None
            if self._current_candle_start is None:
                self._start_new_candle(tick, candle_start, delta, volume_complete)
            elif candle_start > self._current_candle_start:
                if crosses_boundary and self._current_candle is not None:
                    self._current_candle.volume_complete = False
                missing = (
                    int(
                        (candle_start - self._current_candle_start).total_seconds()
                        // self.timeframe_seconds
                    )
                    - 1
                )
                same_day = candle_start.date() == self._current_candle_start.date()
                if same_day and 0 < missing <= self.max_fill_periods:
                    # No trades in those periods: carry the last close forward.
                    completed_candle = self._complete_current_candle()
                    last_close = completed_candle.close
                    for step in range(1, missing + 1):
                        self._current_candle_start = (
                            self._current_candle_start
                            + timedelta(seconds=self.timeframe_seconds)
                        )
                        self._current_candle = Candle(
                            timestamp=self._current_candle_start,
                            open=last_close,
                            high=last_close,
                            low=last_close,
                            close=last_close,
                            volume=0,
                            volume_complete=True,
                        )
                        self._ticks_in_candle = 0
                        completed_candle = self._complete_current_candle()
                    missing = 0
                    gap = False
                else:
                    gap = missing > 0
                    if gap and same_day:
                        self._current_candle.gap_after = True
                    completed_candle = self._complete_current_candle()
                self._start_new_candle(tick, candle_start, delta, volume_complete)
                if gap and candle_start.date() == completed_candle.timestamp.date():
                    self._current_candle.gap_before = True
                    logger.warning(
                        "Missing candle periods before %s", candle_start.isoformat()
                    )
            else:
                self._update_current_candle(tick, delta, volume_complete)
            self._security_id = tick.security_id
            self._last_timestamp = timestamp
            self._last_tick = tick
            if completed_candle is not None and self.on_candle_complete:
                self.on_candle_complete(completed_candle)
            return completed_candle

    def _volume_delta(
        self, tick: Tick, timestamp: datetime, candle_start: datetime
    ) -> tuple[int, bool, bool]:
        if tick.volume_kind == "unverified" or tick.volume is None:
            self._volume_anchor = None
            return 0, False, False
        if tick.volume_kind == "incremental":
            self._volume_anchor = None
            return tick.volume, True, False
        previous = self._volume_anchor
        self._volume_anchor = (timestamp, tick.volume)
        if previous is None or previous[0].date() != timestamp.date():
            return 0, False, False
        crosses_boundary = self._get_candle_start_time(previous[0]) != candle_start
        if tick.volume < previous[1]:
            logger.warning("Cumulative volume reset for %s", tick.security_id)
            return 0, False, crosses_boundary
        if crosses_boundary:
            # A counter change across a boundary cannot be attributed to either minute.
            return 0, False, True
        return tick.volume - previous[1], True, False

    def _start_new_candle(
        self, tick: Tick, candle_start: datetime, volume: int, volume_complete: bool
    ) -> None:
        """Start a new candle with the first tick."""
        self._current_candle = Candle(
            timestamp=candle_start,
            open=tick.ltp,
            high=tick.ltp,
            low=tick.ltp,
            close=tick.ltp,
            volume=volume,
            volume_complete=volume_complete,
        )
        self._current_candle_start = candle_start
        self._ticks_in_candle = 1

    def _update_current_candle(
        self, tick: Tick, volume: int, volume_complete: bool
    ) -> None:
        """Update the current candle with a new tick."""
        if self._current_candle is None:
            return

        self._current_candle.high = max(self._current_candle.high, tick.ltp)
        self._current_candle.low = min(self._current_candle.low, tick.ltp)
        self._current_candle.close = tick.ltp
        self._current_candle.volume += volume
        self._current_candle.volume_complete &= volume_complete
        self._ticks_in_candle += 1

    def _complete_current_candle(self) -> Optional[Candle]:
        """Complete the current candle and add to history."""
        if self._current_candle is None:
            return None

        completed = self._current_candle
        session_date = completed.timestamp.date()
        if session_date != self._session_date:
            self._session_date = session_date
            self._session_price_volume = 0.0
            self._session_volume = 0
            self._session_complete = completed.timestamp.time() == time(9, 15)
        self._session_complete &= completed.volume_complete and not completed.gap_before
        self._session_price_volume += (
            (completed.high + completed.low + completed.close) / 3 * completed.volume
        )
        self._session_volume += completed.volume
        if self._session_complete and self._session_volume > 0:
            completed.session_vwap = self._session_price_volume / self._session_volume
        self._candles.append(completed)

        logger.debug(
            f"Candle completed: {completed.timestamp.strftime('%H:%M')} "
            f"O:{completed.open:.2f} H:{completed.high:.2f} "
            f"L:{completed.low:.2f} C:{completed.close:.2f} "
            f"V:{completed.volume} ({self._ticks_in_candle} ticks)"
        )

        return completed

    def get_candles_df(self) -> pd.DataFrame:
        """
        Get completed candles as a pandas DataFrame.

        Returns:
            DataFrame with OHLCV columns
        """
        if not self._candles:
            return pd.DataFrame(
                columns=["timestamp", "Open", "High", "Low", "Close", "Volume"]
            )

        data = [candle.to_dict() for candle in self._candles]
        df = pd.DataFrame(data)
        df.set_index("timestamp", inplace=True)
        df.attrs["session_vwap"] = {
            candle.timestamp: candle.session_vwap for candle in self._candles
        }
        return df

    def get_latest_candles(self, n: int = 20) -> List[Candle]:
        """
        Get the latest N completed candles.

        Args:
            n: Number of candles to return

        Returns:
            List of Candle objects
        """
        return list(self._candles)[-n:]

    def get_current_candle(self) -> Optional[Candle]:
        """Get the current in-progress candle."""
        return self._current_candle

    @property
    def candle_count(self) -> int:
        """Get number of completed candles."""
        return len(self._candles)

    @property
    def has_enough_data(self) -> bool:
        """Check if we have enough candles for indicator calculation."""
        return len(self._candles) >= MIN_CANDLES_FOR_INDICATORS

    def get_latest_close(self) -> Optional[float]:
        """Get the latest closing price."""
        if self._candles:
            return self._candles[-1].close
        return None

    def clear(self) -> None:
        """Clear all candle data."""
        self._candles.clear()
        self._current_candle = None
        self._current_candle_start = None
        self._ticks_in_candle = 0
        self._security_id = None
        self._last_timestamp = None
        self._last_tick = None
        self._volume_anchor = None
        self._session_date = None
        self._session_price_volume = 0.0
        self._session_volume = 0
        self._session_complete = False
        logger.info("Candle builder cleared")

    def flush_active_candle(self) -> None:
        """Discard only the uncompleted current candle state."""
        self._current_candle = None
        self._current_candle_start = None
        self._ticks_in_candle = 0


class MultiTimeframeCandleBuilder:
    """
    Manages multiple candle builders for different timeframes.
    Useful for multi-timeframe analysis.
    """

    def __init__(self, timeframes: List[int]):
        """
        Initialize with multiple timeframes.

        Args:
            timeframes: List of timeframe periods in seconds (e.g., [60, 300, 900])
        """
        self.builders: dict[int, CandleBuilder] = {}
        for tf in timeframes:
            self.builders[tf] = CandleBuilder(timeframe_seconds=tf)

    async def process_tick(self, tick: Tick) -> dict[int, Optional[Candle]]:
        """
        Process tick across all timeframes.

        Args:
            tick: Incoming tick data

        Returns:
            Dict mapping timeframe to completed candle (if any)
        """
        results = {}
        for tf, builder in self.builders.items():
            results[tf] = await builder.process_tick(tick)
        return results

    def get_builder(self, timeframe: int) -> Optional[CandleBuilder]:
        """Get the candle builder for a specific timeframe."""
        return self.builders.get(timeframe)
