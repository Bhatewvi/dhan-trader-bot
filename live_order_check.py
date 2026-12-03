"""Bounded SENSEX live order-lifecycle check (Stage A: place + cancel, no fill).

Run without --confirm for a read-only plan. With --confirm (only after explicit
operator approval) it places exactly ONE 1-lot deep-OTM BUY LIMIT order on
BSE_FNO priced at half the current bid, verifies it rests, cancels it, and
confirms positions are flat. It never edits .env, so every LIVE guard and
live_orders_enabled stay false; no trading loop is started. Secrets are never
printed. Real fills (Stage B) are intentionally not implemented here.
"""

import argparse
import json
import math
import sys
import time
import uuid
from datetime import datetime, time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
MARKET_OPEN = dtime(9, 15)
MARKET_CLOSE = dtime(15, 25)
MIN_OTM_FRACTION = 0.03
PRICE_FRACTION_OF_BID = 0.5
POLL_ATTEMPTS = 10
POLL_INTERVAL_SECONDS = 0.5
RESTING = {"TRANSIT", "PENDING"}


def stage_a_price(bid, tick, fraction=PRICE_FRACTION_OF_BID):
    """Tick-aligned limit well below the bid; None if no safe price exists."""
    if not (bid > 0 and tick > 0):
        return None
    ticks = math.floor(round(bid * fraction / tick, 6))
    price = round(ticks * tick, 2)
    return price if tick <= price < bid else None


def select_deep_otm_call(option_chain, spot, min_otm=MIN_OTM_FRACTION):
    """Nearest CE strike at least ``min_otm`` above spot with a live bid."""
    candidates = []
    for strike, legs in (option_chain or {}).items():
        ce = (legs or {}).get("ce") or {}
        if (float(strike) >= spot * (1 + min_otm) and ce.get("security_id")
                and float(ce.get("top_bid_price") or 0) > 0):
            candidates.append((float(strike), ce))
    return min(candidates, key=lambda item: item[0]) if candidates else None


def rows(response):
    from order_manager import response_rows

    return response_rows(response)


def open_position_count(dhan):
    return sum(1 for p in rows(dhan.get_positions()) if int(float(p.get("netQty") or 0)) != 0)


def poll_status(dhan, order_id, log, label, stop_when, sleep=time.sleep):
    status = None
    for _ in range(POLL_ATTEMPTS):
        order = rows(dhan.get_order_by_id(order_id))
        status = str(order[0].get("orderStatus", "")).upper() if order else "UNKNOWN"
        log.append({"t": datetime.now(IST).isoformat(timespec="milliseconds"),
                    "step": label, "orderStatus": status,
                    "filledQty": order[0].get("filledQty") if order else None})
        if status in stop_when:
            break
        sleep(POLL_INTERVAL_SECONDS)
    return status


def run_stage_a(dhan, contract, *, sleep=time.sleep):
    """Place one resting 1-lot LIMIT BUY, cancel it, and verify flat."""
    log = []
    result = {"stage": "A", "contract": contract, "log": log}
    if open_position_count(dhan):
        result["result"] = "ABORTED: account already has open positions"
        return result
    correlation_id = f"SXA{uuid.uuid4().hex[:16]}"
    result["correlationId"] = correlation_id
    response = dhan.place_order(
        security_id=contract["securityId"], exchange_segment="BSE_FNO",
        transaction_type=dhan.BUY, quantity=contract["lotSize"],
        order_type=dhan.LIMIT, product_type=dhan.INTRA,
        price=contract["limitPrice"], validity=dhan.DAY, tag=correlation_id,
    )
    placed = rows(response)
    order_id = str(placed[0]["orderId"]) if placed and placed[0].get("orderId") else None
    if order_id is None:
        by_tag = rows(dhan.get_order_by_correlationID(correlation_id))
        order_id = str(by_tag[0]["orderId"]) if by_tag and by_tag[0].get("orderId") else None
    if order_id is None:
        result["result"] = "NOT_PLACED"
        result["remarks"] = response.get("remarks") if isinstance(response, dict) else None
        result["flat"] = open_position_count(dhan) == 0
        return result
    result["orderId"] = order_id
    status = poll_status(dhan, order_id, log, "after_place",
                         RESTING | {"REJECTED", "TRADED", "PART_TRADED"}, sleep)
    by_tag = rows(dhan.get_order_by_correlationID(correlation_id))
    result["correlation_lookup"] = {
        "orderId": str(by_tag[0].get("orderId")) if by_tag else None,
        "orderStatus": by_tag[0].get("orderStatus") if by_tag else None,
    }
    if status in RESTING | {"PART_TRADED"}:
        cancel = dhan.cancel_order(order_id)
        log.append({"step": "cancel_sent", "status": (cancel or {}).get("status")})
        status = poll_status(dhan, order_id, log, "after_cancel",
                             {"CANCELLED", "TRADED", "REJECTED", "EXPIRED"}, sleep)
    result["final_orderStatus"] = status
    result["open_positions"] = open_position_count(dhan)
    result["flat"] = result["open_positions"] == 0
    result["result"] = (
        "PASS" if status == "CANCELLED" and result["flat"] else
        "REJECTED_BY_BROKER" if status == "REJECTED" and result["flat"] else
        "ATTENTION: check order/position manually"
    )
    return result


