"""SENSEX option-scalping research backtest (offline, paper-only, no orders).

Signals mirror paper_live.signal_side on per-session 1-min candles. Option premium
is either replayed from real Dhan option bars or modelled as
    premium_move = DELTA * favourable_index_move - THETA_PER_MIN * minutes_held
calibrated from real SENSEX weekly option bars (see README "Research").
Intrabar ordering is conservative: gap/stop first, then target, then trail update.
Costs, charges and slippage are assumptions and remain UNVERIFIED.
"""

from dataclasses import dataclass, replace
from datetime import time as dtime
from itertools import product
from pathlib import Path
import json
import sys

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from indicators import calculate_all_indicators  # noqa: E402

DATA = ROOT / "artifacts" / "research"


@dataclass(frozen=True)
class Params:
    sl: float = 15.0
    target: float = 25.0
    trail_activation: float = 20.0   # 0 disables trailing
    trail_distance: float = 5.0
    rsi_long: float = 60.0
    rsi_short: float = 40.0
    entry_start: dtime = dtime(9, 45)
    entry_end: dtime = dtime(15, 0)
    square_off: dtime = dtime(15, 0)
    max_hold_min: int = 0            # 0 disables time stop
    max_trades_day: int = 0          # 0 = unlimited
    skip_expiry_day: bool = False
    cooldown_min: int = 5
    delta: float = 0.53
    theta_per_min: float = 0.05
    cost_pts: float = 1.5            # spread + entry/exit slippage per round trip
    stop_slip_pts: float = 2.0       # extra slippage on stop exits (5s polling)
    qty: int = 40                    # 2 lots x 20 (Dec 2026 lot size)
    charges_rs: float = 70.0         # brokerage+STT+exchange+GST+stamp, UNVERIFIED
    max_daily_loss_rs: float = 5000.0
    strategy: str = "momentum_1m"
    proxy_haircut_pts: float = 0.0   # extra per-trade cost; real replay was ~2.6 pts worse


def session_frames(bars):
    for day, frame in bars.groupby(bars.index.date):
        frame = frame.between_time("09:15", "15:29")
        if len(frame) >= 60:
            yield day, frame


def prepare(bars):
    """Per-session indicators, matching paper_live's same-day candle fetch."""
    out = []
    for day, frame in session_frames(bars):
        ind = calculate_all_indicators(frame)
        five = frame.resample("5min", label="left", closed="left").agg(
            {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}
        ).dropna()
        ind5 = calculate_all_indicators(five)
        # A 5-min candle is usable only after its last 1-min bar completes.
        ind5.index = ind5.index + pd.Timedelta(minutes=4)
        ind["state5"] = _momentum_state(ind5, 60.0, 40.0, 15).reindex(ind.index).fillna(0)
        ind["state5_55"] = _momentum_state(ind5, 55.0, 45.0, 15).reindex(ind.index).fillna(0)
        out.append((day, frame, ind))
    return out


def _momentum_state(ind, rsi_long, rsi_short, warmup):
    close, ema, rsi, vwap = (ind[c].to_numpy(float) for c in ("Close", "ema_9", "rsi", "vwap"))
    state = np.zeros(len(close), dtype=int)
    state[(close > ema) & (close > vwap) & (rsi > rsi_long)] = 1
    state[(close < ema) & (close < vwap) & (rsi < rsi_short)] = -1
    state[np.isnan(ema) | np.isnan(rsi) | np.isnan(vwap)] = 0
    state[:warmup] = 0  # get_latest_indicators needs RSI_PERIOD + 1 candles
    return pd.Series(state, index=ind.index)


def _fire_on_transition(state):
    prev = np.r_[0, state[:-1]]
    return np.where((state != 0) & (state != prev), state, 0)


def signals(ind, p):
    """Return entry triggers: +1 CE / -1 PE on the bar whose completion fires entry."""
    if p.strategy in ("momentum_1m", "fade_1m"):
        state = _momentum_state(ind, p.rsi_long, p.rsi_short, 15).to_numpy()
        fire = _fire_on_transition(state)
        return -fire if p.strategy == "fade_1m" else fire
    if p.strategy in ("momentum_5m", "momentum_5m_55"):
        col = "state5" if p.strategy == "momentum_5m" else "state5_55"
        state = ind[col].to_numpy(int)
        is_close = (ind.index.minute % 5) == 4
        # Hold the 5-min state between completions so transitions are per 5-min bar.
        held = pd.Series(np.where(is_close, state, np.nan), index=ind.index).ffill().fillna(0)
        fire = _fire_on_transition(held.to_numpy(int))
        return np.where(is_close, fire, 0)
    close, high, low, open_ = (ind[c].to_numpy(float) for c in ("Close", "High", "Low", "Open"))
    ema, rsi, vwap = (ind[c].to_numpy(float) for c in ("ema_9", "rsi", "vwap"))
    if p.strategy == "orb":
        times = ind.index.time
        opening = np.array([t < dtime(9, 45) for t in times])
        if not opening.any():
            return np.zeros(len(close), dtype=int)
        orh, orl = high[opening].max(), low[opening].min()
        state = np.zeros(len(close), dtype=int)
        state[(close > orh) & (close > vwap)] = 1
        state[(close < orl) & (close < vwap)] = -1
        state[opening] = 0
        return _fire_on_transition(state)
    if p.strategy == "vwap_pullback":
        state = np.zeros(len(close), dtype=int)
        up = (ema > vwap) & (close > vwap) & (low <= ema) & (close > ema) & (close > open_)
        dn = (ema < vwap) & (close < vwap) & (high >= ema) & (close < ema) & (close < open_)
        state[up & (rsi > 45) & (rsi < 65)] = 1
        state[dn & (rsi < 55) & (rsi > 35)] = -1
        state[:15] = 0
        return _fire_on_transition(state)
    raise ValueError(f"Unknown strategy {p.strategy}")


