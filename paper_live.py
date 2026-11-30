"""Paper-only Bank Nifty options simulation using Dhan market data."""

import argparse
import io
import json
import math
import os
import re
import signal
import subprocess
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, time as clock_time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests
from dhanhq import dhanhq

from auth import TransientAuthError, verify_profile
from config import (
    MAX_DAILY_LOSS,
    MAX_POSITION_HOLD_MINUTES,
    NUM_LOTS,
    RSI_OVERBOUGHT,
    RSI_OVERSOLD,
    STOP_LOSS_POINTS,
    TARGET_POINTS,
    TRADING_END_TIME,
    get_dhan_context,
)
from indicators import get_latest_indicators

IST = ZoneInfo("Asia/Kolkata")
MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"
INDEX_ID = 25
START = clock_time(9, 15)
MAX_QUOTE_AGE_SECONDS = 30
REPORT_DIR = Path(__file__).resolve().parent / "artifacts"


def running_paper_processes():
    """Find Windows paper runners without exposing process command lines."""
    if os.name != "nt":
        raise RuntimeError("Cannot verify legacy paper processes on this platform")
    system_root = os.environ.get("SystemRoot")
    if not system_root:
        raise RuntimeError("Unable to locate Windows PowerShell; recovery blocked")
    powershell = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    script = r"""
$ErrorActionPreference = 'Stop'
$processes = @(Get-CimInstance Win32_Process -Filter "Name LIKE 'python%.exe' OR Name = 'py.exe'")
$current = $processes | Where-Object { $_.ProcessId -eq CURRENT_PID } | Select-Object -First 1
if (-not $current -or -not $current.CommandLine) { Write-Output 'UNKNOWN'; exit 0 }
$excluded = @([int]$current.ProcessId)
$parentId = $current.ParentProcessId
while ($parentId) {
    $parent = $processes | Where-Object { $_.ProcessId -eq $parentId } | Select-Object -First 1
    if (-not $parent -or $parent.CommandLine -ne $current.CommandLine) { break }
    $excluded += [int]$parent.ProcessId
    $parentId = $parent.ParentProcessId
}
foreach ($process in $processes) {
    if ($excluded -contains [int]$process.ProcessId) { continue }
    if (-not $process.CommandLine) { Write-Output 'UNKNOWN'; continue }
    if ($process.CommandLine -match '(?i)(^|[\s"\\/])paper_live\.py([\s"]|$)' -or
        $process.CommandLine -match '(?i)(^|\s)-m\s+paper_live(\s|$)') {
        Write-Output ("PID:" + $process.ProcessId)
    }
}
""".replace("CURRENT_PID", str(os.getpid()))
    try:
        result = subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=20, check=True,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError("Unable to verify legacy paper processes; recovery blocked") from error
    pids = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        if not re.fullmatch(r"PID:[1-9][0-9]*", line):
            raise RuntimeError("Unable to verify all Python processes; recovery blocked")
        pids.append(int(line[4:]))
    return pids


@contextmanager
def session_lock(directory):
    """Hold an OS-released lock so only one paper session can run."""
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "paper_live.lock").open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RuntimeError(
                "Another paper live-data session holds the lock. "
                "Press Ctrl+C in its window or wait for it to finish, then retry."
            ) from error
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def existing_session(directory, today, requested=None):
    """Find one recoverable daily report; never discard an open position."""
    daily = []
    for path in directory.glob("paper_live_*.json"):
        report = json.loads(path.read_text(encoding="utf-8"))
        if report.get("mode") != "PAPER_LIVE_DATA":
            raise RuntimeError(f"Unrecognized paper report: {path}")
        day = datetime.fromisoformat(report["started_at"]).astimezone(IST).date()
        if day != today and report.get("open_position"):
            raise RuntimeError(f"Previous paper session has an unpriced open position: {path}")
        if day == today:
            daily.append((path, report))
    if len(daily) > 1:
        raise RuntimeError("Multiple same-day paper reports require manual reconciliation")
    if requested is not None:
        if not daily or daily[0][0].resolve() != requested.resolve():
            raise RuntimeError("Requested report is not the unique current-day report")
    if os.name == "nt":
        pids = running_paper_processes()
        if pids:
            raise RuntimeError(
                f"Paper runner process(es) {', '.join(map(str, pids))} are still active. "
                "Press Ctrl+C in the existing session's window or wait for it to finish, "
                "then start or resume again."
            )
    if not daily:
        return None, None
    path, report = daily[0]
    if report.get("status") not in {"RUNNING", "FINISHED", "OPEN_POSITION_UNPRICED", "ERROR"}:
        raise RuntimeError(f"Paper report has an unknown status: {path}")
    if os.name != "nt" and report.get("status") == "RUNNING" and "owner_pid" not in report:
        raise RuntimeError("Cannot verify legacy paper processes on this platform")
    return path, report


