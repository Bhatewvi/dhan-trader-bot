"""Expiry-day research on real Dhan option bars (read-only, paper-only, no orders).

`fetch` caches today's SENSEX index/futures bars and the two nearest weekly option
expiries around spot. `analyse` compares same-day (0DTE) and next-week ATM options:
premium level, 1-minute premium range, and replay of the paper signal with the
configured SL/target/trail. Costs are assumptions and remain UNVERIFIED.
"""

from datetime import date, timedelta
from itertools import product
from pathlib import Path
import sys

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from research import backtest as B  # noqa: E402
from research.fetch_data import client, minute_bars  # noqa: E402
from instruments import (  # noqa: E402
    load_scrip_master, resolve_future_security_id, resolve_index_security_id,
)

OUT = ROOT / "artifacts" / "research"


def fetch(day=None):
    day = day or date.today()
    c = client()
    master = load_scrip_master()
    index = minute_bars(c, resolve_index_security_id(master, "SENSEX"), "IDX_I", "INDEX",
                        day - timedelta(days=7), day)
    fut = minute_bars(c, resolve_future_security_id(master, "SENSEX", day), "BSE_FNO",
                      "FUTIDX", day - timedelta(days=7), day)
    opts = master[(master.SEM_EXM_EXCH_ID == "BSE") & (master.SEM_INSTRUMENT_NAME == "OPTIDX")
                  & master.SEM_TRADING_SYMBOL.str.startswith("SENSEX-")].copy()
    opts["expiry"] = pd.to_datetime(opts.SEM_EXPIRY_DATE).dt.date
    opts["strike"] = opts.SEM_STRIKE_PRICE.astype(float)
    expiries = sorted(e for e in opts.expiry.unique() if e >= day)[:2]
    today = index[index.index.date == day]
    lo, hi = today.Low.min() - 400, today.High.max() + 400
    rows = opts[opts.expiry.isin(expiries) & opts.strike.between(lo, hi)
                & (opts.strike % 100 == 0)]
    bars = {}
    for _, row in rows.iterrows():
        frame = minute_bars(c, row.SEM_SMST_SECURITY_ID, "BSE_FNO", "OPTIDX",
                            day - timedelta(days=7), day)
        if not frame.empty:
            bars[(row.expiry, row.strike, row.SEM_OPTION_TYPE)] = frame
    pd.to_pickle({"index": index, "fut": fut, "options": bars, "expiries": expiries},
                 OUT / f"expiry_day_{day:%Y%m%d}.pkl")
    print("cached", len(bars), "contracts; expiries", expiries, flush=True)


def option_path_for(bars, expiry, spot):
    """Replay real option bars; strike is ATM to index spot, as in paper_live."""
    def path(day, frame, entry, direction, end):
        ts = frame.index[entry - 1]
        if ts not in spot.index:
            return None
        strike = round(spot[ts] / 100) * 100
        opt = bars.get((expiry(day) if callable(expiry) else expiry, float(strike),
                        "CE" if direction > 0 else "PE"))
        if opt is None:
            return None
        window = opt.reindex(frame.index[entry:end])
        if window.Open.isna().iloc[0]:
            return None
        window = window.ffill()
        p0 = window.Open.iloc[0]
        path.premiums.append(p0)
        return list(zip((window.Open - p0).tolist(), (window.High - p0).tolist(),
                        (window.Low - p0).tolist(), (window.Close - p0).tolist()))
    path.premiums = []
    return path


def atm_profile(index, bars, expiry, day):
    """ATM straddle-side premium level and median 1-minute high-low range."""
    spot = index[index.index.date == day].between_time("09:20", "15:00").Close
    level, rng = [], []
    for ts, s in spot.items():
        strike = float(round(s / 100) * 100)
        for kind in ("CE", "PE"):
            opt = bars.get((expiry, strike, kind))
            if opt is not None and ts in opt.index:
                level.append(opt.Close[ts])
                rng.append(opt.High[ts] - opt.Low[ts])
    return np.median(level), np.median(rng), np.percentile(rng, 90)


