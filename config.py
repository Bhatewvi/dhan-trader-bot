"""
Configuration module for BANKNIFTY options trading.
Store sensitive credentials and strategy parameters here.
"""

import os
import math
import re
import warnings
from dataclasses import dataclass
from datetime import time
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None


PROJECT_ROOT = Path(__file__).resolve().parent
ENV_FILE = PROJECT_ROOT / ".env"
if load_dotenv is not None:
    load_dotenv(dotenv_path=ENV_FILE, override=False)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default

# typing imports removed - not needed

# =============================================================================
# API CREDENTIALS
# =============================================================================
# Try OAuth credentials first, then fall back to environment variables
# Run 'python auth.py' for easy browser-based authentication


def _get_credentials() -> tuple[str, str]:
    """Get client_id and access_token from OAuth or environment."""
    try:
        from auth import get_access_token, get_client_id

        return get_client_id(), get_access_token()
    except (ImportError, ValueError):
        # Fall back to environment variables
        return (
            os.getenv("DHAN_CLIENT_ID", "YOUR_CLIENT_ID"),
            os.getenv("DHAN_ACCESS_TOKEN", "YOUR_ACCESS_TOKEN"),
        )


CLIENT_ID, ACCESS_TOKEN = _get_credentials()


def get_dhan_context():
    """
    Get DhanContext for API initialization (v2.2.0 pattern).

    Usage:
        from config import get_dhan_context
        from dhanhq import dhanhq, MarketFeed, OrderUpdate

        context = get_dhan_context()
        dhan = dhanhq(context)
        feed = MarketFeed(context, instruments)
        updates = OrderUpdate(context)

    Returns:
        DhanContext object for use with dhanhq APIs
    """
    try:
        from auth import get_dhan_context as auth_get_context

        return auth_get_context()
    except ImportError:
        from dhan_rate_limiter import create_dhan_context

        return create_dhan_context(CLIENT_ID, ACCESS_TOKEN)

# =============================================================================
# TRADING MODE
# =============================================================================
TRADING_MODE = (
    os.getenv("TRADING_MODE")
    or os.getenv("EXECUTION_MODE")
    or ("PAPER_END" if _env_bool("PAPER_END_MODE", False) else "PAPER")
).strip().upper()
if TRADING_MODE not in {"PAPER", "PAPER_END", "LIVE"}:
    raise ValueError(
        f"TRADING_MODE must be PAPER, PAPER_END, or LIVE; received {TRADING_MODE!r}"
    )

LIVE_TRADING_MODE = _env_bool("LIVE_TRADING_MODE", False)
ALLOW_LIVE_ORDERS = _env_bool("ALLOW_LIVE_ORDERS", False)
LIVE_FEED_VALIDATED = _env_bool("LIVE_FEED_VALIDATED", False)
LIVE_ORDER_GUARD_VALIDATED = _env_bool("LIVE_ORDER_GUARD_VALIDATED", False)
PAPER_TRADING = TRADING_MODE != "LIVE"


def resolve_trading_mode(cli_override: str | None = None) -> str:
    """Resolve mode without allowing a CLI override to bypass live safety gates."""
    mode = (cli_override or TRADING_MODE).strip().upper()
    if mode not in {"PAPER", "PAPER_END", "LIVE"}:
        raise ValueError("Mode must be PAPER, PAPER_END, or LIVE")
    return mode


def validate_live_mode(mode: str = TRADING_MODE) -> None:
    """Fail closed before a LIVE bot or order manager can be constructed."""
    if mode != "LIVE":
        return
    missing = []
    if not LIVE_TRADING_MODE:
        missing.append("LIVE_TRADING_MODE=true")
    if not ALLOW_LIVE_ORDERS:
        missing.append("ALLOW_LIVE_ORDERS=true")
    if not LIVE_FEED_VALIDATED:
        missing.append("LIVE_FEED_VALIDATED=true")
    if not LIVE_ORDER_GUARD_VALIDATED:
        missing.append("LIVE_ORDER_GUARD_VALIDATED=true")
    if FEED_MODE.strip().upper() != "LIVE":
        missing.append("FEED_MODE=LIVE")
    if WS_SUBSCRIPTION_MODE.strip().upper() not in {"LIVE", "FULL"}:
        missing.append("WS_SUBSCRIPTION_MODE=LIVE")

    client_id = CLIENT_ID.strip()
    access_token = ACCESS_TOKEN.strip()
    if (
        not client_id
        or client_id == "YOUR_CLIENT_ID"
        or not access_token
        or access_token == "YOUR_ACCESS_TOKEN"
    ):
        missing.append("valid DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN")

    if missing:
        raise RuntimeError(
            "LIVE mode blocked by fail-closed guards. Missing: "
            + ", ".join(missing)
        )


