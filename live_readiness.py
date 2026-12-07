"""Read-only LIVE readiness check.

Validates every layer that can be tested without risking money: fail-closed
guard states, credentials and profile match, funds and order-list API access,
instrument master, and live market data. It never places, modifies, or
cancels orders, and it never changes any guard. Real order execution can only
be verified by a deliberate, human-authorized live order and stays UNVERIFIED.
"""

import math
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import config
from auth import verify_profile
from config import get_dhan_context, validate_live_mode

IST = ZoneInfo("Asia/Kolkata")


def guard_states():
    return [
        ("TRADING_MODE=LIVE", config.TRADING_MODE == "LIVE"),
        ("LIVE_TRADING_MODE", config.LIVE_TRADING_MODE),
        ("ALLOW_LIVE_ORDERS", config.ALLOW_LIVE_ORDERS),
        ("LIVE_FEED_VALIDATED", config.LIVE_FEED_VALIDATED),
        ("LIVE_ORDER_GUARD_VALIDATED", config.LIVE_ORDER_GUARD_VALIDATED),
        ("FEED_MODE=LIVE", config.FEED_MODE.strip().upper() == "LIVE"),
    ]


def api_success(response):
    return isinstance(response, dict) and response.get("status") == "success"


class MarketReadinessError(RuntimeError):
    """A non-sensitive market-data readiness failure."""


def market_data_check(client, now):
    import paper_live as paper

    symbol = config.INDEX_SYMBOL.strip().upper()
    segments = {"BANKNIFTY": "NSE_FNO", "NIFTY": "NSE_FNO", "SENSEX": "BSE_FNO"}
    if symbol not in segments or config.INDEX_EXCHANGE_SEGMENT != "IDX_I":
        raise MarketReadinessError("Unsupported index or index segment (FINNIFTY excluded)")
    derivative_segment = segments[symbol]
    if (getattr(config, "FUTURES_EXCHANGE_SEGMENT", derivative_segment) != derivative_segment
            or getattr(config, "OPTION_EXCHANGE_SEGMENT", derivative_segment) != derivative_segment):
        raise MarketReadinessError("Derivative segment does not match the configured index")
    print(f"  [INFO] index={symbol} spot_segment=IDX_I derivative_segment={derivative_segment}", flush=True)

    master = paper.load_master()
    index_id = paper.resolve_index_security_id(master, symbol)
    future_id = paper.select_future(master, now.date())
    if not str(index_id).isdigit() or not str(future_id).isdigit():
        raise MarketReadinessError("Invalid spot or futures security ID")
    print(f"  [OK] scrip master: spot={index_id} futures={future_id}", flush=True)

    expiries = paper.response_data(client.expiry_list(int(index_id), "IDX_I")).get("data")
    expiry = (paper.select_banknifty_monthly_expiry(expiries, now.date())
              if symbol == "BANKNIFTY" else paper.select_active_expiry(expiries, now.date()))
    if symbol == "BANKNIFTY" and expiry != paper.select_active_expiry(expiries, now.date()):
        raise MarketReadinessError("Earlier BANKNIFTY expiry skipped; holiday adjustment unverified")
    if expiry == now.date().isoformat() and config.PAPER_LIVE_SKIP_EXPIRY_DAY:
        raise MarketReadinessError("Expiry-day configuration blocks entries")
    if symbol == "SENSEX" and expiry == now.date().isoformat():
        expiry_mode = config.PAPER_LIVE_EXPIRY_DAY_MODE
        if expiry_mode == "skip":
            raise MarketReadinessError("SENSEX expiry-day configuration blocks entries")
        if expiry_mode == "next_expiry":
            expiry = paper.select_active_expiry(expiries, now.date() + timedelta(days=1))
    chain = paper.response_data(client.option_chain(int(index_id), "IDX_I", expiry)).get("data")
    if not isinstance(chain, dict) or not isinstance(chain.get("oc"), dict):
        raise MarketReadinessError("Option chain missing or malformed")
    try:
        spot = float(chain["last_price"])
    except (KeyError, TypeError, ValueError, OverflowError):
        raise MarketReadinessError("Option chain underlying price missing or invalid") from None
    if not math.isfinite(spot) or spot <= 0:
        raise MarketReadinessError("Option chain underlying price missing or invalid")

    itm_steps = (
        config.PAPER_LIVE_EXPIRY_ITM_STEPS
        if expiry == now.date().isoformat() and config.PAPER_LIVE_EXPIRY_ITM_STEPS
        else config.PAPER_LIVE_ITM_STEPS
    )
    options = []
    for side in ("ce", "pe"):
        strike = paper.select_option_strike(chain["oc"], spot, side, itm_steps)
        contract = chain["oc"][strike][side]
        security_id = str(contract["security_id"])
        if not security_id.isdigit():
            raise MarketReadinessError("Option chain security ID missing or invalid")
        if symbol == "SENSEX":
            meta = paper.resolve_option_metadata(
                master, security_id, symbol, expected_expiry=expiry,
                expected_strike=float(strike), expected_option_type=side.upper(),
            )
        else:
            meta = paper.option_contract_metadata(
                master, security_id, symbol, expiry=expiry,
                strike=float(strike), option_type=side,
            )
        options.append((side.upper(), security_id, meta["lot_size"]))
    print(f"  [OK] expiry={expiry} options=" + ", ".join(
        f"{side}:{security_id} lot={lot}" for side, security_id, lot in options
    ), flush=True)

    securities = {"IDX_I": [int(index_id)], derivative_segment: [
        int(future_id), *(int(security_id) for _, security_id, _ in options),
    ]}
    quotes = paper.response_data(client.quote_data(securities))
    try:
        spot_quote = quotes["data"]["IDX_I"][str(index_id)]
        future_quote = quotes["data"][derivative_segment][str(future_id)]
        spot_price = float(spot_quote["last_price"])
        future_price = float(future_quote["last_price"])
        volume = float(future_quote["volume"])
    except (KeyError, TypeError, ValueError, OverflowError):
        raise MarketReadinessError("Spot/futures quote price or futures volume missing or invalid") from None
    if (not all(math.isfinite(value) for value in (spot_price, future_price, volume))
            or spot_price <= 0 or future_price <= 0 or volume < 0):
        raise MarketReadinessError("Spot/futures quote price or futures volume missing or invalid")
    try:
        observed = datetime.strptime(
            future_quote["last_trade_time"], "%d/%m/%Y %H:%M:%S"
        ).replace(tzinfo=IST)
    except (KeyError, TypeError, ValueError):
        raise MarketReadinessError("Futures last-trade timestamp missing or invalid") from None
    age = (now - observed).total_seconds()
    if not 0 <= age <= paper.MAX_QUOTE_AGE_SECONDS:
        raise MarketReadinessError("Futures last-trade timestamp stale or future-dated")
    for side, security_id, lot in options:
        try:
            paper.executable_quote(quotes, security_id, lot * config.NUM_LOTS, now, "buy")
        except paper.QuoteRejection as error:
            allowed = {"LTT_MISSING", "LTT_INVALID", "LTT_STALE", "LTT_FUTURE",
                       "SPREAD_LIMIT", "SPREAD_POINTS_LIMIT"}
            reason = error.reason if error.reason in allowed else "QUOTE_REJECTED"
            raise MarketReadinessError(f"{side} option quote rejected: {reason}") from None
        except ValueError:
            raise MarketReadinessError(f"{side} option quote has invalid or insufficient depth") from None
    print(f"  [OK] spot price, futures volume and option depth: futures_ltt_age={age:.1f}s", flush=True)
    print("  [UNVERIFIED] spot freshness, WebSocket futures-volume subscription, tick delivery and depth update time", flush=True)


