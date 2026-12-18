"""DhanHQ instrument-master resolution helpers."""

import io
from datetime import date
from decimal import Decimal, InvalidOperation

import pandas as pd
import requests
from dhan_rate_limiter import paced_call


MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"


def load_instrument_master():
    response = paced_call(
        MASTER_URL, requests.get, MASTER_URL, timeout=30, allow_redirects=False,
    )
    response.raise_for_status()
    if response.is_redirect:
        raise RuntimeError("Instrument master redirected; refusing unexpected endpoint")
    return pd.read_csv(io.BytesIO(response.content), dtype=str, low_memory=False)


def _column(master, name):
    if name not in master.columns:
        raise RuntimeError(f"Instrument master is missing {name}")
    return master[name].fillna("").astype(str).str.strip()


def _metadata_value(row, *names):
    for name in names:
        if name in row.index:
            return row[name]
    raise KeyError(names[0])


def resolve_index_security_id(master, symbol):
    """Resolve an index security ID from the IDX_I rows in the scrip master."""
    symbol = str(symbol).strip().upper()
    if not symbol:
        raise ValueError("Index symbol cannot be empty")

    segments = _column(master, "SEM_SEGMENT").str.upper()
    instruments = _column(master, "SEM_INSTRUMENT_NAME").str.upper()
    trading_symbols = _column(master, "SEM_TRADING_SYMBOL").str.upper()
    custom_symbols = (
        _column(master, "SEM_CUSTOM_SYMBOL").str.upper()
        if "SEM_CUSTOM_SYMBOL" in master.columns
        else pd.Series("", index=master.index)
    )
    rows = master[
        segments.isin({"I", "IDX_I"})
        & instruments.isin({"INDEX", "IDX"})
        & ((trading_symbols == symbol) | (custom_symbols == symbol))
    ]
    if len(rows) != 1:
        raise RuntimeError("Index is missing or ambiguous in IDX_I instrument master")

    security_id = _column(rows, "SEM_SMST_SECURITY_ID").iloc[0]
    if not security_id or security_id.lower() == "nan":
        raise RuntimeError("Index security ID is missing in instrument master")
    return security_id


def resolve_equity_security_id(master, symbol):
    """Resolve one NSE-listed cash-equity security ID from the scrip master."""
    symbol = str(symbol).strip().upper()
    if not symbol:
        raise ValueError("Equity symbol cannot be empty")

    exchanges = _column(master, "SEM_EXM_EXCH_ID").str.upper()
    segments = _column(master, "SEM_SEGMENT").str.upper()
    instruments = _column(master, "SEM_INSTRUMENT_NAME").str.upper()
    symbols = _column(master, "SEM_TRADING_SYMBOL").str.upper()
    rows = master[
        exchanges.eq("NSE")
        & segments.isin({"E", "NSE_EQ"})
        & instruments.isin({"EQUITY", "EQ", "STOCK"})
        & symbols.eq(symbol)
    ]
    if len(rows) != 1:
        raise RuntimeError(
            f"NSE cash equity {symbol} is missing or ambiguous in instrument master"
        )

    security_id = _column(rows, "SEM_SMST_SECURITY_ID").iloc[0]
    if not security_id or security_id.lower() == "nan":
        raise RuntimeError(f"NSE cash equity {symbol} has no security ID")
    return security_id


def option_contract_metadata(
    master, security_id, symbol, expiry=None, strike=None, option_type=None
):
    """Resolve and validate option metadata for a Dhan NSE_FNO security ID."""
    exchanges = _column(master, "SEM_EXM_EXCH_ID").str.upper()
    segments = _column(master, "SEM_SEGMENT").str.upper()
    instruments = _column(master, "SEM_INSTRUMENT_NAME").str.upper()
    ids = _column(master, "SEM_SMST_SECURITY_ID")
    symbols = _column(master, "SEM_TRADING_SYMBOL").str.upper()
    rows = master[
        exchanges.eq("NSE")
        & segments.isin({"D", "NSE_FNO"})
        & instruments.eq("OPTIDX")
        & ids.eq(str(security_id))
        & symbols.str.startswith(f"{str(symbol).upper()}-", na=False)
    ]
    if len(rows) != 1:
        raise RuntimeError("Option contract is missing or ambiguous in instrument master")

    row = rows.iloc[0]
    try:
        lot_size = Decimal(str(_metadata_value(row, "SEM_LOT_UNITS", "LOT_SIZE")))
        tick_size = Decimal(str(_metadata_value(row, "SEM_TICK_SIZE", "TICK_SIZE")))
        contract_expiry = date.fromisoformat(
            str(_metadata_value(row, "SEM_EXPIRY_DATE", "SM_EXPIRY_DATE"))[:10]
        )
        contract_strike = Decimal(
            str(_metadata_value(row, "SEM_STRIKE_PRICE", "STRIKE_PRICE"))
        )
    except (KeyError, InvalidOperation, ValueError) as error:
        raise RuntimeError("Option contract metadata is incomplete or invalid") from error

    try:
        contract_type = str(
            _metadata_value(row, "SEM_OPTION_TYPE", "OPTION_TYPE")
        ).strip().upper()
    except KeyError as error:
        raise RuntimeError("Option contract metadata is incomplete or invalid") from error
    aliases = {"CALL": "CE", "PUT": "PE"}
    contract_type = aliases.get(contract_type, contract_type)
    if (
        not lot_size.is_finite()
        or lot_size <= 0
        or lot_size != lot_size.to_integral_value()
        or not tick_size.is_finite()
        or tick_size <= 0
        or not contract_strike.is_finite()
        or contract_strike <= 0
        or contract_type not in {"CE", "PE"}
    ):
        raise RuntimeError("Option contract metadata is incomplete or invalid")

    expected_type = aliases.get(str(option_type).upper(), str(option_type).upper())
    if (
        (expiry is not None and contract_expiry != date.fromisoformat(str(expiry)[:10]))
        or (strike is not None and contract_strike != Decimal(str(strike)))
        or (option_type is not None and contract_type != expected_type)
    ):
        raise RuntimeError("Option chain and instrument master contract metadata disagree")

    return {
        "security_id": str(security_id),
        "lot_size": int(lot_size),
        "tick_size": float(tick_size),
        "expiry": contract_expiry.isoformat(),
        "strike": float(contract_strike),
        "option_type": contract_type,
    }


