"""Single-stock F&O OI put-call-ratio validation with a cached, off-loop fetcher."""

import threading
import time
from dataclasses import dataclass
from datetime import date, datetime
from typing import Callable, Optional

from utils import logger

OK = "OK"


@dataclass(frozen=True)
class PcrConfig:
    enabled: bool = True
    require_fresh_chain: bool = True
    max_chain_age_seconds: float = 900.0
    min_total_oi: int = 50000
    long_min: float = 0.85
    long_max: float = 1.65
    long_overextended: float = 1.80
    short_min: float = 0.55
    short_max: float = 1.15
    short_overextended: float = 0.45
    refresh_seconds: float = 300.0


@dataclass(frozen=True)
class ChainSnapshot:
    put_oi: float
    call_oi: float
    timestamp: float  # time.time() of the fetch


def validate_stock_pcr(
    side: str,
    snapshot: Optional[ChainSnapshot],
    config: PcrConfig,
    *,
    now: Optional[float] = None,
) -> tuple[bool, str, Optional[float]]:
    """Return (allowed, reason, pcr). OI-based PCR only; fails closed on missing data."""
    if not config.enabled:
        return True, "PCR_DISABLED", None
    if snapshot is None:
        return False, "PCR_NO_DATA", None
    current = time.time() if now is None else now
    if config.require_fresh_chain and current - snapshot.timestamp > config.max_chain_age_seconds:
        return False, "PCR_STALE_CHAIN", None
    total = snapshot.put_oi + snapshot.call_oi
    if snapshot.call_oi <= 0 or total < config.min_total_oi:
        return False, "PCR_LOW_LIQUIDITY", None
    pcr = snapshot.put_oi / snapshot.call_oi
    side = side.upper()
    if side == "LONG":
        if pcr >= config.long_overextended:
            return False, "PCR_OVEREXTENDED_FOR_LONG", pcr
        if not config.long_min <= pcr <= config.long_max:
            return False, "PCR_OUT_OF_LONG_BAND", pcr
    elif side == "SHORT":
        if pcr <= config.short_overextended:
            return False, "PCR_OVEREXTENDED_FOR_SHORT", pcr
        if not config.short_min <= pcr <= config.short_max:
            return False, "PCR_OUT_OF_SHORT_BAND", pcr
    else:
        return False, "PCR_UNKNOWN_SIDE", pcr
    return True, OK, pcr


def _payload(response):
    """Unwrap the SDK's {'data': {'data': ...}} envelope; None on failure."""
    if not isinstance(response, dict) or response.get("status") not in (None, "success"):
        return None
    data = response.get("data")
    if isinstance(data, dict) and isinstance(data.get("data"), (dict, list)):
        return data["data"]
    return data


def fetch_chain_snapshot(
    client, security_id: str, today: Optional[date] = None
) -> Optional[ChainSnapshot]:
    """Sum OI over the nearest-expiry single-stock chain; None if unavailable."""
    expiries = _payload(client.expiry_list(int(security_id), "NSE_FNO"))
    if not isinstance(expiries, list) or not expiries:
        return None
    today = today or datetime.now().date()
    upcoming = sorted(
        e for e in (str(item)[:10] for item in expiries) if e >= today.isoformat()
    )
    if not upcoming:
        return None
    chain = _payload(client.option_chain(int(security_id), "NSE_FNO", upcoming[0]))
    oc = chain.get("oc") if isinstance(chain, dict) else None
    if not isinstance(oc, dict) or not oc:
        return None
    put_oi = call_oi = 0.0
    for strike in oc.values():
        if not isinstance(strike, dict):
            continue
        for key, leg in (("ce", "call"), ("pe", "put")):
            contract = strike.get(key)
            try:
                oi = float(contract.get("oi", 0)) if isinstance(contract, dict) else 0.0
            except (TypeError, ValueError):
                oi = 0.0
            if oi > 0:
                if leg == "call":
                    call_oi += oi
                else:
                    put_oi += oi
    return ChainSnapshot(put_oi, call_oi, time.time())


class PcrProvider:
    """Thread-safe snapshot cache; refresh() blocks and belongs off the event loop."""

    def __init__(self, security_ids: dict[str, str], client_factory: Callable[[], object], fetcher=fetch_chain_snapshot):
        self.security_ids = security_ids
        self._client_factory = client_factory
        self._fetcher = fetcher
        self._lock = threading.Lock()
        self._snapshots: dict[str, ChainSnapshot] = {}

    def get(self, symbol: str) -> Optional[ChainSnapshot]:
        with self._lock:
            return self._snapshots.get(symbol)

    def refresh(self) -> None:
        try:
            client = self._client_factory()
        except Exception as error:
            logger.warning("PCR chain client unavailable (%s); entries will skip", type(error).__name__)
            return
        for symbol, security_id in self.security_ids.items():
            try:
                snapshot = self._fetcher(client, security_id)
            except Exception as error:
                logger.warning("PCR chain fetch failed for %s (%s)", symbol, type(error).__name__)
                continue
            if snapshot is None:
                logger.warning("PCR chain unavailable for %s; entries will skip", symbol)
                continue
            with self._lock:
                self._snapshots[symbol] = snapshot
