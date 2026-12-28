"""Configuration for the isolated NSE cash-equity runner."""

import math
import os
from dataclasses import dataclass
from datetime import time
from pathlib import Path

from equity_pcr import PcrConfig

PROJECT_ROOT = Path(__file__).resolve().parent
SYMBOLS = ("BHARTIARTL", "RELIANCE")
SECURITY_SEGMENT = "NSE_EQ"


def _positive_float(name: str, default: str) -> float:
    value = float(os.getenv(name, default))
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a positive finite number")
    return value


def _nonnegative_int(name: str, default: str) -> int:
    raw = os.getenv(name, default)
    value = int(raw)
    if value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def _optional_positive_float(name: str) -> float | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    value = float(raw)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be empty or a positive finite number")
    return value


def _clock_time(name: str, default: str) -> time:
    raw = os.getenv(name, default).strip()
    try:
        parsed = time.fromisoformat(raw)
    except ValueError as error:
        raise ValueError(f"{name} must be a valid HH:MM time") from error
    if parsed.second or parsed.microsecond or parsed.tzinfo is not None:
        raise ValueError(f"{name} must be a local HH:MM time")
    return parsed


@dataclass(frozen=True)
class EquityConfig:
    """Validated settings; INR limits are deliberately absent unless configured."""

    mode: str = os.getenv("EQUITY_TRADING_MODE", "PAPER").strip().upper()
    feed_mode: str = os.getenv("EQUITY_FEED_MODE", "LIVE").strip().upper()
    timeframe_seconds: int = _nonnegative_int("EQUITY_CANDLE_SECONDS", "60")
    # 0 means no fixed share cap; sizing then comes from risk and margin.
    max_paper_shares: int = _nonnegative_int("EQUITY_PAPER_MAX_SHARES", "0")
    risk_per_trade_inr: float = _positive_float("EQUITY_RISK_PER_TRADE_INR", "500")
    paper_capital: float = _positive_float("EQUITY_PAPER_CAPITAL", "200000")
    mis_leverage: float = _positive_float("EQUITY_MIS_LEVERAGE", "5")
    mis_leverage_by_symbol: dict[str, float] | None = None
    max_capital_pct: float = _positive_float("EQUITY_MAX_CAPITAL_PCT", "0.80")
    min_qty: int = _nonnegative_int("EQUITY_MIN_QTY", "1")
    max_charge_to_target_ratio: float = _positive_float(
        "EQUITY_MAX_CHARGE_TO_TARGET_RATIO", "0.20"
    )
    pcr: PcrConfig = PcrConfig(
        enabled=os.getenv("EQUITY_PCR_ENABLED", "true").strip().lower()
        in {"1", "true", "yes", "on"},
        max_chain_age_seconds=_positive_float("EQUITY_PCR_MAX_AGE_SECONDS", "900"),
        min_total_oi=_nonnegative_int("EQUITY_PCR_MIN_TOTAL_OI", "50000"),
    )
    rsi_entry_threshold: float = _positive_float(
        "EQUITY_RSI_ENTRY_THRESHOLD", "60"
    )
    stop_loss_pct: float = _positive_float("EQUITY_STOP_LOSS_PCT", "0.005")
    target_multiple: float = _positive_float("EQUITY_TARGET_MULTIPLE", "2")
    trailing_enabled: bool = os.getenv(
        "EQUITY_TRAILING_ENABLED", "false"
    ).strip().lower() in {"1", "true", "yes", "on"}
    trailing_pct: float = _positive_float("EQUITY_TRAILING_PCT", "0.005")
    reentry_cooldown_seconds: int = _nonnegative_int(
        "EQUITY_REENTRY_COOLDOWN_SECONDS", "60"
    )
    max_tick_age_seconds: float = _positive_float("EQUITY_MAX_TICK_AGE_SECONDS", "3")
    future_tick_tolerance_seconds: float = _positive_float(
        "EQUITY_FUTURE_TOLERANCE_SECONDS", "0.999"
    )
    tick_queue_size: int = _nonnegative_int("EQUITY_TICK_QUEUE_SIZE", "256")
    # Quiet periods up to this many candles are filled with flat candles.
    max_candle_fill_periods: int = _nonnegative_int("EQUITY_MAX_CANDLE_FILL", "5")
    market_open: time = _clock_time("EQUITY_MARKET_OPEN", "09:15")
    entry_cutoff: time = _clock_time("EQUITY_ENTRY_CUTOFF", "15:00")
    square_off: time = _clock_time("EQUITY_SQUARE_OFF", "15:20")
    capital_limits: dict[str, float | None] | None = None
    risk_limits: dict[str, float | None] | None = None
    state_directory: Path = PROJECT_ROOT / "artifacts" / "equities"

    def __post_init__(self) -> None:
        if self.mode not in {"PAPER", "LIVE"}:
            raise ValueError("EQUITY_TRADING_MODE must be PAPER or LIVE")
        if self.feed_mode not in {"LIVE", "MOCK"}:
            raise ValueError("EQUITY_FEED_MODE must be LIVE or MOCK")
        if self.timeframe_seconds < 1:
            raise ValueError("EQUITY_CANDLE_SECONDS must be at least one")
        if not 0 < self.max_capital_pct <= 1:
            raise ValueError("EQUITY_MAX_CAPITAL_PCT must be in (0, 1]")
        if self.min_qty < 1:
            raise ValueError("EQUITY_MIN_QTY must be at least one")
        if self.rsi_entry_threshold > 100:
            raise ValueError("EQUITY_RSI_ENTRY_THRESHOLD must not exceed 100")
        if self.stop_loss_pct >= 1 or self.trailing_pct >= 1:
            raise ValueError("Equity stop and trailing percentages must be below 1")
        if self.max_tick_age_seconds > 30 or self.future_tick_tolerance_seconds > 2:
            raise ValueError("Tick freshness limits exceed the supported bounds")
        if self.tick_queue_size < 1:
            raise ValueError("EQUITY_TICK_QUEUE_SIZE must be at least one")
        if not self.market_open < self.entry_cutoff <= self.square_off:
            raise ValueError("Equity entry cutoff must follow open and not follow square-off")

    @classmethod
    def from_env(cls) -> "EquityConfig":
        capital_limits = {}
        risk_limits = {}
        for symbol in SYMBOLS:
            capital_limits[symbol] = _optional_positive_float(
                f"EQUITY_MAX_NOTIONAL_{symbol}"
            )
            risk_limits[symbol] = _optional_positive_float(
                f"EQUITY_MAX_RISK_{symbol}"
            )
        leverage = {}
        for symbol in SYMBOLS:
            value = _optional_positive_float(f"EQUITY_MIS_LEVERAGE_{symbol}")
            if value is not None:
                leverage[symbol] = value
        return cls(
            capital_limits=capital_limits,
            risk_limits=risk_limits,
            mis_leverage_by_symbol=leverage,
        )

    def leverage_for(self, symbol: str) -> float:
        return (self.mis_leverage_by_symbol or {}).get(symbol, self.mis_leverage)

    def validate_live(self) -> None:
        if self.mode != "LIVE":
            return
        if self.feed_mode != "LIVE":
            raise RuntimeError("LIVE equity execution requires EQUITY_FEED_MODE=LIVE")
        for symbol in SYMBOLS:
            if not self.capital_limits or not self.capital_limits.get(symbol):
                raise RuntimeError(
                    f"LIVE entries require EQUITY_MAX_NOTIONAL_{symbol}"
                )
            if not self.risk_limits or not self.risk_limits.get(symbol):
                raise RuntimeError(f"LIVE entries require EQUITY_MAX_RISK_{symbol}")

    def quantity_for(self, symbol: str, price: float) -> int:
        """Size whole shares by notional and stop risk; paper is share-capped."""
        if symbol not in SYMBOLS or not math.isfinite(price) or price <= 0:
            raise ValueError("Cannot size an invalid cash-equity order")
        limits = self.capital_limits or {}
        risks = self.risk_limits or {}
        capital = limits.get(symbol)
        risk = risks.get(symbol)
        quantity_limits = []
        if self.mode == "PAPER" and self.max_paper_shares > 0:
            quantity_limits.append(self.max_paper_shares)
        if capital is not None:
            quantity_limits.append(math.floor(capital / price))
        if risk is not None:
            quantity_limits.append(
                math.floor(risk / (price * self.stop_loss_pct))
            )
        return max(0, min(quantity_limits)) if quantity_limits else 0


DEFAULT_CONFIG = EquityConfig.from_env()
