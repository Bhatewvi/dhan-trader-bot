"""Pure sizing and Dhan intraday-equity charge helpers (no I/O)."""

import math
from typing import Optional


def estimate_intraday_charges(entry_price: float, exit_price: float, qty: int) -> dict:
    """Round-trip NSE intraday (MIS) charges for a long trade: buy at entry, sell at exit."""
    buy_val = entry_price * qty
    sell_val = exit_price * qty
    brokerage = min(20.0, buy_val * 0.0003) + min(20.0, sell_val * 0.0003)
    stt = sell_val * 0.00025
    txn = (buy_val + sell_val) * 0.0000307
    sebi = (buy_val + sell_val) * 0.000001
    stamp = buy_val * 0.00003
    gst = 0.18 * (brokerage + txn + sebi)
    return {
        "brokerage": brokerage,
        "stt": stt,
        "txn": txn,
        "sebi": sebi,
        "stamp": stamp,
        "gst": gst,
        "total_charges": brokerage + stt + txn + sebi + stamp + gst,
    }


def compute_equity_qty(
    entry_price: float,
    stop_price: float,
    *,
    available_margin: Optional[float],
    risk_per_trade_inr: float = 500.0,
    mis_leverage: float = 5.0,  # verify against live Dhan MIS margin for the symbol
    max_capital_pct: float = 0.80,
    min_qty: int = 1,
) -> int:
    """Size from the unchanged stop distance and MIS margin; 0 means skip the trade."""
    values = (entry_price, stop_price, risk_per_trade_inr, mis_leverage, max_capital_pct)
    if available_margin is None or not all(math.isfinite(v) for v in (*values, available_margin)):
        return 0
    risk_per_share = abs(entry_price - stop_price)
    if risk_per_share <= 0 or entry_price <= 0 or available_margin <= 0:
        return 0
    qty_by_risk = math.floor(risk_per_trade_inr / risk_per_share)
    qty_by_margin = math.floor(
        available_margin * mis_leverage * max_capital_pct / entry_price
    )
    qty = min(qty_by_risk, qty_by_margin)
    return qty if qty >= min_qty else 0


def fee_guard(
    entry_price: float,
    target_price: float,
    qty: int,
    max_charge_to_target_ratio: float = 0.20,
) -> dict:
    """Check the target still nets positive profit after round-trip charges."""
    gross = abs(target_price - entry_price) * qty
    charges = estimate_intraday_charges(entry_price, target_price, qty)["total_charges"]
    net = gross - charges
    ok = net > 0 and charges <= max_charge_to_target_ratio * gross
    return {"ok": ok, "gross_target_pnl": gross, "est_charges": charges, "net_target_pnl": net}