def preflight_live_auth() -> None:
    """Run network auth lifecycle preflight only for an already guarded LIVE mode."""
    validate_live_mode("LIVE")
    from auth import AuthError, ensure_access_token

    try:
        ensure_access_token(allow_fresh_totp=False)
    except AuthError as error:
        raise RuntimeError("LIVE auth preflight failed; live mode remains disabled") from error

# =============================================================================
# INDEX CONFIGURATION
# =============================================================================
_index_symbol = os.getenv("INDEX_SYMBOL", "BANKNIFTY").strip().upper()
_index_symbol_key = re.sub(r"[^A-Z0-9]", "", _index_symbol)
INDEX_SYMBOL = (
    "BANKNIFTY"
    if _index_symbol_key in {"BANKNIFTY", "NIFTYBANK"}
    else _index_symbol
)
INDEX_SECURITY_ID = os.getenv("INDEX_SECURITY_ID", "").strip()
INDEX_EXCHANGE_SEGMENT = os.getenv("INDEX_EXCHANGE_SEGMENT", "IDX_I")
FEED_MODE = os.getenv("FEED_MODE", "PAPER").strip().upper()
WS_SUBSCRIPTION_MODE = os.getenv("WS_SUBSCRIPTION_MODE", "FULL").strip().upper()
DHAN_TOKEN_REFRESH_LEAD_SECONDS = _env_int(
    "DHAN_TOKEN_REFRESH_LEAD_SECONDS", 1800
)
DHAN_TOKEN_REFRESH_MAX_ATTEMPTS = _env_int(
    "DHAN_TOKEN_REFRESH_MAX_ATTEMPTS", 4
)
DHAN_PERSIST_TOKEN_TO_ENV = _env_bool("DHAN_PERSIST_TOKEN_TO_ENV", False)

# =============================================================================
# POSITION SIZING
# =============================================================================
LOT_SIZE = _env_int("LOT_SIZE", 30)
TICK_SIZE = _env_float("TICK_SIZE", 0.05)
STRIKE_INTERVAL = _env_int("STRIKE_INTERVAL", 100)
NUM_LOTS = _env_int("NUM_LOTS", 2)  # Number of lots to trade
QUANTITY = LOT_SIZE * NUM_LOTS  # Total quantity per trade

# =============================================================================
# TIMEFRAME SETTINGS
# =============================================================================
CANDLE_TIMEFRAME_SECONDS = _env_int("CANDLE_TIMEFRAME_SECONDS", 60)
MIN_CANDLES_FOR_INDICATORS = _env_int("MIN_CANDLES_FOR_INDICATORS", 15)

# =============================================================================
# INDICATOR PARAMETERS
# =============================================================================
EMA_PERIOD = _env_int("EMA_PERIOD", 9)
RSI_PERIOD = _env_int("RSI_PERIOD", 14)
RSI_OVERBOUGHT = _env_float("RSI_OVERBOUGHT", 60)  # Long signal threshold
RSI_OVERSOLD = _env_float("RSI_OVERSOLD", 40)  # Short signal threshold

