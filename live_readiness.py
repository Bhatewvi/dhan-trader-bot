"""Read-only LIVE readiness check.

Validates every layer that can be tested without risking money: fail-closed
guard states, credentials and profile match, funds and order-list API access,
instrument master, and live market data. It never places, modifies, or
cancels orders, and it never changes any guard. Real order execution can only
be verified by a deliberate, human-authorized live order and stays UNVERIFIED.
"""

import sys
from datetime import datetime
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
        from config import FUTURES_EXCHANGE_SEGMENT
        from paper_live import load_master, select_future

        master = load_master()
        future = select_future(master, datetime.now(IST).date())
        response = client.quote_data({FUTURES_EXCHANGE_SEGMENT: [int(future)]})
        if api_success(response):
            print(f"  [OK] Instrument master and futures quote ({future})", flush=True)
        else:
            failures.append("market data")
            print("  [FAIL] Futures quote: non-success response", flush=True)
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
