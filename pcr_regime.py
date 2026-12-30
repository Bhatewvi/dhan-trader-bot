"""Off-path near-ATM open-interest PCR observation and PAPER entry diagnostics."""

import logging
import math
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping

import requests

from transport_breaker import TransportBreaker

logger = logging.getLogger("scalping_bot")

_POLL_ERRORS = (
    OSError, requests.RequestException, RuntimeError, TypeError, ValueError, KeyError,
)
_STRIKE_RADII = {"BANKNIFTY": 5, "NIFTY": 5, "SENSEX": 6}
_DELTA_WINDOW_SECONDS = 15 * 60
_PCR_CE_LOW = 0.85
_PCR_CE_HIGH = 1.50
_PCR_PE_HIGH = 1.15
_PCR_PE_LOW = 0.65
_PCR_NEUTRAL_LOW = 0.90
_PCR_NEUTRAL_HIGH = 1.05
_PCR_DELTA_THRESHOLD = 0.05


def _finite_nonnegative(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def strike_radius(index_symbol):
    normalized = re.sub(r"[^A-Z0-9]", "", str(index_symbol).upper())
    try:
        return _STRIKE_RADII[normalized]
    except KeyError as error:
        raise ValueError(f"Unsupported index for PCR: {index_symbol}") from error


def near_atm_oi_pcr(chain, index_symbol):
    """Calculate put/call OI ratio across the configured near-ATM strike window."""
    radius = strike_radius(index_symbol)
    if not isinstance(chain, Mapping) or not isinstance(chain.get("oc"), Mapping):
        raise ValueError("Invalid option chain for near-ATM PCR")
    spot = _finite_nonnegative(chain.get("last_price"))
    if spot is None or spot <= 0:
        raise ValueError("Invalid option-chain spot for near-ATM PCR")

    strikes = []
    for raw_strike, legs in chain["oc"].items():
        strike = _finite_nonnegative(raw_strike)
        if strike is None or strike <= 0 or not isinstance(legs, Mapping):
            raise ValueError("Invalid strike in option chain for near-ATM PCR")
        strikes.append((strike, legs))
    strikes.sort(key=lambda item: item[0])

    expected_count = 2 * radius + 1
    if len(strikes) < expected_count:
        raise ValueError("Insufficient strikes for near-ATM PCR window")
    atm_index = min(range(len(strikes)), key=lambda index: abs(strikes[index][0] - spot))
    start = atm_index - radius
    end = atm_index + radius + 1
    if start < 0 or end > len(strikes):
        raise ValueError("Incomplete near-ATM PCR strike window")

    call_oi = 0.0
    put_oi = 0.0
    selected = strikes[start:end]
    for _, legs in selected:
        for side, totals in (("ce", "call"), ("pe", "put")):
            leg = legs.get(side)
            if not isinstance(leg, Mapping):
                raise ValueError("Missing option side in near-ATM PCR window")
            raw_oi = leg["oi"] if "oi" in leg else leg.get("open_interest")
            oi = _finite_nonnegative(raw_oi)
            if oi is None:
                raise ValueError("Missing or invalid OI in near-ATM PCR window")
            if totals == "call":
                call_oi += oi
            else:
                put_oi += oi

    if call_oi <= 0:
        raise ValueError("Near-ATM call OI must be positive for PCR")
    pcr = put_oi / call_oi
    if not math.isfinite(pcr):
        raise ValueError("Invalid near-ATM PCR")
    return {
        "pcr_oi": pcr,
        "pcr_atm_strike": strikes[atm_index][0],
        "pcr_strike_radius": radius,
        "pcr_window_strikes": len(selected),
    }


class PcrObserver:
    """Poll option-chain OI off-path and publish an age-aware PCR snapshot."""

    def __init__(
        self,
        fetch_chain: Callable[[], Mapping],
        index_symbol,
        *,
        enabled=True,
        poll_interval_seconds=60.0,
        stale_after_seconds=180.0,
        should_poll: Callable[[], bool] | None = None,
    ):
        if not callable(fetch_chain):
            raise TypeError("fetch_chain must be callable")
        if poll_interval_seconds < 3.15 or stale_after_seconds <= 0:
            raise ValueError("Invalid PCR polling or stale interval")
        self._fetch_chain = fetch_chain
        self._index_symbol = index_symbol
        self._strike_radius = strike_radius(index_symbol)
        self._should_poll = should_poll or (lambda: True)
        self._enabled = bool(enabled)
        self._poll_interval = float(poll_interval_seconds)
        self._stale_after = float(stale_after_seconds)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._breaker = TransportBreaker()
        self._pcr_oi = None
        self._atm_strike = None
        self._window_strikes = None
        self._updated_at = None
        self._delta_15m = None
        self._history = deque(maxlen=64)
        self._status = "WARMING" if self._enabled else "DISABLED"

    def start(self):
        if not self._enabled or (self._thread and self._thread.is_alive()):
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name=f"{self._index_symbol.lower()}-pcr-observer",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout=5.0):
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=max(0.0, timeout))
            if self._thread.is_alive():
                logger.warning("PCR_OBSERVER shutdown pending: poll still in progress")

    def _mark_error(self, error):
        message = str(error).upper()
        status = (
            "RATE_LIMITED"
            if type(error).__name__ == "DhanRateLimitError"
            or "RL001" in message or "429" in message
            or "RATE LIMIT" in message or "RATE_LIMIT" in message
            else "ERROR"
        )
        with self._lock:
            self._status = status
        logger.warning(
            "PCR_OBSERVER index=%s status=%s error=%s",
            self._index_symbol, status, type(error).__name__,
        )

    def poll_once(self):
        if not self._enabled or not self._should_poll():
            return
        if not self._breaker.allow_request():
            return
        try:
            result = near_atm_oi_pcr(self._fetch_chain(), self._index_symbol)
        except _POLL_ERRORS as error:
            self._breaker.record_failure()
            self._mark_error(error)
            return

        updated_at = time.monotonic()
        with self._lock:
            self._pcr_oi = result["pcr_oi"]
            self._atm_strike = result["pcr_atm_strike"]
            self._window_strikes = result["pcr_window_strikes"]
            self._updated_at = updated_at
            self._history.append((updated_at, self._pcr_oi))
            self._delta_15m = self._calculate_delta(updated_at)
            self._status = "FRESH"
        self._breaker.record_success()
        logger.info(
            "PCR_OBSERVER index=%s status=FRESH pcr_oi=%.4f delta_15m=%s "
            "strike_radius=%s",
            self._index_symbol, result["pcr_oi"],
            "NOT_READY" if self._delta_15m is None else f"{self._delta_15m:.4f}",
            self._strike_radius,
        )

    def _calculate_delta(self, now):
        if len(self._history) < 2:
            return None
        target = now - _DELTA_WINDOW_SECONDS
        tolerance = max(90.0, self._poll_interval * 1.5)
        prior = [
            (timestamp, value)
            for timestamp, value in list(self._history)[:-1]
            if abs(timestamp - target) <= tolerance
        ]
        if not prior:
            return None
        _, prior_value = min(prior, key=lambda item: abs(item[0] - target))
        return self._pcr_oi - prior_value

    def _run(self):
        while not self._stop.is_set():
            self.poll_once()
            if self._stop.wait(self._poll_interval):
                return

    def snapshot(self):
        if not self._enabled:
            return {
                "pcr_oi": None, "pcr_delta_15m": None, "pcr_age_s": None,
                "pcr_status": "DISABLED", "pcr_atm_strike": None,
                "pcr_strike_radius": self._strike_radius,
                "pcr_window_strikes": None,
            }
        with self._lock:
            pcr_oi, atm_strike, window_strikes, updated_at, delta, status = (
                self._pcr_oi, self._atm_strike, self._window_strikes,
                self._updated_at, self._delta_15m, self._status,
            )
        age = None if updated_at is None else max(0.0, time.monotonic() - updated_at)
        if age is not None and age > self._stale_after:
            status = "STALE"
        return {
            "pcr_oi": pcr_oi,
            "pcr_delta_15m": delta,
            "pcr_age_s": age,
            "pcr_status": status,
            "pcr_atm_strike": atm_strike,
            "pcr_strike_radius": self._strike_radius,
            "pcr_window_strikes": window_strikes,
        }


