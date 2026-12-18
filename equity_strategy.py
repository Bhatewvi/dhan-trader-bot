"""Long-only signal rules for NSE cash equities."""

from dataclasses import dataclass
from datetime import datetime
from typing import Optional

import pandas as pd

from indicators import calculate_all_indicators


@dataclass(frozen=True)
class EquitySignal:
    symbol: str
    price: float
    timestamp: datetime
    rsi: float
    ema: float
    vwap: Optional[float]


class EquityStrategy:
    """Reuses EMA/RSI/VWAP indicators without option-side or strike logic."""

    def __init__(self, rsi_entry_threshold: float = 60.0):
        if not 0 < rsi_entry_threshold <= 100:
            raise ValueError("RSI entry threshold must be between 0 and 100")
        self.rsi_entry_threshold = rsi_entry_threshold

    def evaluate(
        self, symbol: str, candles: pd.DataFrame
    ) -> Optional[EquitySignal]:
        if candles.empty or candles.iloc[-1].get("gap_after", False):
            return None
        indicators = calculate_all_indicators(candles).iloc[-1]
        if pd.isna(indicators["ema_9"]) or pd.isna(indicators["rsi"]):
            return None
        close = float(indicators["Close"])
        ema = float(indicators["ema_9"])
        rsi = float(indicators["rsi"])
        vwap = (
            None if pd.isna(indicators["vwap"]) else float(indicators["vwap"])
        )
        if close > ema and rsi >= self.rsi_entry_threshold:
            return EquitySignal(
                symbol=symbol,
                price=close,
                timestamp=candles.index[-1],
                rsi=rsi,
                ema=ema,
                vwap=vwap,
            )
        return None