def exit_path(path, p):
    """path: list of (open, high_fav, low_adv, close) premium P&L points per bar.

    Returns (exit_index, pnl_points, reason)."""
    stop = -p.sl
    peak = -np.inf
    trailing = False
    for j, (o, fav, adv, c) in enumerate(path):
        reason = "TRAIL_STOP" if trailing else "STOP_LOSS"
        if o <= stop:
            return j, o - p.stop_slip_pts, reason
        if adv <= stop:
            return j, stop - p.stop_slip_pts, reason
        if fav >= p.target:
            return j, p.target, "TARGET"
        peak = max(peak, fav)
        if p.trail_activation and peak >= p.trail_activation:
            new_stop = peak - p.trail_distance
            if new_stop > stop:
                stop, trailing = new_stop, True
        if p.max_hold_min and j + 1 >= p.max_hold_min:
            return j, c, "TIME_STOP"
    return len(path) - 1, path[-1][3], "SESSION_END"


def proxy_path(frame, entry, direction, p, end):
    o = frame.Open.to_numpy(float)[entry:end]
    h = frame.High.to_numpy(float)[entry:end]
    lo = frame.Low.to_numpy(float)[entry:end]
    c = frame.Close.to_numpy(float)[entry:end]
    s0 = o[0]
    decay = p.theta_per_min * np.arange(len(o))
    if direction > 0:
        fav, adv = h - s0, lo - s0
    else:
        fav, adv = s0 - lo, s0 - h
    d = direction * p.delta
    return list(zip(
        (d * (o - s0) - decay).tolist(), (p.delta * fav - decay).tolist(),
        (p.delta * adv - decay).tolist(), (d * (c - s0) - decay).tolist(),
    ))


def run(prepared, p, option_path=None):
    """Simulate trades. option_path(day, frame, entry, direction, end) -> path or None."""
    trades = []
    for day, frame, ind in prepared:
        if p.skip_expiry_day and day.weekday() == 3:
            continue
        sig = signals(ind, p)
        times = frame.index.time
        n = len(frame)
        end = int(np.searchsorted(np.array([t >= p.square_off for t in times]), True))
        realized, count, i = 0.0, 0, 1
        last_stop = {}
        while i < n - 1 and i + 1 < end:
            s = sig[i]
            entry = i + 1
            t_entry = times[entry]
            if (s == 0 or t_entry < p.entry_start or t_entry >= p.entry_end
                    or (p.max_trades_day and count >= p.max_trades_day)
                    or realized <= -p.max_daily_loss_rs
                    or (s in last_stop and entry - last_stop[s] < p.cooldown_min)):
                i += 1
                continue
            path = (option_path(day, frame, entry, s, end) if option_path
                    else proxy_path(frame, entry, s, p, end))
            if not path:
                i += 1
                continue
            j, pts, reason = exit_path(path, p)
            net_pts = pts - p.cost_pts - p.proxy_haircut_pts
            rs = net_pts * p.qty - p.charges_rs
            realized += rs
            count += 1
            exit_i = entry + j
            if reason == "STOP_LOSS":
                last_stop[s] = exit_i
            trades.append((day, frame.index[entry], s, pts, net_pts, rs, reason, j + 1))
            i = exit_i + 1
    return pd.DataFrame(trades, columns=[
        "day", "entry_time", "side", "gross_pts", "net_pts", "net_rs", "reason", "bars"])