def evaluate_pcr(
    snapshot, side, *, enabled=False, strict_unavailable=True,
    stale_after_seconds=180.0,
):
    """Return explicit near-ATM OI PCR gate and observer-shadow decisions."""
    observed = dict(snapshot) if isinstance(snapshot, Mapping) else {}
    pcr = _finite_nonnegative(observed.get("pcr_oi"))
    delta = observed.get("pcr_delta_15m")
    if isinstance(delta, bool):
        delta = None
    try:
        delta = float(delta)
    except (TypeError, ValueError, OverflowError):
        delta = None
    if delta is not None and not math.isfinite(delta):
        delta = None

    age = _finite_nonnegative(observed.get("pcr_age_s"))
    status = observed.get("pcr_status", "ERROR")
    if status not in {"FRESH", "STALE", "DISABLED", "RATE_LIMITED", "ERROR"}:
        status = "ERROR"
    result = {
        "pcr_oi": pcr,
        "pcr_delta_15m": delta,
        "pcr_age_s": age,
        "pcr_status": status,
        "pcr_atm_strike": observed.get("pcr_atm_strike"),
        "pcr_strike_radius": observed.get("pcr_strike_radius"),
        "pcr_window_strikes": observed.get("pcr_window_strikes"),
        "pcr_filter_enabled": bool(enabled),
        "pcr_neutral_range": [_PCR_NEUTRAL_LOW, _PCR_NEUTRAL_HIGH],
        "pcr_decision": "NO_SIGNAL",
        "pcr_shadow_decision": "NO_SIGNAL",
    }
    normalized_side = side.upper() if isinstance(side, str) else None
    if normalized_side not in ("CE", "PE"):
        return result
    if status == "FRESH" and (age is None or age > stale_after_seconds):
        status = "STALE"
        result["pcr_status"] = status

    shadow = None
    if status != "FRESH" or pcr is None or delta is None:
        shadow = f"UNAVAILABLE_{status if status != 'FRESH' else 'ERROR'}"
        result["pcr_decision"] = (
            "BLOCK_PCR_UNAVAILABLE"
            if enabled and strict_unavailable else
            "NO_BLOCK_STALE" if enabled else "ALLOW_SHADOW"
        )
    elif _PCR_NEUTRAL_LOW <= pcr <= _PCR_NEUTRAL_HIGH:
        shadow = "NEUTRAL_PRICE_ACTION"
        result["pcr_decision"] = "ALLOW_NEUTRAL" if enabled else "ALLOW_SHADOW"
    else:
        if normalized_side == "CE":
            if pcr < _PCR_CE_LOW and delta < -_PCR_DELTA_THRESHOLD:
                shadow = "WOULD_BLOCK_BEARISH_CE"
                enforced = "BLOCK_PCR_BEARISH"
            elif pcr > _PCR_CE_HIGH and delta < -_PCR_DELTA_THRESHOLD:
                shadow = "WOULD_BLOCK_OVERBOUGHT_CE"
                enforced = "BLOCK_PCR_OVERBOUGHT"
        else:
            if pcr > _PCR_PE_HIGH and delta > _PCR_DELTA_THRESHOLD:
                shadow = "WOULD_BLOCK_BULLISH_PE"
                enforced = "BLOCK_PCR_BULLISH"
            elif pcr < _PCR_PE_LOW and delta > _PCR_DELTA_THRESHOLD:
                shadow = "WOULD_BLOCK_OVERSOLD_PE"
                enforced = "BLOCK_PCR_OVERSOLD"
        if shadow is None:
            shadow = "NEUTRAL_PRICE_ACTION"
            result["pcr_decision"] = "ALLOW" if enabled else "ALLOW_SHADOW"
        else:
            result["pcr_decision"] = (
                enforced if enabled else "ALLOW_SHADOW"
            )
    result["pcr_shadow_decision"] = shadow
    return result