def session_window(now):
    end = datetime.combine(now.date(), clock_time.fromisoformat(TRADING_END_TIME), tzinfo=IST)
    start = datetime.combine(now.date(), START, tzinfo=IST)
    if now.weekday() > 4 or now >= end or end <= start:
        raise RuntimeError("No current weekday trading session; start before the configured close")
    return start, end


def load_master():
    response = requests.get(MASTER_URL, timeout=30, allow_redirects=False)
    response.raise_for_status()
    if response.is_redirect:
        raise RuntimeError("Instrument master redirected; refusing unexpected endpoint")
    return pd.read_csv(io.BytesIO(response.content), dtype=str, low_memory=False)


def select_future(master, today):
    rows = master[
        (master["SEM_EXM_EXCH_ID"] == "NSE")
        & (master["SEM_INSTRUMENT_NAME"] == "FUTIDX")
        & master["SEM_TRADING_SYMBOL"].str.startswith("BANKNIFTY-", na=False)
    ].copy()
    rows["expiry"] = pd.to_datetime(rows["SEM_EXPIRY_DATE"], errors="coerce")
    rows = rows[rows["expiry"].dt.date >= today].sort_values("expiry")
    if rows.empty:
        raise RuntimeError("No current Bank Nifty futures contract in instrument master")
    return str(rows.iloc[0]["SEM_SMST_SECURITY_ID"])


def option_lot_size(master, security_id):
    rows = master[
        (master["SEM_EXM_EXCH_ID"] == "NSE")
        & (master["SEM_INSTRUMENT_NAME"] == "OPTIDX")
        & (master["SEM_SMST_SECURITY_ID"] == str(security_id))
        & master["SEM_TRADING_SYMBOL"].str.startswith("BANKNIFTY-", na=False)
    ]
    if len(rows) != 1:
        raise RuntimeError("Option contract is missing or ambiguous in instrument master")
    lot = float(rows.iloc[0]["SEM_LOT_UNITS"])
    if not math.isfinite(lot) or lot <= 0 or not lot.is_integer():
        raise RuntimeError("Invalid option lot size in instrument master")
    return int(lot)


def response_data(response):
    if not isinstance(response, dict) or response.get("status") != "success":
        if isinstance(response, dict) and isinstance(response.get("remarks"), dict):
            code = response["remarks"].get("error_code")
            if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,30}", code):
                raise RuntimeError(f"Dhan market data request failed ({code})")
        raise RuntimeError("Dhan market data request failed")
    data = response.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("Malformed Dhan market data response")
    return data


def completed_candles(data, now):
    fields = ("timestamp", "open", "high", "low", "close", "volume")
    if any(not isinstance(data.get(field), list) for field in fields):
        raise ValueError("Missing historical candle fields")
    if len({len(data[field]) for field in fields}) != 1:
        raise ValueError("Unequal historical candle field lengths")
    frame = pd.DataFrame({field: data[field] for field in fields})
    frame["timestamp"] = pd.to_datetime(
        frame["timestamp"], unit="s", utc=True
    ).dt.tz_convert(IST)
    frame = frame[
        (frame["timestamp"].dt.date == now.date())
        & (frame["timestamp"].dt.time >= START)
        & (frame["timestamp"] + pd.Timedelta(minutes=1) <= now)
    ].copy()
    frame = frame.sort_values("timestamp")
    if frame.empty:
        raise ValueError("No completed session candles")
    expected = datetime.combine(now.date(), START, tzinfo=IST)
    if frame.iloc[0]["timestamp"] != expected:
        raise ValueError("Historical candles do not start at market open")
    if frame["timestamp"].duplicated().any() or (
        frame["timestamp"].diff().dropna() != pd.Timedelta(minutes=1)
    ).any():
        raise ValueError("Historical candles contain gaps or duplicates")
    if now - frame.iloc[-1]["timestamp"].to_pydatetime() > timedelta(seconds=120):
        raise ValueError("Historical candles are stale")
    for column in ("open", "high", "low", "close", "volume"):
        frame[column] = pd.to_numeric(frame[column], errors="raise")
        if not frame[column].map(math.isfinite).all():
            raise ValueError("Historical candle contains non-finite data")
    if (frame[["open", "high", "low", "close"]] <= 0).any().any():
        raise ValueError("Historical candle contains invalid prices")
    if (frame["volume"] < 0).any():
        raise ValueError("Historical candle contains invalid volume")
    if (
        (frame["high"] < frame[["open", "low", "close"]].max(axis=1)).any()
        or (frame["low"] > frame[["open", "high", "close"]].min(axis=1)).any()
    ):
        raise ValueError("Historical candle contains inconsistent OHLC prices")
    frame = frame.set_index("timestamp")
    return frame.rename(columns={
        "open": "Open", "high": "High", "low": "Low",
        "close": "Close", "volume": "Volume",
    })


