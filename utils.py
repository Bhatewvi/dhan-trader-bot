"""
Utility functions for NIFTY options trading.
Includes expiry calculation, throttling, logging, and helper functions.
"""

import asyncio
import functools
import logging
import os
import random
import time
from datetime import date, datetime, time as clock_time, timedelta
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from config import LOG_FILE, LOG_LEVEL, STRIKE_INTERVAL

# =============================================================================
# LOGGING SETUP
# =============================================================================


class SafeStreamHandler(logging.StreamHandler):
    """Stream handler that safely encodes Unicode for Windows console."""

    def emit(self, record):
        try:
            msg = self.format(record)
            # Replace Unicode characters that Windows console can't handle
            safe_msg = msg.encode("ascii", "replace").decode("ascii")
            stream = self.stream
            stream.write(safe_msg + self.terminator)
            self.flush()
        except Exception:
            self.handleError(record)


def setup_logging() -> logging.Logger:
    """Configure and return the main logger."""
    # Create logs directory if it doesn't exist
    log_dir = os.path.dirname(LOG_FILE)
    if log_dir and not os.path.exists(log_dir):
        os.makedirs(log_dir)

    # Configure logger
    logger = logging.getLogger("scalping_bot")
    logger.setLevel(getattr(logging, LOG_LEVEL))

    # File handler (with UTF-8 encoding for full emoji support in logs)
    file_handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)

    # Console handler (safe for Windows)
    console_handler = SafeStreamHandler()
    console_handler.setLevel(getattr(logging, LOG_LEVEL))

    # Formatter
    formatter = logging.Formatter(
        "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    file_handler.setFormatter(formatter)
    console_handler.setFormatter(formatter)

    # Add handlers
    if not logger.handlers:
        logger.addHandler(file_handler)
        logger.addHandler(console_handler)

    return logger


# Global logger instance
logger = setup_logging()


class CircuitOpenError(RuntimeError):
    """Raised when a transient-data circuit is open for a non-protective request."""


class CircuitBreaker:
    def __init__(
        self, failure_threshold=3, base_delay=1.0, max_delay=30.0, jitter=0.5
    ):
        self.failure_threshold = failure_threshold
        self.base_delay = base_delay
        self.max_delay = max_delay
        self.jitter = jitter
        self.state = "CLOSED"
        self.failures = 0
        self.retry_at = 0.0

    def allow_request(self):
        now = time.monotonic()
        if self.state == "OPEN":
            if now < self.retry_at:
                return False
            self.state = "HALF_OPEN"
            logger.info("PAPER_DATA_CIRCUIT state=HALF_OPEN")
        return True

    def record_success(self):
        was_half_open = self.state == "HALF_OPEN"
        self.state = "CLOSED"
        self.failures = 0
        self.retry_at = 0.0
        if was_half_open:
            logger.info("PAPER_DATA_CIRCUIT state=CLOSED")

    def record_failure(self):
        self.failures += 1
        if self.state == "HALF_OPEN" or self.failures >= self.failure_threshold:
            exponent = min(16, max(0, self.failures - self.failure_threshold))
            delay = min(self.max_delay, self.base_delay * (2 ** exponent))
            jitter = random.uniform(0.0, min(self.jitter, self.max_delay - delay))
            self.retry_at = time.monotonic() + delay + jitter
            self.state = "OPEN"
            logger.warning(
                "PAPER_DATA_CIRCUIT state=OPEN retry_after_seconds=%.1f",
                delay + jitter,
            )

    def record_non_transient_failure(self):
        if self.state == "HALF_OPEN":
            self.record_failure()


# =============================================================================
# EXPIRY DATE CALCULATION
# =============================================================================


def get_next_weekly_expiry(reference_date: Optional[datetime] = None) -> datetime:
    """
    Calculate the next Tuesday expiry for paper-only mock option tokens.

    Live contracts use the expiry list returned by the exchange API.

    Args:
        reference_date: Date to calculate from (default: today)

    Returns:
        datetime: Next Tuesday expiry date
    """
    if reference_date is None:
        reference_date = datetime.now()

    # Tuesday is weekday 1 (Monday=0, Tuesday=1)
    days_until_tuesday = (1 - reference_date.weekday()) % 7

    # If today is Tuesday after market hours, get next week's expiry
    if days_until_tuesday == 0 and reference_date.hour >= 15:
        days_until_tuesday = 7

    expiry_date = reference_date + timedelta(days=days_until_tuesday)

    # Return date at market close time
    return expiry_date.replace(hour=15, minute=30, second=0, microsecond=0)


def select_active_expiry(
    expiries: object, reference_date: Optional[date] = None
) -> str:
    """Select the nearest non-expired date from the broker's expiry list."""
    if not isinstance(expiries, list) or not expiries:
        raise ValueError("Invalid option expiry response")
    today = reference_date or date.today()
    eligible: list[tuple[date, str]] = []
    for expiry in expiries:
        if not isinstance(expiry, str):
            raise ValueError("Invalid option expiry")
        try:
            expiry_date = date.fromisoformat(expiry)
        except ValueError as error:
            raise ValueError("Invalid option expiry") from error
        if expiry_date >= today:
            eligible.append((expiry_date, expiry))
    if not eligible:
        raise ValueError("No current option expiry")
    return min(eligible)[1]


def option_expiry_context(expiry: object, reference_date: date) -> dict[str, object]:
    """Return observed DTE/day context for a broker-listed option expiry."""
    unknown = {
        "dte": "NOT_OBSERVED",
        "is_expiry_day": "NOT_OBSERVED",
        "expiry_weekday": "NOT_OBSERVED",
    }
    if not isinstance(expiry, str) or not isinstance(reference_date, date):
        return unknown
    try:
        expiry_date = date.fromisoformat(expiry[:10])
    except ValueError:
        return unknown
    if isinstance(reference_date, datetime):
        reference_date = reference_date.date()
    return {
        "dte": (expiry_date - reference_date).days,
        "is_expiry_day": expiry_date == reference_date,
        "expiry_weekday": expiry_date.strftime("%A"),
    }


def select_banknifty_monthly_expiry(
    expiries: object, reference_date: Optional[date] = None
) -> str:
    """Select the next last-Tuesday monthly expiry present in Dhan's expiry list."""
    if not isinstance(expiries, list) or not expiries:
        raise ValueError("Invalid option expiry response")
    today = reference_date or date.today()
    eligible = []
    for expiry in expiries:
        if not isinstance(expiry, str):
            raise ValueError("Invalid option expiry")
        try:
            expiry_date = date.fromisoformat(expiry)
        except ValueError as error:
            raise ValueError("Invalid option expiry") from error
        if expiry_date < today:
            continue
        month_end = (
            date(expiry_date.year + (expiry_date.month == 12),
                 1 if expiry_date.month == 12 else expiry_date.month + 1, 1)
            - timedelta(days=1)
        )
        last_tuesday = month_end - timedelta(days=(month_end.weekday() - 1) % 7)
        if expiry_date == last_tuesday:
            eligible.append((expiry_date, expiry))
    if not eligible:
        raise ValueError("No current BANKNIFTY monthly expiry in Dhan's expiry list")
    return min(eligible)[1]


def get_expiry_string(expiry_date: Optional[datetime] = None) -> str:
    """
    Format the paper-only fallback expiry for a mock option token.

    Live contracts use the expiry list returned by the exchange API.

    Args:
        expiry_date: Optional mock-token expiry datetime

    Returns:
        str: ISO date string for a mock option token
    """
    if expiry_date is None:
        expiry_date = get_next_weekly_expiry()

    return expiry_date.strftime("%Y-%m-%d")


def get_monthly_expiry(reference_date: Optional[datetime] = None) -> datetime:
    """Return a last-Tuesday monthly date for paper-only date calculations."""
    if reference_date is None:
        reference_date = datetime.now()

    # Get last day of current month
    if reference_date.month == 12:
        next_month = reference_date.replace(
            year=reference_date.year + 1, month=1, day=1
        )
    else:
        next_month = reference_date.replace(month=reference_date.month + 1, day=1)

    last_day = next_month - timedelta(days=1)

    days_since_tuesday = (last_day.weekday() - 1) % 7
    last_tuesday = last_day - timedelta(days=days_since_tuesday)

    return last_tuesday.replace(hour=15, minute=30, second=0, microsecond=0)


# =============================================================================
# THROTTLING & RATE LIMITING
# =============================================================================


class Throttle:
    """
    Rate limiter to prevent exceeding API limits.
    Thread-safe implementation using asyncio locks.
    """

    def __init__(self, max_calls: int, period_seconds: float):
        """
        Initialize throttle.

        Args:
            max_calls: Maximum number of calls allowed
            period_seconds: Time period for the limit
        """
        self.max_calls = max_calls
        self.period = period_seconds
        self.calls: list[float] = []
        self._lock = asyncio.Lock()

    async def acquire(self) -> bool:
        """
        Acquire permission to make a call.
        Blocks if rate limit would be exceeded.

        Returns:
            bool: True if call is allowed
        """
        async with self._lock:
            now = time.time()

            # Remove calls outside the window
            self.calls = [t for t in self.calls if now - t < self.period]

            if len(self.calls) >= self.max_calls:
                # Calculate wait time
                oldest_call = min(self.calls)
                wait_time = self.period - (now - oldest_call)
                if wait_time > 0:
                    logger.debug(f"Throttle: waiting {wait_time:.3f}s")
                    await asyncio.sleep(wait_time)

            self.calls.append(time.time())
            return True

    def reset(self):
        """Reset the throttle."""
        self.calls = []


class SLUpdateThrottle:
    """
    Special throttle for Stop Loss updates to prevent excessive modifications.
    Only allows update if price moved enough AND enough time has passed.
    """

    def __init__(self, min_points: float, min_interval: float):
        """
        Args:
            min_points: Minimum price movement required
            min_interval: Minimum seconds between updates
        """
        self.min_points = min_points
        self.min_interval = min_interval
        self.last_update_time: float = 0
        self.last_update_price: float = 0

    def should_update(self, current_price: float, new_sl_price: float) -> bool:
        """
        Check if SL update should be allowed.

        Args:
            current_price: Current market price
            new_sl_price: Proposed new stop loss price

        Returns:
            bool: True if update should proceed
        """
        now = time.time()

        # Check time interval
        if now - self.last_update_time < self.min_interval:
            return False

        # Check price movement
        price_diff = abs(new_sl_price - self.last_update_price)
        if self.last_update_price > 0 and price_diff < self.min_points:
            return False

        return True

    def mark_updated(self, sl_price: float):
        """Mark that an update was made."""
        self.last_update_time = time.time()
        self.last_update_price = sl_price


# =============================================================================
# RETRY DECORATOR
# =============================================================================


def async_retry(max_retries: int = 3, delay: float = 1.0, backoff: float = 2.0):
    """
    Decorator for async functions with exponential backoff retry.

    Args:
        max_retries: Maximum number of retry attempts
        delay: Initial delay between retries in seconds
        backoff: Multiplier for delay after each retry
    """

    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        async def wrapper(*args, **kwargs) -> Any:
            current_delay = delay
            last_exception = None

            for attempt in range(max_retries + 1):
                try:
                    return await func(*args, **kwargs)
                except Exception as e:
                    last_exception = e
                    if attempt < max_retries:
                        logger.warning(
                            f"{func.__name__} attempt {attempt + 1} failed: {e}. "
                            f"Retrying in {current_delay:.1f}s..."
                        )
                        await asyncio.sleep(current_delay)
                        current_delay *= backoff
                    else:
                        logger.error(
                            f"{func.__name__} failed after {max_retries + 1} attempts: {e}"
                        )

            raise last_exception

        return wrapper

    return decorator


# =============================================================================
# MARKET HOURS UTILITIES
# =============================================================================


def trading_deadline(now: datetime, configured_end: str) -> datetime:
    """Honor earlier session ends, with a non-overridable 15:00 IST ceiling."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Trading deadline requires a timezone-aware clock")
    local = now.astimezone(ZoneInfo("Asia/Kolkata"))
    end = min(clock_time.fromisoformat(configured_end), clock_time(15))
    return datetime.combine(local.date(), end, tzinfo=local.tzinfo)


def is_market_hours(check_time: Optional[datetime] = None) -> bool:
    """
    Check if given time is within market hours.

    Args:
        check_time: Time to check (default: now)

    Returns:
        bool: True if within market hours
    """
    if check_time is None:
        check_time = datetime.now()

    # Check if weekday (Monday=0, Friday=4)
    if check_time.weekday() > 4:
        return False

    # Import here to avoid circular import
    from config import (
        MARKET_CLOSE_HOUR,
        MARKET_CLOSE_MINUTE,
        MARKET_OPEN_HOUR,
        MARKET_OPEN_MINUTE,
    )

    market_open = check_time.replace(
        hour=MARKET_OPEN_HOUR, minute=MARKET_OPEN_MINUTE, second=0, microsecond=0
    )
    market_close = check_time.replace(
        hour=MARKET_CLOSE_HOUR, minute=MARKET_CLOSE_MINUTE, second=0, microsecond=0
    )

    return market_open <= check_time <= market_close


def time_to_market_open() -> Optional[timedelta]:
    """
    Calculate time remaining until market opens.

    Returns:
        timedelta or None if market is open
    """
    now = datetime.now()

    if is_market_hours(now):
        return None

    from config import MARKET_OPEN_HOUR, MARKET_OPEN_MINUTE

    # Calculate next market open
    next_open = now.replace(
        hour=MARKET_OPEN_HOUR, minute=MARKET_OPEN_MINUTE, second=0, microsecond=0
    )

    # If past today's open, move to next trading day
    if now >= next_open:
        next_open += timedelta(days=1)

    # Skip weekends
    while next_open.weekday() > 4:
        next_open += timedelta(days=1)

    return next_open - now


# =============================================================================
# ATM STRIKE CALCULATION
# =============================================================================


def calculate_atm_strike(
    spot_price: float, strike_interval: int = STRIKE_INTERVAL
) -> int:
    """
    Calculate At-The-Money strike price.

    Args:
        spot_price: Current spot price of the index
        strike_interval: Strike price interval from instrument configuration

    Returns:
        int: ATM strike price
    """
    return round(spot_price / strike_interval) * strike_interval


def get_strike_range(
    atm_strike: int, num_strikes: int = 5, interval: int = STRIKE_INTERVAL
) -> list[int]:
    """
    Get a range of strikes around ATM.

    Args:
        atm_strike: ATM strike price
        num_strikes: Number of strikes on each side
        interval: Strike interval

    Returns:
        list: List of strike prices
    """
    strikes = []
    for i in range(-num_strikes, num_strikes + 1):
        strikes.append(atm_strike + (i * interval))
    return strikes