def metrics(trades, n_days):
    if trades.empty:
        return {"trades": 0, "net_rs": 0.0}
    daily = trades.groupby("day").net_rs.sum()
    equity = daily.cumsum()
    wins, losses = trades.net_rs[trades.net_rs > 0], trades.net_rs[trades.net_rs <= 0]
    monthly = trades.groupby(pd.to_datetime(trades.day).dt.to_period("M")).net_rs.sum()
    return {
        "trades": len(trades),
        "trades_per_day": round(len(trades) / max(n_days, 1), 2),
        "win_rate": round(len(wins) / len(trades), 3),
        "avg_net_pts": round(trades.net_pts.mean(), 2),
        "profit_factor": round(wins.sum() / -losses.sum(), 2) if losses.sum() < 0 else None,
        "net_rs": round(trades.net_rs.sum(), 0),
        "max_dd_rs": round((equity.cummax() - equity).max(), 0),
        "daily_sharpe": round(daily.mean() / daily.std() * np.sqrt(250), 2) if daily.std() else None,
        "positive_months": f"{(monthly > 0).sum()}/{len(monthly)}",
        "exit_mix": trades.reason.value_counts().to_dict(),
    }


def real_option_path_factory(option_bars):
    """Replay real option bars of the nearest listed expiry with <= 14 DTE."""
    expiries = sorted({k[0] for k in option_bars})

    def path(day, frame, entry, direction, end):
        live = [e for e in expiries if 0 <= (e - day).days <= 14]
        if not live:
            return None
        expiry = live[0]
        strike = round(frame.Close.iloc[entry - 1] / 100) * 100
        bars = option_bars.get((expiry, float(strike), "CE" if direction > 0 else "PE"))
        if bars is None:
            return None
        window = bars.reindex(frame.index[entry:end])
        if window.Open.isna().iloc[0]:
            return None
        window = window.ffill()
        p0 = window.Open.iloc[0]
        return list(zip((window.Open - p0).tolist(), (window.High - p0).tolist(),
                        (window.Low - p0).tolist(), (window.Close - p0).tolist()))

    path.days = lambda: {e for e in expiries}
    return path


def grid(prepared, base, space):
    keys = list(space)
    rows = []
    n_days = len(prepared)
    for values in product(*space.values()):
        p = replace(base, **dict(zip(keys, values)))
        if p.trail_activation and p.trail_activation >= p.target:
            continue
        m = metrics(run(prepared, p), n_days)
        rows.append({**dict(zip(keys, values)), **{k: v for k, v in m.items() if k != "exit_mix"}})
    return pd.DataFrame(rows)


EXIT_SETS = {
    "A_15_25_t20d5": dict(sl=15.0, target=25.0, trail_activation=20.0, trail_distance=5.0),
    "B_20_40_notrail": dict(sl=20.0, target=40.0, trail_activation=0.0),
    "C_15_30_t20d8": dict(sl=15.0, target=30.0, trail_activation=20.0, trail_distance=8.0),
    "D_25_50_t30d10": dict(sl=25.0, target=50.0, trail_activation=30.0, trail_distance=10.0),
    "E_10_20_t15d5": dict(sl=10.0, target=20.0, trail_activation=15.0, trail_distance=5.0),
}
STRATEGIES = ["momentum_1m", "fade_1m", "momentum_5m", "momentum_5m_55", "orb", "vwap_pullback"]


def study(prepared, haircut):
    split = int(len(prepared) * 0.6)
    train, test = prepared[:split], prepared[split:]
    rows = []
    for strategy, (exit_name, exit_kw), max_trades, skip_exp in product(
            STRATEGIES, EXIT_SETS.items(), [0, 2], [False, True]):
        p = Params(strategy=strategy, max_trades_day=max_trades, skip_expiry_day=skip_exp,
                   proxy_haircut_pts=haircut, **exit_kw)
        tr, te = metrics(run(train, p), len(train)), metrics(run(test, p), len(test))
        rows.append({"strategy": strategy, "exits": exit_name, "max_trades_day": max_trades,
                     "skip_expiry": skip_exp,
                     **{f"train_{k}": v for k, v in tr.items() if k != "exit_mix"},
                     **{f"test_{k}": v for k, v in te.items() if k != "exit_mix"}})
    return pd.DataFrame(rows), train, test


def main():
    index = pd.read_pickle(DATA / "sensex_index_1m.pkl")
    prepared = prepare(index)
    for haircut in (0.0, 2.5):
        table, train, test = study(prepared, haircut)
        table.to_csv(DATA / f"study_haircut_{haircut}.csv", index=False)
        print(f"\n=== haircut {haircut} pts | train {train[0][0]}..{train[-1][0]} "
              f"| test {test[0][0]}..{test[-1][0]} ===", flush=True)
        cols = ["strategy", "exits", "max_trades_day", "skip_expiry", "train_trades",
                "train_profit_factor", "train_net_rs", "train_positive_months",
                "test_trades", "test_profit_factor", "test_net_rs", "test_max_dd_rs",
                "test_positive_months"]
        best = table.sort_values("train_net_rs", ascending=False)
        print(best[cols].head(12).to_string(index=False), flush=True)
        print("best per strategy (by train):", flush=True)
        print(best.groupby("strategy").head(1)[cols].to_string(index=False), flush=True)


if __name__ == "__main__":
    main()