def executable_quote(payload, security_id, quantity, now, side=None):
    if quantity <= 0:
        raise ValueError("Invalid option quantity")
    if side not in (None, "buy", "sell"):
        raise ValueError("Invalid order side")
    try:
        item = payload["data"]["NSE_FNO"][str(security_id)]
        trade_time = datetime.strptime(
            item["last_trade_time"], "%d/%m/%Y %H:%M:%S"
        ).replace(tzinfo=IST)
        buys = item["depth"]["buy"]
        sells = item["depth"]["sell"]
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise ValueError("Invalid option quote or market depth") from error
    age = (now - trade_time).total_seconds()
    if not 0 <= age <= MAX_QUOTE_AGE_SECONDS:
        raise ValueError("Option last-trade timestamp is stale or future-dated")

    def depth_price(levels, descending, required):
        remaining, total, best, previous = required, 0.0, None, None
        try:
            for level in levels:
                price, available = float(level["price"]), int(level["quantity"])
                if not math.isfinite(price) or price < 0 or available < 0:
                    raise ValueError("Invalid option market depth")
                if not available:
                    continue
                if price <= 0 or (previous is not None and (
                    (descending and price > previous)
                    or (not descending and price < previous)
                )):
                    raise ValueError("Invalid option market depth")
                if best is None:
                    best = price
                previous = price
                filled = min(remaining, available)
                total += filled * price
                remaining -= filled
                if not remaining:
                    break
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("Invalid option market depth") from error
        if remaining:
            raise ValueError("Insufficient displayed option liquidity")
        return total / required, best

    bid, best_bid = depth_price(buys, True, 1 if side == "buy" else quantity)
    ask, best_ask = depth_price(sells, False, 1 if side == "sell" else quantity)
    if best_bid is None or best_ask is None or best_bid > best_ask:
        raise ValueError("Invalid or crossed option market")
    return bid, ask, trade_time


