"""Cache SENSEX research data from DhanHQ v2 Data APIs (read-only, no orders).

Throttled to <= 4 req/s (Data API limit is 5 req/s); backs off on 429/RL001.
Writes pickled DataFrames under artifacts/research/ (git-ignored).
"""

from datetime import date, timedelta
from pathlib import Path
import sys
import time

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import paper_live as P  # noqa: E402
from instruments import (  # noqa: E402
    load_scrip_master, resolve_future_security_id, resolve_index_security_id,
)

OUT = ROOT / "artifacts" / "research"
_last_call = 0.0


def client():
    ctx = P.get_dhan_context()
    c = P.dhanhq(ctx)
    c.dhan_http = P.PaperMarketDataHTTP(ctx.get_client_id(), ctx.get_access_token())
    return c


def call(method, *args, **kwargs):
    global _last_call
    for attempt in range(5):
        wait = 0.25 - (time.monotonic() - _last_call)
        if wait > 0:
            time.sleep(wait)
        _last_call = time.monotonic()
        try:
            return P.response_data(method(*args, **kwargs))
        except P.DhanRateLimitError:
            time.sleep(2 ** attempt)
    raise RuntimeError("Rate limited repeatedly")


def to_frame(data):
    ts = data.get("timestamp") or []
    if not ts:
        return pd.DataFrame(columns=["Open", "High", "Low", "Close", "Volume"])
    frame = pd.DataFrame({
        "Open": data["open"], "High": data["high"], "Low": data["low"],
        "Close": data["close"], "Volume": data.get("volume") or [0] * len(ts),
    }, index=pd.to_datetime(ts, unit="s", utc=True).tz_convert("Asia/Kolkata"))
    return frame[~frame.index.duplicated()].sort_index()


def minute_bars(c, security_id, segment, instrument, start, end):
    frames, cursor = [], start
    while cursor <= end:
        chunk_end = min(end, cursor + timedelta(days=85))
        try:
            data = call(c.intraday_minute_data, str(security_id), segment, instrument,
                        cursor.isoformat(), (chunk_end + timedelta(days=1)).isoformat(),
                        interval=1)
        except RuntimeError:
            data = {}
        frames.append(to_frame(data))
        cursor = chunk_end + timedelta(days=1)
    frames = [f for f in frames if not f.empty]
    if not frames:
        return to_frame({})
    out = pd.concat(frames).sort_index()
    return out[~out.index.duplicated()]


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    c = client()
    master = load_scrip_master()
    today = date.today()

    index = minute_bars(c, resolve_index_security_id(master, "SENSEX"), "IDX_I", "INDEX",
                        today - timedelta(days=365), today)
    index.to_pickle(OUT / "sensex_index_1m.pkl")
    print("index bars", len(index), index.index.min(), index.index.max(), flush=True)

    fut = minute_bars(c, resolve_future_security_id(master, "SENSEX", today), "BSE_FNO",
                      "FUTIDX", today - timedelta(days=90), today)
    fut.to_pickle(OUT / "sensex_fut_1m.pkl")
    print("futures bars", len(fut), fut.index.min(), fut.index.max(), flush=True)

    # Real option bars for still-active weekly contracts near recent spot.
    opts = master[(master.SEM_EXM_EXCH_ID == "BSE") & (master.SEM_INSTRUMENT_NAME == "OPTIDX")
                  & master.SEM_TRADING_SYMBOL.str.startswith("SENSEX-")].copy()
    opts["expiry"] = pd.to_datetime(opts.SEM_EXPIRY_DATE).dt.date
    opts["strike"] = opts.SEM_STRIKE_PRICE.astype(float)
    expiries = sorted(e for e in opts.expiry.unique() if e >= today)[:2]
    recent = index[index.index.date >= today - timedelta(days=14)]
    lo, hi = recent.Low.min() - 300, recent.High.max() + 300
    rows = opts[opts.expiry.isin(expiries) & opts.strike.between(lo, hi)
                & (opts.strike % 100 == 0)]
    bars = {}
    for _, row in rows.iterrows():
        frame = minute_bars(c, row.SEM_SMST_SECURITY_ID, "BSE_FNO", "OPTIDX",
                            today - timedelta(days=21), today)
        if not frame.empty:
            bars[(row.expiry, row.strike, row.SEM_OPTION_TYPE)] = frame
    pd.to_pickle(bars, OUT / "sensex_options_1m.pkl")
    print("option contracts", len(bars), "expiries", expiries, "strikes", lo, hi, flush=True)


if __name__ == "__main__":
    main()