# =============================================================================
# RISK MANAGEMENT
# =============================================================================
STOP_LOSS_POINTS = _env_float("STOP_LOSS_POINTS", 20.0)
TARGET_POINTS = _env_float("TARGET_POINTS", 40.0)
TRAILING_ACTIVATION_POINTS = _env_float("TRAILING_ACTIVATION_POINTS", 25.0)
TRAILING_STEP_POINTS = _env_float("TRAILING_STEP_POINTS", 5.0)
if (
    not math.isfinite(TRAILING_ACTIVATION_POINTS)
    or not math.isfinite(TRAILING_STEP_POINTS)
    or TRAILING_ACTIVATION_POINTS <= 0
    or TRAILING_STEP_POINTS <= 0
    or TRAILING_ACTIVATION_POINTS < TRAILING_STEP_POINTS
):
    raise ValueError(
        "Trailing activation and distance must be positive, and activation "
        "must be at least one trail distance"
    )
SLIPPAGE_BUFFER = _env_float("SLIPPAGE_BUFFER", 5.0)
MAX_DAILY_LOSS = _env_float("MAX_DAILY_LOSS", 5000.0)
MAX_POSITIONS = _env_int("MAX_POSITIONS", 1)

# Optional paper-live entry controls. Zero or an empty time disables each filter.
def _paper_nonnegative(name: str, integer: bool = False, default=0):
    raw = os.getenv(name, str(default)).strip()
    try:
        value = int(raw) if integer else float(raw)
    except ValueError as error:
        raise ValueError(f"{name} must be a non-negative number") from error
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be a non-negative finite number")
    return value


def _regime_positive(name: str, default):
    value = _paper_nonnegative(name, default=default)
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


VIX_OBSERVER_ENABLED = _env_bool("VIX_OBSERVER_ENABLED", True)
VIX_FILTER_ENABLED = _env_bool("VIX_FILTER_ENABLED", False)
REGIME_FILTER_ENABLED = _env_bool("REGIME_FILTER_ENABLED", False)
PCR_OBSERVER_ENABLED = _env_bool("PCR_OBSERVER_ENABLED", True)
PCR_FILTER_ENABLED = _env_bool("PCR_FILTER_ENABLED", False)
PCR_FAIL_CLOSED_ON_UNAVAILABLE = _env_bool(
    "PCR_FAIL_CLOSED_ON_UNAVAILABLE", True
)
VIX_POLL_INTERVAL_SECONDS = _regime_positive("VIX_POLL_INTERVAL_SECONDS", 60.0)
VIX_STALE_AFTER_SECONDS = _regime_positive("VIX_STALE_AFTER_SECONDS", 180.0)
if VIX_POLL_INTERVAL_SECONDS < 1.15:
    raise ValueError("VIX_POLL_INTERVAL_SECONDS must be at least 1.15 seconds")
PCR_POLL_INTERVAL_SECONDS = _regime_positive("PCR_POLL_INTERVAL_SECONDS", 60.0)
PCR_STALE_AFTER_SECONDS = _regime_positive("PCR_STALE_AFTER_SECONDS", 180.0)
if PCR_POLL_INTERVAL_SECONDS < 3.15:
    raise ValueError("PCR_POLL_INTERVAL_SECONDS must be at least 3.15 seconds")
if PCR_POLL_INTERVAL_SECONDS >= PCR_STALE_AFTER_SECONDS:
    raise ValueError("PCR_POLL_INTERVAL_SECONDS must be below PCR_STALE_AFTER_SECONDS")
if PCR_FILTER_ENABLED and not PCR_OBSERVER_ENABLED:
    raise ValueError("PCR_FILTER_ENABLED requires PCR_OBSERVER_ENABLED")
VIX_MIN_THRESHOLD = _regime_positive("VIX_MIN_THRESHOLD", 11.5)
VIX_NORMAL_MAX = _regime_positive("VIX_NORMAL_MAX", 18.0)
VIX_ELEVATED_MAX = _regime_positive("VIX_ELEVATED_MAX", 22.0)
VIX_MAX_THRESHOLD = _regime_positive("VIX_MAX_THRESHOLD", 22.0)
VIX_MAX_INTRADAY_SPIKE_PCT = _regime_positive(
    "VIX_MAX_INTRADAY_SPIKE_PCT", 15.0
)
REGIME_LOOKBACK_BARS = _paper_nonnegative(
    "REGIME_LOOKBACK_BARS", integer=True, default=20
)
if REGIME_LOOKBACK_BARS < 2:
    raise ValueError("REGIME_LOOKBACK_BARS must be at least 2")