def resolve_contract(dhan, master, today):
    from instruments import resolve_index_security_id, resolve_option_metadata

    index_id = int(resolve_index_security_id(master, "SENSEX"))
    expiries = rows(dhan.expiry_list(index_id, "IDX_I"))
    expiry_list = expiries[0].get("data", []) if expiries else []
    expiry = min(e for e in expiry_list if e > today.isoformat())
    time.sleep(3.2)  # Option Chain: <= 1 request / 3 s per underlying/expiry
    chain = rows(dhan.option_chain(index_id, "IDX_I", expiry))
    data = chain[0].get("data", chain[0]) if chain else {}
    spot = float(data["last_price"])
    picked = select_deep_otm_call(data.get("oc"), spot)
    if picked is None:
        raise RuntimeError("No deep-OTM SENSEX CE with a live bid")
    strike, ce = picked
    meta = resolve_option_metadata(master, str(ce["security_id"]), "SENSEX",
                                   expected_expiry=expiry, expected_strike=strike,
                                   expected_option_type="CE")
    row = master[master["SEM_SMST_SECURITY_ID"].astype(str).str.strip() == meta["security_id"]]
    bid = float(ce.get("top_bid_price") or 0)
    return {
        "securityId": meta["security_id"],
        "tradingSymbol": str(row.iloc[0]["SEM_TRADING_SYMBOL"]) if len(row) else None,
        "expiry": meta["expiry"], "strike": strike, "optionType": "CE",
        "lotSize": meta["lot_size"], "tickSize": meta["tick_size"], "indexSpot": spot,
        "bid": bid, "ask": float(ce.get("top_ask_price") or 0),
        "ltp": float(ce.get("last_price") or 0),
        "limitPrice": stage_a_price(bid, meta["tick_size"]),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--confirm", action="store_true",
                        help="Actually place and cancel ONE order (operator-approved only)")
    args = parser.parse_args(argv)

    import config
    from dhanhq import dhanhq
    from paper_live import load_master

    now = datetime.now(IST)
    dhan = dhanhq(config.get_dhan_context())
    try:
        contract = resolve_contract(dhan, load_master(), now.date())
    except RuntimeError as error:
        print(f"Refused (no order placed): {error}. Run during market hours.")
        return 1
    print(json.dumps({"plan": contract, "live_orders_enabled": False}, indent=2), flush=True)
    if not args.confirm:
        print("Dry run only: no order placed. Re-run with --confirm after approval.")
        return 0
    if not (MARKET_OPEN <= now.time() <= MARKET_CLOSE) or now.weekday() >= 5:
        print("Refused: outside market hours (09:15-15:25 IST, Mon-Fri).")
        return 1
    if contract["limitPrice"] is None:
        print("Refused: no safe limit price below the current bid.")
        return 1
    result = run_stage_a(dhan, contract)
    result["live_orders_enabled"] = False
    from paper_live import REPORT_DIR

    out = Path(REPORT_DIR)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"live_order_check_{now:%Y%m%d_%H%M%S}.json"
    path.write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    print(json.dumps(result, indent=2, default=str))
    print(f"Saved {path}")
    return 0 if result["result"] in {"PASS", "REJECTED_BY_BROKER"} else 2


if __name__ == "__main__":
    sys.exit(main())
