"""DhanHQ Scrip Master resolution for SENSEX instruments."""

from datetime import date
import io
import math

import pandas as pd
import requests
from dhan_rate_limiter import paced_call


MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"


def load_scrip_master():
    response = paced_call(
        MASTER_URL, requests.get, MASTER_URL, timeout=30, allow_redirects=False,
    )
    response.raise_for_status()
    if response.is_redirect:
        raise RuntimeError("Instrument master redirected; refusing unexpected endpoint")
    return pd.read_csv(io.BytesIO(response.content), dtype=str, low_memory=False)


def _bse(master, instrument):
    return master[
        (master["SEM_EXM_EXCH_ID"].astype(str).str.strip() == "BSE")
        & (master["SEM_INSTRUMENT_NAME"].astype(str).str.strip() == instrument)
    ]


def _trading_symbols(rows):
    return rows["SEM_TRADING_SYMBOL"].astype(str).str.strip().str.upper()


def _derivative_rows(master, instrument, symbol):
    # Dhan BSE derivative symbols look like "SENSEX-Dec2026-FUT"; the trailing
    # "-" keeps SENSEX from also matching SENSEX50 contracts.
    rows = _bse(master, instrument)
    return rows[_trading_symbols(rows).str.startswith(f"{symbol.strip().upper()}-")]


def resolve_index_security_id(master, symbol):
    rows = _bse(master, "INDEX")
    rows = rows[_trading_symbols(rows) == symbol.strip().upper()]
    if len(rows) != 1:
        raise RuntimeError(f"{symbol} index is missing or ambiguous in instrument master")
    security_id = str(rows.iloc[0]["SEM_SMST_SECURITY_ID"]).strip()
    if not security_id.isdigit():
        raise RuntimeError(f"Invalid {symbol} index security ID in instrument master")
    return security_id


def resolve_future_security_id(master, symbol, today: date):
    rows = _derivative_rows(master, "FUTIDX", symbol).copy()
    rows["expiry"] = pd.to_datetime(rows["SEM_EXPIRY_DATE"], errors="coerce")
    rows = rows[rows["expiry"].dt.date >= today].sort_values("expiry")
    if rows.empty:
        raise RuntimeError(f"No current {symbol} futures contract in instrument master")
    return str(rows.iloc[0]["SEM_SMST_SECURITY_ID"]).strip()


def resolve_option_metadata(
    master,
    security_id,
    symbol,
    *,
    expected_expiry=None,
    expected_strike=None,
    expected_option_type=None,
):
    rows = _derivative_rows(master, "OPTIDX", symbol)
    rows = rows[rows["SEM_SMST_SECURITY_ID"].astype(str).str.strip() == str(security_id)]
    if len(rows) != 1:
        raise RuntimeError("Option contract is missing or ambiguous in instrument master")
    row = rows.iloc[0]
    try:
        lot_size = float(row["SEM_LOT_UNITS"])
        # Compact Scrip Master tick sizes are in paise (e.g. 5.0000 = Rs 0.05).
        tick_size = float(row["SEM_TICK_SIZE"]) / 100
        expiry = str(row["SEM_EXPIRY_DATE"])[:10]
        strike = float(row["SEM_STRIKE_PRICE"])
        option_type = str(row["SEM_OPTION_TYPE"]).strip().upper()
    except (KeyError, TypeError, ValueError) as error:
        raise RuntimeError("Option contract metadata is incomplete") from error
    if not math.isfinite(lot_size) or lot_size <= 0 or not lot_size.is_integer():
        raise RuntimeError("Invalid option lot size in instrument master")
    if (
        not math.isfinite(tick_size) or tick_size <= 0
        or not math.isfinite(strike) or strike <= 0
        or option_type not in {"CE", "PE"}
    ):
        raise RuntimeError("Invalid option tick size or type in instrument master")
    if expected_expiry is not None and expiry != str(expected_expiry)[:10]:
        raise RuntimeError("Option expiry does not match the selected contract")
    if expected_strike is not None and strike != float(expected_strike):
        raise RuntimeError("Option strike does not match the selected contract")
    if expected_option_type is not None and option_type != expected_option_type.upper():
        raise RuntimeError("Option type does not match the selected contract")
    return {
        "security_id": str(security_id),
        "lot_size": int(lot_size),
        "tick_size": tick_size,
        "expiry": expiry,
        "strike": strike,
        "option_type": option_type,
    }