REGIME_LOW_VOL_PERCENTILE = _regime_positive(
    "REGIME_LOW_VOL_PERCENTILE", 0.20
)
if REGIME_LOW_VOL_PERCENTILE >= 1:
    raise ValueError("REGIME_LOW_VOL_PERCENTILE must be below 1")
REGIME_EXTENSION_ATR_MULTIPLIER = _regime_positive(
    "REGIME_EXTENSION_ATR_MULTIPLIER", 0.5
)


def _paper_entry_time(name: str):
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    if not re.fullmatch(r"\d{2}:\d{2}", raw):
        raise ValueError(f"{name} must be empty or HH:MM")
    try:
        return time.fromisoformat(raw)
    except ValueError as error:
        raise ValueError(f"{name} must be empty or a valid HH:MM") from error


def _paper_atr_multipliers():
    stop = _paper_nonnegative("PAPER_LIVE_ATR_STOP_MULTIPLIER")
    target = _paper_nonnegative("PAPER_LIVE_ATR_TARGET_MULTIPLIER")
    if (stop > 0) != (target > 0):
        raise ValueError(
            "PAPER_LIVE_ATR_STOP_MULTIPLIER and PAPER_LIVE_ATR_TARGET_MULTIPLIER "
            "must be enabled together or both left at 0"
        )
    return stop, target


PAPER_LIVE_STOP_COOLDOWN_SECONDS = _paper_nonnegative(
    "PAPER_LIVE_STOP_COOLDOWN_SECONDS", integer=True
)
PAPER_LIVE_MAX_CONSECUTIVE_LOSSES = _paper_nonnegative(
    "PAPER_LIVE_MAX_CONSECUTIVE_LOSSES", integer=True
)
PAPER_LIVE_MAX_SPREAD_BPS = _paper_nonnegative("PAPER_LIVE_MAX_SPREAD_BPS")
PAPER_LIVE_MAX_SPREAD_POINTS = _paper_nonnegative("PAPER_LIVE_MAX_SPREAD_POINTS")
PAPER_LIVE_LOSS_COOLDOWN_SECONDS = _paper_nonnegative("PAPER_LIVE_LOSS_COOLDOWN_SECONDS", integer=True)
PAPER_LIVE_EXIT_PRIORITY = _env_bool("PAPER_LIVE_EXIT_PRIORITY", True)
PAPER_LIVE_WEEKLY_ENTRY_CUTOFF_IST = (
    _paper_entry_time("PAPER_LIVE_WEEKLY_ENTRY_CUTOFF_IST") or time(hour=11)
)
if not (
    time(hour=9, minute=25)
    <= PAPER_LIVE_WEEKLY_ENTRY_CUTOFF_IST
    < time(hour=11, minute=30)
):
    raise ValueError("PAPER_LIVE_WEEKLY_ENTRY_CUTOFF_IST must be between 09:25 and 11:29 IST")