def main():
    print("LIVE READINESS CHECK (read-only; no orders are placed or modified)", flush=True)
    failures = []

    print("\n-- Fail-closed guard states --", flush=True)
    for name, enabled in guard_states():
        print(f"  [{'ON ' if enabled else 'OFF'}] {name}", flush=True)
    try:
        validate_live_mode("LIVE")
        print("  [OK] All fail-closed guards are enabled", flush=True)
    except RuntimeError as error:
        print(f"  [BLOCKED] {error}", flush=True)

    print("\n-- Credentials and profile --", flush=True)
    try:
        context = get_dhan_context()
        profile = verify_profile(context.get_client_id(), context.get_access_token())
        if str(profile.get("dhanClientId", "")) == context.get_client_id():
            print("  [OK] Token valid; profile matches configured client", flush=True)
        else:
            failures.append("profile mismatch")
            print("  [FAIL] Profile does not match the configured client", flush=True)
    except Exception as error:  # noqa: BLE001 - report every failure type
        failures.append("credentials")
        print(f"  [FAIL] Credential check: {type(error).__name__}", flush=True)
        print(f"\nResult: NOT READY ({', '.join(failures)})", flush=True)
        return 1

    from dhanhq import dhanhq

    client = dhanhq(context)

    print("\n-- Read-only API access --", flush=True)
    for label, call in (
        ("Funds API (get_fund_limits)", client.get_fund_limits),
        ("Order list API (get_order_list, read-only)", client.get_order_list),
    ):
        try:
            response = call()
            if api_success(response):
                print(f"  [OK] {label}", flush=True)
            else:
                failures.append(label)
                print(f"  [FAIL] {label}: non-success response", flush=True)
        except Exception as error:  # noqa: BLE001
            failures.append(label)
            print(f"  [FAIL] {label}: {type(error).__name__}", flush=True)

    print("\n-- Market data --", flush=True)
    try:
        market_data_check(client, datetime.now(IST))
    except MarketReadinessError as error:
        failures.append("market data")
        print(f"  [FAIL] Market data: {error}", flush=True)
    except Exception as error:  # noqa: BLE001
        failures.append("market data")
        print(f"  [FAIL] Market data: {type(error).__name__}", flush=True)

    print("\n-- UNVERIFIED (cannot be tested without placing a real order) --", flush=True)
    print("  * Real order placement, fills, and rejection handling", flush=True)
    print("  * Live WebSocket feed stability and reconnect behavior", flush=True)
    print("  * Order-guard behavior under real executions", flush=True)
    print("  * Quote depth update time and real fill quality (NOT_OBSERVED)", flush=True)
    print("  * Brokerage, taxes, and slippage (NOT_OBSERVED)", flush=True)
    print("  * Net profitability (UNVERIFIED)", flush=True)
    print("\nEnabling LIVE requires deliberately editing .env guards by hand;", flush=True)
    print("this check never changes them. Strategy profitability is NOT established.", flush=True)

    if failures:
        print(f"\nResult: NOT READY ({', '.join(failures)})", flush=True)
        return 1
    print("\nResult: read-only checks PASSED; live order path remains UNVERIFIED.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
