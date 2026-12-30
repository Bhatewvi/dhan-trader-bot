"""VIX observation and log-first market-regime evaluation for PAPER entries."""

import logging
import math
import threading
import time
from collections.abc import Callable, Mapping

import pandas as pd
import requests

from transport_breaker import TransportBreaker

logger = logging.getLogger("scalping_bot")


_FETCH_ERRORS = (
    OSError, requests.RequestException, RuntimeError, TypeError, ValueError, KeyError,
)


def _finite_positive(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def resolve_india_vix_security_id(master):
    """Resolve the unique India VIX index row from Dhan's instrument master."""
    required = {"SEM_SEGMENT", "SEM_INSTRUMENT_NAME", "SEM_SMST_SECURITY_ID"}
    if not required <= set(master.columns):
        raise RuntimeError("Instrument master is missing India VIX identity columns")
    segment = master["SEM_SEGMENT"].fillna("").astype(str).str.strip().str.upper()
    instrument = (
        master["SEM_INSTRUMENT_NAME"].fillna("").astype(str).str.strip().str.upper()
    )
    symbols = []
    for column in ("SEM_TRADING_SYMBOL", "SEM_CUSTOM_SYMBOL"):
        if column in master.columns:
            symbols.append(
                master[column].fillna("").astype(str).str.strip().str.upper()
                .str.replace(r"[^A-Z0-9]", "", regex=True)
            )
    if not symbols:
        raise RuntimeError("Instrument master has no India VIX symbol column")
    symbol_match = symbols[0].eq("INDIAVIX")
    for values in symbols[1:]:
        symbol_match |= values.eq("INDIAVIX")
    rows = master[
        segment.isin({"I", "IDX_I"})
        & instrument.isin({"INDEX", "IDX"})
        & symbol_match
    ]
    if len(rows) != 1:
        raise RuntimeError("India VIX is missing or ambiguous in instrument master")
    security_id = str(rows.iloc[0]["SEM_SMST_SECURITY_ID"]).strip()
    if not security_id or security_id.lower() == "nan":
        raise RuntimeError("India VIX security ID is missing in instrument master")
    return security_id


def extract_vix_quote(payload, security_id):
    """Return observed (last, open) VIX values or raise on incomplete quotes."""
    try:
        item = payload["data"]["IDX_I"][str(security_id)]
        opening = item["ohlc"]["open"]
        last = item["last_price"]
    except (KeyError, TypeError) as error:
        raise ValueError("India VIX quote is missing required fields") from error
    opening, last = _finite_positive(opening), _finite_positive(last)
    if opening is None or last is None:
        raise ValueError("India VIX quote contains an invalid open or last price")
    return last, opening


def completed_five_minute_bars(frame):
    """Aggregate complete 1-minute candles into five-minute OHLCV bars."""
    required = {"Open", "High", "Low", "Close", "Volume"}
    if not isinstance(frame, pd.DataFrame) or not required <= set(frame.columns):
        return pd.DataFrame(columns=sorted(required))
    if not isinstance(frame.index, pd.DatetimeIndex) or frame.empty:
        return pd.DataFrame(columns=sorted(required))
    rule = {"origin": "start_day", "offset": "15min", "closed": "left", "label": "right"}
    bars = frame.resample("5min", **rule).agg({
        "Open": "first", "High": "max", "Low": "min",
        "Close": "last", "Volume": "sum",
    })
    counts = frame["Close"].resample("5min", **rule).count()
    return bars.loc[counts.eq(5)].dropna(subset=["Open", "High", "Low", "Close"])


def structure_regime_metrics(
    frame, indicators, lookback=20, percentile=0.2, extension_atr_multiplier=0.5
):
    """Compute 5-minute ATR, BB-width compression and EMA9/VWAP extension diagnostics."""
    metrics = {
        "atr_5m": None,
        "atr_low_threshold": None,
        "bb_width": None,
        "bb_width_low_threshold": None,
        "overextended": None,
        "structure_reasons": [],
        "structure_status": "WARMING",
    }
    if (
        lookback < 2 or not 0 < percentile < 1
        or not math.isfinite(float(extension_atr_multiplier))
        or extension_atr_multiplier <= 0
    ):
        raise ValueError("Invalid regime lookback, percentile, or extension multiplier")
    bars = completed_five_minute_bars(frame)
    if bars.empty:
        return metrics

    close = bars["Close"].astype(float)
    previous_close = close.shift(1)
    true_range = pd.concat(
        [
            bars["High"].astype(float) - bars["Low"].astype(float),
            (bars["High"].astype(float) - previous_close).abs(),
            (bars["Low"].astype(float) - previous_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr_values = true_range.rolling(14, min_periods=14).mean().dropna()
    middle = close.rolling(20, min_periods=20).mean()
    deviation = close.rolling(20, min_periods=20).std(ddof=0)
    bb_width_values = ((4.0 * deviation) / middle).replace(
        [float("inf"), -float("inf")], float("nan")
    ).dropna()

    if not atr_values.empty and math.isfinite(float(atr_values.iloc[-1])):
        metrics["atr_5m"] = float(atr_values.iloc[-1])
        recent_atr = atr_values.tail(lookback)
        if len(recent_atr) == lookback:
            threshold = float(recent_atr.quantile(percentile))
            metrics["atr_low_threshold"] = threshold
            if metrics["atr_5m"] <= threshold:
                metrics["structure_reasons"].append("ATR_TOO_LOW")

    if not bb_width_values.empty and math.isfinite(float(bb_width_values.iloc[-1])):
        metrics["bb_width"] = float(bb_width_values.iloc[-1])
        recent_width = bb_width_values.tail(lookback)
        if len(recent_width) == lookback:
            threshold = float(recent_width.quantile(percentile))
            metrics["bb_width_low_threshold"] = threshold
            if metrics["bb_width"] <= threshold:
                metrics["structure_reasons"].append("BB_WIDTH_TOO_NARROW")

    atr = metrics["atr_5m"]
    try:
        close_value = float(indicators["close"])
        ema = float(indicators["ema_9"])
        vwap = float(indicators["vwap"])
    except (KeyError, TypeError, ValueError, OverflowError):
        close_value = ema = vwap = float("nan")
    if atr and all(math.isfinite(value) for value in (close_value, ema, vwap)):
        metrics["overextended"] = (
            max(abs(close_value - ema), abs(close_value - vwap))
            > extension_atr_multiplier * atr
        )
        if metrics["overextended"]:
            metrics["structure_reasons"].append("OVEREXTENDED_ENTRY")

    metrics["structure_status"] = (
        "READY" if metrics["atr_5m"] is not None and metrics["bb_width"] is not None
        else "WARMING"
    )
    return metrics


class VixObserver:
    """Poll VIX off-path and publish an atomic, age-aware in-memory snapshot."""

    def __init__(self, fetch_quote: Callable[[], tuple[float, float]], *,
                 enabled=True, poll_interval_seconds=60.0, stale_after_seconds=180.0,
                 should_poll: Callable[[], bool] | None = None):
        if not callable(fetch_quote):
            raise TypeError("fetch_quote must be callable")
        if poll_interval_seconds < 1.15 or stale_after_seconds <= 0:
            raise ValueError("Invalid VIX polling or stale interval")
        self._fetch_quote = fetch_quote
        self._should_poll = should_poll or (lambda: True)
        self._enabled = bool(enabled)
        self._poll_interval = float(poll_interval_seconds)
        self._stale_after = float(stale_after_seconds)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._breaker = TransportBreaker()
        self._value = None
        self._open = None
        self._updated_at = None
        self._status = "ERROR" if self._enabled else "DISABLED"

    def start(self):
        if not self._enabled or (self._thread and self._thread.is_alive()):
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="india-vix-observer", daemon=True,
        )
        self._thread.start()

    def stop(self, timeout=5.0):
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=max(0.0, timeout))
            if self._thread.is_alive():
                logger.warning("VIX_OBSERVER shutdown pending: poll still in progress")

    def mark_error(self, error):
        with self._lock:
            self._status = "ERROR"
        logger.warning("VIX_OBSERVER status=ERROR error=%s", type(error).__name__)

    def poll_once(self):
        if not self._enabled:
            return
        if not self._should_poll():
            return
        if not self._breaker.allow_request():
            return
        try:
            value, opening = self._fetch_quote()
            value, opening = _finite_positive(value), _finite_positive(opening)
            if value is None or opening is None:
                raise ValueError("India VIX quote contains an invalid value")
        except _FETCH_ERRORS as error:
            self._breaker.record_failure()
            self.mark_error(error)
            return
        with self._lock:
            self._value = value
            self._open = opening
            self._updated_at = time.monotonic()
            self._status = "FRESH"
        self._breaker.record_success()

    def _run(self):
        while not self._stop.is_set():
            self.poll_once()
            if self._stop.wait(self._poll_interval):
                return

    def snapshot(self):
        if not self._enabled:
            return {
                "vix_value": None, "vix_open": None,
                "vix_intraday_pct_change": None, "vix_age_s": None,
                "vix_status": "DISABLED",
            }
        with self._lock:
            value, opening, updated_at, status = (
                self._value, self._open, self._updated_at, self._status
            )
        age = None if updated_at is None else max(0.0, time.monotonic() - updated_at)
        if age is not None and age > self._stale_after:
            status = "STALE"
        change = (
            (value - opening) / opening * 100.0
            if value is not None and opening is not None else None
        )
        return {
            "vix_value": value,
            "vix_open": opening,
            "vix_intraday_pct_change": change,
            "vix_age_s": age,
            "vix_status": status,
        }


class MarketRegimeGuard:
    def __init__(self, *, vix_filter_enabled=False, regime_filter_enabled=False,
                 vix_min=11.5, vix_normal_max=18.0, vix_elevated_max=22.0,
                 vix_max=22.0, max_intraday_spike_pct=15.0,
                 stale_after_seconds=180.0):
        values = (
            vix_min, vix_normal_max, vix_elevated_max, vix_max,
            max_intraday_spike_pct, stale_after_seconds,
        )
        if not all(math.isfinite(float(value)) and float(value) > 0 for value in values):
            raise ValueError("VIX regime thresholds must be finite and positive")
        if not vix_min < vix_normal_max <= vix_elevated_max or vix_max != vix_elevated_max:
            raise ValueError("VIX regime thresholds are inconsistent")
        self.vix_filter_enabled = bool(vix_filter_enabled)
        self.regime_filter_enabled = bool(regime_filter_enabled)
        self.vix_min = float(vix_min)
        self.vix_normal_max = float(vix_normal_max)
        self.vix_elevated_max = float(vix_elevated_max)
        self.vix_max = float(vix_max)
        self.max_intraday_spike_pct = float(max_intraday_spike_pct)
        self.stale_after_seconds = float(stale_after_seconds)

    def evaluate(self, snapshot: Mapping, structure=None, *, is_expiry_day=None):
        observed = dict(snapshot)
        status = observed.get("vix_status", "ERROR")
        age = observed.get("vix_age_s")
        if isinstance(age, (int, float)) and age > self.stale_after_seconds:
            status = "STALE"
            observed["vix_status"] = status

        value = _finite_positive(observed.get("vix_value"))
        change = observed.get("vix_intraday_pct_change")
        if not isinstance(change, (int, float)) or not math.isfinite(float(change)):
            change = None
        elif isinstance(change, bool):
            change = None

        vix_reasons = []
        if status != "FRESH":
            vix_reasons.append("VIX_DATA_" + (
                status if status in {"STALE", "ERROR", "DISABLED"} else "ERROR"
            ))
        elif value is None:
            vix_reasons.append("VIX_DATA_ERROR")
        else:
            if value < self.vix_min:
                vix_reasons.append("VIX_TOO_LOW_DEAD_CHOP")
            elif value > self.vix_max:
                vix_reasons.append("VIX_TOO_HIGH_STRESS")
            if change is not None and change >= self.max_intraday_spike_pct:
                vix_reasons.append("VIX_INTRADAY_SPIKE")

        if value is None or status != "FRESH":
            vix_regime = "UNKNOWN"
        elif value < self.vix_min:
            vix_regime = "DEAD_CHOP"
        elif value > self.vix_max:
            vix_regime = "STRESS"
        elif value > self.vix_normal_max:
            vix_regime = "ELEVATED"
        else:
            vix_regime = "NORMAL"

        structure = dict(structure or {})
        structure_reasons = list(structure.get("structure_reasons", []))
        structure_known = structure.get("structure_status") == "READY"
        if self.regime_filter_enabled and not structure_known:
            structure_reasons.insert(0, "REGIME_DATA_UNAVAILABLE")
        structure_reasons = list(dict.fromkeys(structure_reasons))
        enforceable = []
        if self.vix_filter_enabled:
            enforceable.extend(vix_reasons)
        if self.regime_filter_enabled:
            enforceable.extend(structure_reasons)
        reasons = list(dict.fromkeys(vix_reasons + structure_reasons))
        if enforceable:
            decision = "BLOCK:" + enforceable[0]
        elif reasons:
            decision = "WOULD_BLOCK:" + reasons[0]
        else:
            decision = "ALLOW"
        tags = ["IS_EXPIRY_DAY"] if is_expiry_day is True else []
        if vix_regime == "ELEVATED":
            tags.append("VIX_ELEVATED")
        return {
            **observed,
            "vix_regime": vix_regime,
            "regime_filter_enabled": self.regime_filter_enabled,
            "vix_filter_enabled": self.vix_filter_enabled,
            "regime_reasons": reasons,
            "regime_decision": decision,
            "is_expiry_day": is_expiry_day,
            "market_condition_tags": tags,
            "structure_metrics": structure,
        }