def analyse(day=None, params=None):
    day = day or date.today()
    data = pd.read_pickle(OUT / f"expiry_day_{day:%Y%m%d}.pkl")
    p = params or B.Params(cost_pts=1.5, stop_slip_pts=2.0)
    for label, src in (("index", data["index"]), ("futures", data["fut"])):
        prepared = [x for x in B.prepare(src) if x[0] == day]
        if not prepared:
            continue
        for expiry in data["expiries"]:
            dte = (expiry - day).days
            lvl, med, p90 = atm_profile(data["index"], data["options"], expiry, day)
            path = option_path_for(data["options"], expiry, data["index"].Close)
            trades = B.run(prepared, p, option_path=path)
            print(f"[{label} signals] expiry {expiry} DTE {dte}: ATM premium ~{lvl:.0f}, "
                  f"1m range median {med:.1f} p90 {p90:.1f}")
            if trades.empty:
                print("   no trades")
                continue
            print(trades[["entry_time", "side", "gross_pts", "net_rs", "reason", "bars"]]
                  .to_string(index=False))
            print(f"   total gross pts {trades.gross_pts.sum():+.1f}, net Rs "
                  f"{trades.net_rs.sum():+.0f}, entry premiums "
                  f"{[round(x) for x in path.premiums]}")


def real_grid(day=None, max_dte=10):
    """Exit grid on real option bars, futures signals, ATM strike from index spot."""
    day = day or date.today()
    data = pd.read_pickle(OUT / f"expiry_day_{day:%Y%m%d}.pkl")
    bars = dict(pd.read_pickle(OUT / "sensex_options_1m.pkl"))
    for key, frame in data["options"].items():
        old = bars.get(key)
        bars[key] = frame if old is None else pd.concat([old, frame]).pipe(
            lambda f: f[~f.index.duplicated(keep="last")].sort_index())
    expiries = sorted({k[0] for k in bars})
    index = pd.concat([pd.read_pickle(OUT / "sensex_index_1m.pkl"), data["index"]])
    index = index[~index.index.duplicated(keep="last")].sort_index()
    fut = pd.concat([pd.read_pickle(OUT / "sensex_fut_1m.pkl"), data["fut"]])
    fut = fut[~fut.index.duplicated(keep="last")].sort_index()

    def policy(next_on_expiry):
        def pick(d):
            live = [e for e in expiries if e >= d]
            if next_on_expiry and live and live[0] == d:
                live = live[1:]
            return live[0] if live and (live[0] - d).days <= max_dte else None
        return pick

    prepared = [x for x in B.prepare(fut) if policy(False)(x[0]) is not None]
    print("sessions", [str(x[0]) for x in prepared])
    rows = []
    for next_on_expiry in (False, True):
        pick = policy(next_on_expiry)
        for sl, target, act, dist, mt in product((15, 20, 25, 30), (25, 35, 50),
                                                 (0, 20, 30), (5, 10), (0, 2, 4)):
            if act and act >= target or (not act and dist == 10):
                continue
            p = B.Params(sl=sl, target=target, trail_activation=act, trail_distance=dist,
                         max_trades_day=mt)
            path = option_path_for(bars, lambda d: pick(d), index.Close)
            t = B.run([x for x in prepared if pick(x[0])], p, option_path=path)
            if t.empty:
                continue
            exp_days = t[[pd.Timestamp(d).weekday() == 3 for d in t.day]]
            rows.append({"next_on_expiry": next_on_expiry, "sl": sl, "target": target,
                         "act": act, "dist": dist, "max_day": mt, "trades": len(t),
                         "win": round((t.net_rs > 0).mean(), 2),
                         "gross_pts": round(t.gross_pts.mean(), 2),
                         "net_rs": round(t.net_rs.sum()),
                         "pos_days": f"{(t.groupby('day').net_rs.sum() > 0).sum()}/"
                                     f"{t.day.nunique()}",
                         "expiry_day_rs": round(exp_days.net_rs.sum())})
    out = pd.DataFrame(rows).sort_values("net_rs", ascending=False)
    out.to_csv(OUT / f"expiry_real_grid_{day:%Y%m%d}.csv", index=False)
    base = out[(out.sl == 15) & (out.target == 25) & (out.act == 20) & (out.dist == 5)]
    print("baseline 15/25/20->5:\n", base.to_string(index=False))
    print("top 15:\n", out.head(15).to_string(index=False))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "fetch":
        fetch()
    if len(sys.argv) > 1 and sys.argv[1] == "grid":
        real_grid()
    else:
        analyse()
