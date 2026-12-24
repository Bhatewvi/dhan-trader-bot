"""Offline guardrail validation for the NIFTY PAPER workspace."""

import config
import live_readiness
from paper_live import balance_allows_index
from vix_regime import MarketRegimeGuard


EXPECTED_INDEX = "NIFTY"


def require(condition, label):
    if not condition:
        raise RuntimeError(f"E2E validation failed: {label}")


def main():
    require(config.INDEX_SYMBOL.strip().upper() == EXPECTED_INDEX, "workspace index")
    require(config.TRADING_MODE == "PAPER", "PAPER mode")
    require(config.PAPER_TRADING, "paper trading enabled")
    require(not config.LIVE_TRADING_MODE, "live trading disabled")
    require(not config.ALLOW_LIVE_ORDERS, "live orders disabled")
    require(not config.LIVE_FEED_VALIDATED, "live feed guard remains disabled")
    require(not config.LIVE_ORDER_GUARD_VALIDATED, "live order guard remains disabled")

    require(config.VIX_OBSERVER_ENABLED, "VIX observer enabled")
    require(not config.VIX_FILTER_ENABLED, "VIX filter remains log-only")
    require(not config.REGIME_FILTER_ENABLED, "regime filter remains log-only")
    require(config.PCR_OBSERVER_ENABLED, "PCR observer enabled")
    require(not config.PCR_FILTER_ENABLED, "PCR filter remains log-only")
    require(config.VIX_POLL_INTERVAL_SECONDS >= 1.15, "VIX quote pacing interval")
    require(config.PCR_POLL_INTERVAL_SECONDS >= 3.15, "PCR option-chain pacing interval")
    require(config.VIX_STALE_AFTER_SECONDS == 180.0, "VIX stale threshold")
    require(config.PCR_STALE_AFTER_SECONDS == 180.0, "PCR stale threshold")
    require(config.VIX_MIN_THRESHOLD == 11.5, "VIX minimum")
    require(config.VIX_NORMAL_MAX == 18.0, "VIX normal maximum")
    require(config.VIX_ELEVATED_MAX == 22.0, "VIX elevated maximum")
    require(config.VIX_MAX_THRESHOLD == 22.0, "VIX stress maximum")
    require(config.VIX_MAX_INTRADAY_SPIKE_PCT == 15.0, "VIX spike threshold")
    require(config.REGIME_LOOKBACK_BARS == 20, "regime lookback")
    require(config.REGIME_LOW_VOL_PERCENTILE == 0.20, "compression percentile")
    require(config.REGIME_EXTENSION_ATR_MULTIPLIER == 0.5, "extension cap")

    minimum = config.PAPER_LIVE_MIN_BALANCE_ALL_INDEXES
    require(minimum == 200_000, "NIFTY-only balance threshold")
    require(balance_allows_index("NIFTY", minimum - 0.01, minimum), "low-balance NIFTY")
    require(not balance_allows_index("BANKNIFTY", minimum - 0.01, minimum),
            "low-balance BANKNIFTY block")
    require(not balance_allows_index("SENSEX", minimum - 0.01, minimum),
            "low-balance SENSEX block")

    original_index = config.INDEX_SYMBOL
    try:
        config.INDEX_SYMBOL = "FINNIFTY"
        try:
            live_readiness.market_data_check(None, live_readiness.datetime.now(live_readiness.IST))
        except live_readiness.MarketReadinessError as error:
            require("FINNIFTY excluded" in str(error), "FINNIFTY preflight exclusion")
        else:
            raise RuntimeError("E2E validation failed: FINNIFTY preflight exclusion")
    finally:
        config.INDEX_SYMBOL = original_index

    guard = MarketRegimeGuard(
        vix_filter_enabled=config.VIX_FILTER_ENABLED,
        regime_filter_enabled=config.REGIME_FILTER_ENABLED,
        vix_min=config.VIX_MIN_THRESHOLD,
        vix_normal_max=config.VIX_NORMAL_MAX,
        vix_elevated_max=config.VIX_ELEVATED_MAX,
        vix_max=config.VIX_MAX_THRESHOLD,
        max_intraday_spike_pct=config.VIX_MAX_INTRADAY_SPIKE_PCT,
        stale_after_seconds=config.VIX_STALE_AFTER_SECONDS,
    )
    log_only = guard.evaluate({
        "vix_value": 10.0,
        "vix_open": 10.0,
        "vix_intraday_pct_change": 0.0,
        "vix_age_s": 0.0,
        "vix_status": "FRESH",
    })
    require(
        log_only["regime_decision"] == "WOULD_BLOCK:VIX_TOO_LOW_DEAD_CHOP",
        "default VIX decision is log-only",
    )
    print(
        f"PASS {EXPECTED_INDEX}: PAPER, VIX/PCR observer defaults, balance guard, "
        "FINNIFTY exclusion"
    )


if __name__ == "__main__":
    main()