def save_report(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".paper-live-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


class PaperLive:
    def __init__(self, client, master, future, report_path, resume_report=None,
                 entry_deadline=None):
        self.client = client
        self.master = master
        self.future = future
        self.report_path = report_path
        self.report = resume_report if resume_report is not None else {
            "mode": "PAPER_LIVE_DATA",
            "started_at": datetime.now(IST).isoformat(),
            "futures_security_id": future,
            "live_orders_enabled": False,
            "fill_model": "buy asks and sell bids using displayed depth and quantity",
            "limitations": [
                "Simulated fills are not guaranteed executions.",
                "Quote depth update time is unavailable; last trade time is checked instead.",
                "Brokerage, taxes and additional slippage are not modeled; net P&L is unknown.",
            ],
            "closed_trades": [],
            "open_position": None,
            "realized_gross_pnl": 0.0,
            "last_completed_candle": None,
            "winning_trades": 0,
            "losing_trades": 0,
            "status": "RUNNING",
        }
        if resume_report is not None:
            history = self.report.setdefault("recovery_history", [])
            if not isinstance(history, list):
                raise ValueError("Invalid paper report recovery history")
            history.append({
                "recovered_at": datetime.now(IST).isoformat(),
                "previous_status": self.report.get("status"),
                "previous_owner_pid": self.report.get("owner_pid"),
                "previous_updated_at": self.report.get("updated_at"),
            })
        saved_candle = self.report.get("last_completed_candle")
        self.last_candle = pd.Timestamp(saved_candle) if saved_candle else None
        self.entry_deadline = entry_deadline
        self.position = self.report["open_position"]
        self.report["owner_pid"] = os.getpid()
        self.report["status"] = "RUNNING"
        self.persist()

    def persist(self):
        self.report["open_position"] = self.position
        self.report["winning_trades"] = sum(
            trade["gross_pnl"] > 0 for trade in self.report["closed_trades"]
        )
        self.report["losing_trades"] = sum(
            trade["gross_pnl"] < 0 for trade in self.report["closed_trades"]
        )
        self.report["updated_at"] = datetime.now(IST).isoformat()
        save_report(self.report_path, self.report)

    def quote(self, security_id, quantity, side):
        data = response_data(self.client.quote_data({"NSE_FNO": [int(security_id)]}))
        return executable_quote(data, security_id, quantity, datetime.now(IST), side)

    def maybe_enter(self, indicators, now):
        if (
            self.position
            or self.report["realized_gross_pnl"] <= -MAX_DAILY_LOSS
            or (self.entry_deadline is not None and datetime.now(IST) >= self.entry_deadline)
        ):
            return
        close, ema, rsi, vwap = (
            indicators["close"], indicators["ema_9"], indicators["rsi"], indicators["vwap"]
        )
        if close > ema and close > vwap and rsi > RSI_OVERBOUGHT:
            side = "ce"
        elif close < ema and close < vwap and rsi < RSI_OVERSOLD:
            side = "pe"
        else:
            return
        expiries = response_data(self.client.expiry_list(INDEX_ID, "IDX_I")).get("data")
        if not isinstance(expiries, list):
            raise ValueError("Invalid option expiry response")
        eligible = sorted(x for x in expiries if x >= now.date().isoformat())
        if not eligible:
            raise ValueError("No current option expiry")
        expiry = eligible[0]
        chain = response_data(self.client.option_chain(INDEX_ID, "IDX_I", expiry)).get("data")
        if not isinstance(chain, dict) or not chain.get("oc"):
            raise ValueError("Invalid option chain")
        spot = float(chain["last_price"])
        if not math.isfinite(spot) or spot <= 0:
            raise ValueError("Invalid index price in option chain")
        strike = min(chain["oc"], key=lambda value: abs(float(value) - spot))
        security_id = str(chain["oc"][strike][side]["security_id"])
        quantity = option_lot_size(self.master, security_id) * NUM_LOTS
        if quantity <= 0:
            raise ValueError("Invalid position quantity")
        _, ask, trade_time = self.quote(security_id, quantity, "buy")
        if self.entry_deadline is not None and datetime.now(IST) >= self.entry_deadline:
            print("Entry skipped: session deadline passed while fetching data", flush=True)
            return
        self.position = {
            "security_id": security_id, "expiry": expiry, "strike": float(strike),
            "side": side.upper(), "quantity": quantity, "entry_price": ask,
            "entry_time": datetime.now(IST).isoformat(),
            "entry_last_trade_time": trade_time.isoformat(),
            "stop_loss": max(0.05, ask - STOP_LOSS_POINTS),
            "target": ask + TARGET_POINTS,
        }
        self.persist()
        print(f"PAPER entry: {side.upper()} {strike}, quantity {quantity}, ask {ask:.2f}", flush=True)

    def maybe_exit(self, force_reason=None):
        if not self.position:
            return
        position = self.position
        bid, _, trade_time = self.quote(position["security_id"], position["quantity"], "sell")
        now = datetime.now(IST)
        held = now - datetime.fromisoformat(position["entry_time"])
        reason = force_reason
        if not reason and bid <= position["stop_loss"]:
            reason = "STOP_LOSS"
        if not reason and bid >= position["target"]:
            reason = "TARGET"
        if not reason and held >= timedelta(minutes=MAX_POSITION_HOLD_MINUTES):
            reason = "MAX_HOLD"
        if not reason:
            return
        pnl = round((bid - position["entry_price"]) * position["quantity"], 2)
        trade = {
            **position, "exit_time": now.isoformat(), "exit_price": bid,
            "exit_last_trade_time": trade_time.isoformat(), "exit_reason": reason,
            "gross_pnl": pnl, "net_pnl": None,
        }
        self.report["closed_trades"].append(trade)
        self.report["realized_gross_pnl"] = round(
            self.report["realized_gross_pnl"] + pnl, 2
        )
        self.position = None
        self.persist()
        print(f"PAPER exit: {reason}, bid {bid:.2f}, gross P&L {pnl:+.2f}", flush=True)

    def candles(self, now):
        today = now.date()
        data = response_data(self.client.intraday_minute_data(
            self.future, "NSE_FNO", "FUTIDX", today.isoformat(),
            (today + timedelta(days=1)).isoformat(), interval=1,
        ))
        frame = completed_candles(data, now)
        latest = frame.index[-1]
        if latest == self.last_candle:
            return
        indicators = get_latest_indicators(frame)
        if indicators is not None:
            self.maybe_enter(indicators, now)
        self.last_candle = latest
        self.report["last_completed_candle"] = latest.isoformat()
        self.persist()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--duration-minutes", type=int, default=0,
                        help="Stop after this many minutes; 0 means market close")
    parser.add_argument("--resume", type=Path,
                        help="Resume a same-day report with an unpriced open paper position")
    args = parser.parse_args()
    if args.duration_minutes < 0:
        parser.error("--duration-minutes cannot be negative")
    if os.getenv("DHAN_BASE_URL", "https://api.dhan.co").rstrip("/") != "https://api.dhan.co":
        raise RuntimeError("Unexpected Dhan API endpoint")
    now = datetime.now(IST)
    start, end = session_window(now)
    stopping = False

    def request_stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)

    with session_lock(REPORT_DIR):
        report_path, resume_report = existing_session(REPORT_DIR, now.date(), args.resume)
        if now < start:
            print(f"Waiting for market open at {start:%H:%M} IST", flush=True)
            while not stopping and datetime.now(IST) < start:
                time.sleep(min(5, max(0, (start - datetime.now(IST)).total_seconds())))
        if stopping:
            return
        deadline = min(end, datetime.now(IST) + timedelta(minutes=args.duration_minutes)) if args.duration_minutes else end
        context = get_dhan_context()
        retry_delay = 5
        while not stopping and datetime.now(IST) < deadline:
            try:
                profile = verify_profile(context.get_client_id(), context.get_access_token())
                if str(profile.get("dhanClientId", "")) != context.get_client_id():
                    raise RuntimeError("Dhan profile does not match the configured client")
                master = load_master()
                break
            except (TransientAuthError, requests.RequestException) as error:
                print(f"Startup data temporarily unavailable ({type(error).__name__}); retrying in {retry_delay}s", flush=True)
                time.sleep(min(retry_delay, max(0, (deadline - datetime.now(IST)).total_seconds())))
                retry_delay = min(retry_delay * 2, 60)
        else:
            print("Paper session stopped before data became available", flush=True)
            return
        future = select_future(master, now.date())
        if resume_report is not None and resume_report.get("futures_security_id") != future:
            raise RuntimeError("Existing report uses a different futures contract; reconcile it first")
        report_path = report_path or REPORT_DIR / f"paper_live_{now:%Y%m%d_%H%M%S}.json"
        if resume_report is not None:
            print(f"Recovering prior paper session from {report_path}", flush=True)
        bot = PaperLive(
            dhanhq(context), master, future, report_path, resume_report,
            entry_deadline=deadline,
        )
        next_candle_check = 0.0
        failed = False
        print(f"Paper-only live-data session started; report: {report_path}", flush=True)
        try:
            while not stopping and datetime.now(IST) < deadline:
                try:
                    bot.maybe_exit()
                    if time.monotonic() >= next_candle_check:
                        next_candle_check = time.monotonic() + 15
                        bot.candles(datetime.now(IST))
                except (RuntimeError, ValueError, KeyError, TypeError, requests.RequestException) as error:
                    print(f"Market data unavailable: {type(error).__name__}: {error}", flush=True)
                time.sleep(min(5, max(0, (deadline - datetime.now(IST)).total_seconds())))
        except Exception:
            failed = True
            raise
        finally:
            if bot.position:
                try:
                    bot.maybe_exit("SESSION_END")
                except (RuntimeError, ValueError, KeyError, TypeError, requests.RequestException) as error:
                    print(f"Open simulated position could not be priced: {type(error).__name__}", flush=True)
            bot.report["status"] = (
                "OPEN_POSITION_UNPRICED" if bot.position else "ERROR" if failed else "FINISHED"
            )
            bot.persist()
            print(f"Paper session ended; report: {report_path}", flush=True)


if __name__ == "__main__":
    main()