PAPER_LIVE_ITM_STEPS = _paper_nonnegative("PAPER_LIVE_ITM_STEPS", integer=True)
PAPER_LIVE_EXPIRY_ITM_STEPS = _paper_nonnegative(
    "PAPER_LIVE_EXPIRY_ITM_STEPS", integer=True
)
PAPER_LIVE_SKIP_EXPIRY_DAY = _env_bool("PAPER_LIVE_SKIP_EXPIRY_DAY", False)
PAPER_LIVE_MIN_BALANCE_ALL_INDEXES = _paper_nonnegative(
    "PAPER_LIVE_MIN_BALANCE_ALL_INDEXES", default=200000
)
PAPER_LIVE_MIN_TREND_SEPARATION_BPS = _paper_nonnegative(
    "PAPER_LIVE_MIN_TREND_SEPARATION_BPS"
)
PAPER_LIVE_TP1_ENABLED = _env_bool("PAPER_LIVE_TP1_ENABLED", False)
PAPER_LIVE_TP1_POINTS = _paper_nonnegative("PAPER_LIVE_TP1_POINTS", default=20)
PAPER_LIVE_TP1_BOOK_PERCENT = _paper_nonnegative("PAPER_LIVE_TP1_BOOK_PERCENT", default=50)
PAPER_LIVE_BREAKEVEN_BUFFER_POINTS = _paper_nonnegative(
    "PAPER_LIVE_BREAKEVEN_BUFFER_POINTS", default=2
)
PAPER_LIVE_RUNNER_TRAIL_POINTS = _paper_nonnegative(
    "PAPER_LIVE_RUNNER_TRAIL_POINTS", default=10
)
PAPER_LIVE_TP1_RUNNER_IGNORES_TARGET = _env_bool(
    "PAPER_LIVE_TP1_RUNNER_IGNORES_TARGET", True
)
if PAPER_LIVE_TP1_ENABLED and not (
    PAPER_LIVE_TP1_POINTS > 0
    and 0 < PAPER_LIVE_TP1_BOOK_PERCENT < 100
    and PAPER_LIVE_BREAKEVEN_BUFFER_POINTS < PAPER_LIVE_TP1_POINTS
    and PAPER_LIVE_RUNNER_TRAIL_POINTS > 0
):
    raise ValueError(
        "PAPER_LIVE_TP1_* requires TP1_POINTS > 0, 0 < BOOK_PERCENT < 100, "
        "BREAKEVEN_BUFFER_POINTS < TP1_POINTS and RUNNER_TRAIL_POINTS > 0"
    )
PAPER_LIVE_EXIT_FUTURE_TOLERANCE_SECONDS = _paper_nonnegative(
    "PAPER_LIVE_EXIT_FUTURE_TOLERANCE_SECONDS"
)
if PAPER_LIVE_EXIT_FUTURE_TOLERANCE_SECONDS > 2.0:
    raise ValueError("PAPER_LIVE_EXIT_FUTURE_TOLERANCE_SECONDS must be <= 2")
PAPER_LIVE_REQUIRE_SIGNAL_TRANSITION = _env_bool(
    "PAPER_LIVE_REQUIRE_SIGNAL_TRANSITION", False
)
PAPER_LIVE_REQUIRE_TREND_ALIGNMENT = _env_bool(
    "PAPER_LIVE_REQUIRE_TREND_ALIGNMENT", True
)
PAPER_LIVE_PREVIOUS_BAR_BREAKOUT = _env_bool(
    "PAPER_LIVE_PREVIOUS_BAR_BREAKOUT", False
)
PAPER_LIVE_STEP_TRAIL_ENABLED = _env_bool(
    "PAPER_LIVE_STEP_TRAIL_ENABLED",
    _env_bool("PAPER_LIVE_TRAILING_STOP_ENABLED", True),
)
PAPER_LIVE_PYRAMID_ENABLED = _env_bool("PAPER_LIVE_PYRAMID_ENABLED", False)
PAPER_LIVE_PYRAMID_MAX_LEGS = _paper_nonnegative(
    "PAPER_LIVE_PYRAMID_MAX_LEGS", integer=True, default=2
)
if PAPER_LIVE_PYRAMID_MAX_LEGS and PAPER_LIVE_PYRAMID_MAX_LEGS < 2:
    raise ValueError("PAPER_LIVE_PYRAMID_MAX_LEGS must be 0 or at least 2")
PAPER_LIVE_PYRAMID_MIN_PROFIT_POINTS = _paper_nonnegative(
    "PAPER_LIVE_PYRAMID_MIN_PROFIT_POINTS"
)
PAPER_LIVE_PYRAMID_STEP_QTY = _paper_nonnegative(
    "PAPER_LIVE_PYRAMID_STEP_QTY", integer=True
)
PAPER_LIVE_PYRAMID_MOVE_SL_TO_BREAKEVEN = _env_bool(
    "PAPER_LIVE_PYRAMID_MOVE_SL_TO_BREAKEVEN", True
)
PAPER_LIVE_PYRAMID_TRAIL_IN_PROFIT = _env_bool(
    "PAPER_LIVE_PYRAMID_TRAIL_IN_PROFIT", True
)
PAPER_LIVE_PYRAMID_CUTOFF_TIME_IST = _paper_entry_time(
    "PAPER_LIVE_PYRAMID_CUTOFF_TIME_IST"
) or time(hour=14, minute=0)
if not time(hour=9, minute=25) <= PAPER_LIVE_PYRAMID_CUTOFF_TIME_IST <= time(hour=14, minute=20):
    raise ValueError("PAPER_LIVE_PYRAMID_CUTOFF_TIME_IST must be between 09:25 and 14:20 IST")
PAPER_LIVE_ATR_STOP_MULTIPLIER, PAPER_LIVE_ATR_TARGET_MULTIPLIER = _paper_atr_multipliers()


def _paper_live_trailing_settings():
    activation = _paper_nonnegative(
        "PAPER_LIVE_TRAILING_ACTIVATION_POINTS",
        default=TRAILING_ACTIVATION_POINTS,
    )
    step = _paper_nonnegative(
        "PAPER_LIVE_TRAILING_STEP_POINTS", default=TRAILING_STEP_POINTS
    )
    if activation <= 0 or step <= 0 or activation < step:
        raise ValueError(
            "PAPER LIVE trailing activation and step must be positive, "
            "and activation must be at least one step"
        )
    return activation, step


(
    PAPER_LIVE_TRAILING_ACTIVATION_POINTS,
    PAPER_LIVE_TRAILING_STEP_POINTS,
) = _paper_live_trailing_settings()
PAPER_LIVE_ENTRY_START_TIME = _paper_entry_time("PAPER_LIVE_ENTRY_START_TIME")
PAPER_LIVE_ENTRY_END_TIME = _paper_entry_time("PAPER_LIVE_ENTRY_END_TIME")
if (
    PAPER_LIVE_ENTRY_START_TIME is not None
    and PAPER_LIVE_ENTRY_END_TIME is not None
    and PAPER_LIVE_ENTRY_START_TIME >= PAPER_LIVE_ENTRY_END_TIME
):
    raise ValueError("PAPER_LIVE_ENTRY_START_TIME must precede PAPER_LIVE_ENTRY_END_TIME")

DEFAULT_PAPER_LIVE_TRADING_WINDOWS = "09:25-11:30,13:30-14:20"


def parse_trading_windows(raw: str, name: str = "PAPER_LIVE_TRADING_WINDOWS"):
    """Parse comma-separated IST ``HH:MM-HH:MM`` entry windows, each half-open [start, end).

    Windows must be non-empty, valid 24-hour times, start < end, ascending and
    non-overlapping. Any malformed value raises so entries fail closed.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{name} must list at least one HH:MM-HH:MM window")
    windows = []
    for part in raw.split(","):
        match = re.fullmatch(r"\s*(\d{2}:\d{2})-(\d{2}:\d{2})\s*", part)
        if not match:
            raise ValueError(f"{name} entry {part.strip()!r} must be HH:MM-HH:MM")
        try:
            start, end = (time.fromisoformat(value) for value in match.groups())
        except ValueError as error:
            raise ValueError(f"{name} entry {part.strip()!r} has an invalid time") from error
        if start >= end:
            raise ValueError(f"{name} entry {part.strip()!r} must start before it ends")
        if windows and start < windows[-1][1]:
            raise ValueError(f"{name} windows must be ascending and non-overlapping")
        windows.append((start, end))
    return tuple(windows)


def limit_paper_entry_windows(windows):
    allowed = parse_trading_windows(DEFAULT_PAPER_LIVE_TRADING_WINDOWS)
    return tuple(
        (max(start, limit_start), min(end, limit_end))
        for start, end in windows
        for limit_start, limit_end in allowed
        if max(start, limit_start) < min(end, limit_end)
    )


# Configured windows may narrow, but cannot widen, the fixed PAPER entry limits.
_configured_paper_windows = parse_trading_windows(
    os.getenv("PAPER_LIVE_TRADING_WINDOWS", DEFAULT_PAPER_LIVE_TRADING_WINDOWS)
)
PAPER_LIVE_TRADING_WINDOWS = limit_paper_entry_windows(_configured_paper_windows)
if PAPER_LIVE_TRADING_WINDOWS != _configured_paper_windows:
    warnings.warn("PAPER_LIVE_TRADING_WINDOWS was restricted to the fixed PAPER entry limits",
                  RuntimeWarning, stacklevel=1)

# =============================================================================
# RATE LIMITING
# =============================================================================
MAX_ORDERS_PER_SECOND = 10  # DhanHQ v2 Order API limit
ORDER_THROTTLE_SECONDS = 0.1
SL_UPDATE_MIN_POINTS = 5.0  # Minimum price move before updating SL
SL_UPDATE_MIN_INTERVAL = 2.0  # Minimum seconds between SL updates

# =============================================================================
# TRADING HOURS
# =============================================================================
MARKET_OPEN_HOUR = 9
MARKET_OPEN_MINUTE = 15
MARKET_CLOSE_HOUR = 15
MARKET_CLOSE_MINUTE = 30

TRADING_START_TIME = os.getenv("TRADING_START_TIME", "09:15")
TRADING_END_TIME = os.getenv("TRADING_END_TIME", "15:00")
PAPER_END_FLATTEN_POSITIONS = _env_bool("PAPER_END_FLATTEN_POSITIONS", True)
PAPER_END_FINALIZE_METRICS = _env_bool("PAPER_END_FINALIZE_METRICS", True)
PAPER_END_SAVE_SUMMARY = _env_bool("PAPER_END_SAVE_SUMMARY", True)
PAPER_END_SUMMARY_PATH = os.getenv(
    "PAPER_END_SUMMARY_PATH", "artifacts/paper_end_summary.json"
)

NO_TRADE_MIDDAY_START = os.getenv("NO_TRADE_MIDDAY_START", "")
NO_TRADE_MIDDAY_END = os.getenv("NO_TRADE_MIDDAY_END", "")
TRAILING_STOP_ENABLED = _env_bool("TRAILING_STOP_ENABLED", True)
MAX_POSITION_HOLD_MINUTES = _env_int("MAX_POSITION_HOLD_MINUTES", 20)

def _paper_promising_hold_seconds(base_minutes):
    name = "PAPER_LIVE_PROMISING_HOLD_MAX_SECONDS"
    seconds = _paper_nonnegative(name, integer=True, default=2400)
    if seconds > 2400 or (seconds and seconds < base_minutes * 60):
        raise ValueError(f"{name} must be 0 or between the base hold and 2400 seconds")
    return seconds


PAPER_LIVE_PROMISING_HOLD_MAX_SECONDS = _paper_promising_hold_seconds(
    MAX_POSITION_HOLD_MINUTES
)

# Skip first N minutes after market open (high volatility)
SKIP_MINUTES_AFTER_OPEN = 5

# =============================================================================
# LOGGING
# =============================================================================
LOG_LEVEL = "INFO"
LOG_FILE = os.getenv("LOG_FILE", "logs/trading.log")

# =============================================================================
# EXCHANGE SEGMENTS (for reference)
# =============================================================================
EXCHANGE_NSE = "NSE"
EXCHANGE_NSE_FNO = "NSE_FNO"
EXCHANGE_IDX = "IDX_I"


@dataclass
class TradingConfig:
    """Encapsulated trading configuration."""

    client_id: str = CLIENT_ID
    access_token: str = ACCESS_TOKEN
    paper_trading: bool = PAPER_TRADING
    index_symbol: str = INDEX_SYMBOL
    index_security_id: str = INDEX_SECURITY_ID
    quantity: int = QUANTITY
    stop_loss_points: float = STOP_LOSS_POINTS
    target_points: float = TARGET_POINTS
    slippage_buffer: float = SLIPPAGE_BUFFER
    trading_mode: str = TRADING_MODE
    live_trading_mode: bool = LIVE_TRADING_MODE
    allow_live_orders: bool = ALLOW_LIVE_ORDERS

    def validate(self) -> bool:
        """Validate configuration before trading."""
        validate_live_mode(self.trading_mode)
        return True


# Global config instance
config = TradingConfig()
