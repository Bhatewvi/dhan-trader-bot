"""Paper-only BANKNIFTY options simulation using Dhan market data."""

import argparse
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
from decimal import Decimal
from http.client import IncompleteRead
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests
from dhanhq import DhanContext, dhanhq
from dhan_rate_limiter import PacedDhanHTTP
from transport_breaker import TransportBreaker
from urllib3.exceptions import ProtocolError, TimeoutError as Urllib3TimeoutError

from auth import (
    AUTO_LOGIN_PAUSE_MESSAGE,
    AutoLoginCooldownError,
    AuthError,
    ExpiredTokenError,
    TransientAuthError,
    get_client_id,
    recover_access_token,
    reject_access_token,
    redact_sensitive,
    token_rejected,
    verify_profile,
)
from config import (
    INDEX_EXCHANGE_SEGMENT,
    INDEX_SECURITY_ID,
    INDEX_SYMBOL,
    MAX_DAILY_LOSS,
    MAX_POSITION_HOLD_MINUTES,
    PAPER_LIVE_PROMISING_HOLD_MAX_SECONDS,
    NUM_LOTS,
    PAPER_LIVE_ATR_STOP_MULTIPLIER,
    PAPER_LIVE_ATR_TARGET_MULTIPLIER,
    PAPER_LIVE_ENTRY_END_TIME,
    PAPER_LIVE_ENTRY_START_TIME,
    PAPER_LIVE_EXIT_FUTURE_TOLERANCE_SECONDS,
    PAPER_LIVE_EXPIRY_ITM_STEPS,
    PAPER_LIVE_ITM_STEPS,
    PAPER_LIVE_MAX_CONSECUTIVE_LOSSES,
    PAPER_LIVE_MAX_SPREAD_BPS,
    PAPER_LIVE_MAX_SPREAD_POINTS,
    PAPER_LIVE_LOSS_COOLDOWN_SECONDS,
    PAPER_LIVE_EXIT_PRIORITY,
    PAPER_LIVE_WEEKLY_ENTRY_CUTOFF_IST,
    PAPER_LIVE_MIN_BALANCE_ALL_INDEXES,
    PAPER_LIVE_MIN_TREND_SEPARATION_BPS,
    PAPER_LIVE_TP1_ENABLED,
    PAPER_LIVE_TP1_POINTS,
    PAPER_LIVE_TP1_BOOK_PERCENT,
    PAPER_LIVE_BREAKEVEN_BUFFER_POINTS,
    PAPER_LIVE_RUNNER_TRAIL_POINTS,
    PAPER_LIVE_SKIP_EXPIRY_DAY,
    PAPER_LIVE_REQUIRE_SIGNAL_TRANSITION,
    PAPER_LIVE_REQUIRE_TREND_ALIGNMENT,
    PAPER_LIVE_PREVIOUS_BAR_BREAKOUT,
    PAPER_LIVE_STEP_TRAIL_ENABLED,
    PAPER_LIVE_STOP_COOLDOWN_SECONDS,
    PAPER_LIVE_TRADING_WINDOWS,
    PAPER_LIVE_TRAILING_ACTIVATION_POINTS,
    PAPER_LIVE_TRAILING_STEP_POINTS,
    PAPER_LIVE_PYRAMID_ENABLED,
    PAPER_LIVE_PYRAMID_MAX_LEGS,
    PAPER_LIVE_PYRAMID_MIN_PROFIT_POINTS,
    PAPER_LIVE_PYRAMID_STEP_QTY,
    PAPER_LIVE_PYRAMID_MOVE_SL_TO_BREAKEVEN,
    PAPER_LIVE_PYRAMID_TRAIL_IN_PROFIT,
    PAPER_LIVE_PYRAMID_CUTOFF_TIME_IST,
    PCR_FILTER_ENABLED,
    PCR_FAIL_CLOSED_ON_UNAVAILABLE,
    PCR_OBSERVER_ENABLED,
    PCR_POLL_INTERVAL_SECONDS,
    PCR_STALE_AFTER_SECONDS,
    REGIME_EXTENSION_ATR_MULTIPLIER,
    REGIME_FILTER_ENABLED,
    REGIME_LOOKBACK_BARS,
    REGIME_LOW_VOL_PERCENTILE,
    RSI_OVERBOUGHT,
    RSI_OVERSOLD,
    STOP_LOSS_POINTS,
    TARGET_POINTS,
    TRADING_END_TIME,
    VIX_ELEVATED_MAX,
    VIX_FILTER_ENABLED,
    VIX_MAX_INTRADAY_SPIKE_PCT,
    VIX_MAX_THRESHOLD,
    VIX_MIN_THRESHOLD,
    VIX_NORMAL_MAX,
    VIX_OBSERVER_ENABLED,
    VIX_POLL_INTERVAL_SECONDS,
    VIX_STALE_AFTER_SECONDS,
    get_dhan_context,
)
from indicators import get_latest_indicators
from instrument_master import (
    load_instrument_master,
    option_contract_metadata,
    resolve_index_security_id,
)
from utils import (
    CircuitOpenError,
    logger,
    option_expiry_context,
    select_active_expiry,
    select_banknifty_monthly_expiry,
    trading_deadline,
)
from vix_regime import (
    MarketRegimeGuard,
    VixObserver,
    extract_vix_quote,
    resolve_india_vix_security_id,
    structure_regime_metrics,
)
from pcr_regime import PcrObserver, evaluate_pcr

IST = ZoneInfo("Asia/Kolkata")
MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"
START = clock_time(9, 15)
MAX_QUOTE_AGE_SECONDS = 30
QUOTE_REJECTION_LOG_INTERVAL_SECONDS = 60
WEEKLY_OPTION_ENTRY_CUTOFF_INDEX_SYMBOLS = frozenset({"NIFTY", "SENSEX"})


def weekly_option_entry_cutoff_active(index_symbol, now):
    if str(index_symbol).strip().upper() not in WEEKLY_OPTION_ENTRY_CUTOFF_INDEX_SYMBOLS:
        return False
    local_time = now.astimezone(IST).time()
    return PAPER_LIVE_WEEKLY_ENTRY_CUTOFF_IST < local_time <= clock_time(11, 30)


def _report_directory(root, index_symbol):
    namespace = re.sub(r"[^A-Z0-9_-]", "_", index_symbol.upper())
    if not namespace:
        raise ValueError("Index symbol cannot be empty")
    return Path(root) / "artifacts" / namespace


REPORT_DIR = _report_directory(Path(__file__).resolve().parent, INDEX_SYMBOL)


def _paper_script_pattern(script_path):
    escaped_path = re.escape(str(Path(script_path).resolve()))
    return r'(?i)(?:^|[\s"])' + escaped_path + r'(?=$|[\s"])'


def running_paper_processes():
    """Find runners of this exact script without exposing process command lines."""
    if os.name != "nt":
        raise RuntimeError("Cannot verify legacy paper processes on this platform")
    system_root = os.environ.get("SystemRoot")
    if not system_root:
        raise RuntimeError("Unable to locate Windows PowerShell; recovery blocked")
    powershell = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    script_pattern = _paper_script_pattern(Path(__file__)).replace("'", "''")
    script = r"""
$ErrorActionPreference = 'Stop'
$scriptPattern = 'SCRIPT_PATTERN'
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
    if ($process.CommandLine -and $process.CommandLine -match $scriptPattern) {
        Write-Output ("PID:" + $process.ProcessId)
    }
}
""".replace("CURRENT_PID", str(os.getpid())).replace(
        "SCRIPT_PATTERN", script_pattern
    )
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


def stop_paper_processes(pids, script_path):
    """Force-stop only verified Windows invocations of this absolute script path."""
    if not pids:
        return
    if os.name != "nt":
        raise RuntimeError("Automatic paper restart is available only on Windows")
    system_root = os.environ.get("SystemRoot")
    if not system_root:
        raise RuntimeError("Unable to locate Windows PowerShell; restart blocked")
    powershell = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    path_literal = str(script_path.resolve()).replace("'", "''")
    pid_list = ",".join(str(int(pid)) for pid in pids)
    script = r"""
$ErrorActionPreference = 'Stop'
$scriptPath = 'SCRIPT_PATH'
$ids = @(PIDS)
$targets = @()
$pattern = '^\s*(?:"[^"]*[\\/](?:python\d*|py)\.exe"|[^\s"]*(?:python\d*|py)\.exe)\s+(?:-3(?:\.\d+)?\s+)?(?:-u\s+)?(?:"' +
    [regex]::Escape($scriptPath) + '"|' + [regex]::Escape($scriptPath) + ')(?=$|\s)'
foreach ($id in $ids) {
    $p = Get-CimInstance Win32_Process -Filter "ProcessId=$id"
    if (-not $p) { continue }
    if (-not $p.CommandLine -or $p.CommandLine -notmatch $pattern) {
        Write-Output "UNVERIFIED:$id"
        exit 4
    }
    $targets += $p
}
foreach ($target in $targets) {
    $depth = 0
    $parentId = $target.ParentProcessId
    while ($parentId -and ($parent = $targets | Where-Object { $_.ProcessId -eq $parentId } | Select-Object -First 1)) {
        $depth++
        $parentId = $parent.ParentProcessId
    }
    $target | Add-Member -NotePropertyName RestartDepth -NotePropertyValue $depth
}
foreach ($target in ($targets | Sort-Object RestartDepth -Descending)) {
    $p = Get-CimInstance Win32_Process -Filter "ProcessId=$($target.ProcessId)"
    if (-not $p) { continue }
    if ($p.CreationDate -ne $target.CreationDate -or $p.CommandLine -ne $target.CommandLine) {
        Write-Output "UNVERIFIED:$($target.ProcessId)"
        exit 4
    }
    $handle = Get-Process -Id $p.ProcessId -ErrorAction Stop
    Stop-Process -Id $p.ProcessId -ErrorAction Stop
    if (-not $handle.WaitForExit(10000)) { throw "Process did not exit" }
    Write-Output "STOPPED:$($p.ProcessId)"
}
""".replace("PIDS", pid_list).replace("SCRIPT_PATH", path_literal)
    try:
        result = subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError("Unable to stop paper processes; restart blocked") from error
    if result.returncode:
        unverified = next(
            (line.strip() for line in result.stdout.splitlines()
             if re.fullmatch(r"UNVERIFIED:[1-9][0-9]*", line.strip())),
            None,
        )
        if unverified:
            raise RuntimeError(
                f"Cannot verify paper runner PID {unverified.split(':')[1]} belongs to this "
                "script. Stop it with Ctrl+C in its own window, then retry."
            )
        raise RuntimeError("Unable to stop paper processes; restart blocked")
    for line in result.stdout.splitlines():
        if re.fullmatch(r"STOPPED:[1-9][0-9]*", line.strip()):
            print(f"Stopped paper runner PID {line.strip().split(':')[1]}", flush=True)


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
    end = trading_deadline(now, TRADING_END_TIME)
    start = datetime.combine(now.date(), START, tzinfo=IST)
    if now.weekday() > 4 or now >= end or end <= start:
        raise RuntimeError(
            f"No current weekday trading session; start before {end:%H:%M} IST close "
            "(15:00 IST safety cutoff)"
        )
    return start, end


def format_trading_window(window):
    start, end = window
    return f"{start.isoformat(timespec='minutes')}-{end.isoformat(timespec='minutes')}"


def load_master():
    return load_instrument_master()


def select_index(master):
    return resolve_index_security_id(master, INDEX_SYMBOL)


def select_future(master, today):
    rows = master[
        (master["SEM_EXM_EXCH_ID"] == "NSE")
        & (master["SEM_SEGMENT"].isin(["D", "NSE_FNO"]))
        & (master["SEM_INSTRUMENT_NAME"] == "FUTIDX")
        & master["SEM_TRADING_SYMBOL"].str.startswith(
            f"{INDEX_SYMBOL}-", na=False
        )
    ].copy()
    rows["expiry"] = pd.to_datetime(rows["SEM_EXPIRY_DATE"], errors="coerce")
    rows = rows[rows["expiry"].dt.date >= today].sort_values("expiry")
    if rows.empty:
        raise RuntimeError(
            f"No current {INDEX_SYMBOL} futures contract in instrument master"
        )
    return str(rows.iloc[0]["SEM_SMST_SECURITY_ID"])


def option_lot_size(master, security_id):
    return option_contract_metadata(master, security_id, INDEX_SYMBOL)["lot_size"]


class DhanTransientDataError(RuntimeError):
    pass


class DhanRateLimitError(DhanTransientDataError):
    pass


class DhanDataAuthError(RuntimeError):
    pass


class QuoteRetryDeferred(RuntimeError):
    pass


class PaperMarketDataHTTP(PacedDhanHTTP):
    def _parse_response(self, response):
        # The SDK loses HTTP status and logs a JSON error for empty/HTML responses.
        try:
            payload = response.json()
        except ValueError:
            return {
                "status": "failure",
                "http_status": response.status_code,
                "remarks": {"error_code": "NON_JSON_RESPONSE"},
            }
        if not isinstance(payload, dict):
            return {
                "status": "failure",
                "http_status": response.status_code,
                "remarks": {"error_code": "INVALID_RESPONSE"},
            }
        result = super()._parse_response(response)
        result["http_status"] = response.status_code
        return result


def trend_separation_bps(indicators):
    """Distance between futures EMA9 and session VWAP in bps; small values mean chop."""
    vwap = float(indicators["vwap"])
    return abs(float(indicators["ema_9"]) - vwap) / vwap * 10_000 if vwap > 0 else 0.0


def balance_allows_index(index_symbol, balance, minimum):
    """Below the minimum balance only NIFTY may trade; unknown balance fails closed."""
    if not minimum or re.sub(r"[^A-Z0-9]", "", str(index_symbol).upper()) == "NIFTY":
        return True
    return balance is not None and balance >= minimum


def response_data(response):
    if not isinstance(response, dict) or response.get("status") != "success":
        if isinstance(response, dict) and response.get("remarks") == (
            "Dhan transport unavailable after 3 attempts"
        ):
            raise DhanTransientDataError("Dhan transport unavailable after 3 attempts")
        status = response.get("http_status") if isinstance(response, dict) else None
        code = None
        token_message = ""
        if isinstance(response, dict) and isinstance(response.get("remarks"), dict):
            candidate = response["remarks"].get("error_code")
            if isinstance(candidate, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,30}", candidate):
                code = candidate.upper()
            candidate = response["remarks"].get("error_message")
            if isinstance(candidate, str):
                token_message = " ".join(candidate.lower().split()).rstrip(".")
        message = "Dhan market data request failed"
        if isinstance(status, int):
            message += f" (HTTP {status})"
        if code:
            message += f" ({code})"
        if status == 429 or code == "RL001":
            raise DhanRateLimitError(message)
        if status == 401 or (status in (400, 403) and code == "DH-901") or (
            status in (400, 403) and code == "DH-906" and token_message in {
            "invalid token", "invalid access token", "token expired",
            "token is expired", "token has expired", "access token expired",
            "token is not active",
        }):
            raise DhanDataAuthError(message + "; Dhan rejected the market-data token")
        if status == 403:
            raise RuntimeError(
                message + "; check Dhan token validity and market-data access permissions"
            )
        if isinstance(status, int) and (
            status == 408 or 500 <= status <= 599
            or (200 <= status <= 299 and code in ("NON_JSON_RESPONSE", "INVALID_RESPONSE"))
        ):
            raise DhanTransientDataError(message)
        raise RuntimeError(message)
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


class QuoteRejection(ValueError):
    def __init__(self, reason: str, message: str, context: dict[str, str | float]):
        super().__init__(message)
        self.reason = reason
        self.context = context


def evaluate_spread_depth(
    side, *, bid=None, ask=None, spread_points=None, spread_bps=None,
    max_spread_bps=0.0, max_spread_points=0.0, depth_qty=None,
    min_depth_qty=0, quote_age_s=None, max_quote_age_s=MAX_QUOTE_AGE_SECONDS,
    depth_gating_active=False,
):
    if side is None:
        return "NO_SIGNAL"

    def valid_number(value):
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
        )

    if (
        not valid_number(bid) or bid <= 0
        or not valid_number(ask) or ask <= 0 or ask < bid
    ):
        return "REJECT_INVALID_BOOK"
    if (
        spread_points is not None
        and (not valid_number(spread_points) or spread_points < 0)
    ) or (
        spread_bps is not None
        and (not valid_number(spread_bps) or spread_bps < 0)
    ):
        return "REJECT_INVALID_BOOK"
    if (
        not valid_number(quote_age_s) or quote_age_s < 0
        or not valid_number(max_quote_age_s) or quote_age_s > max_quote_age_s
    ):
        return "REJECT_STALE_QUOTE"
    points = spread_points if valid_number(spread_points) else ask - bid
    bps = (
        spread_bps if valid_number(spread_bps)
        else (ask - bid) / ((ask + bid) / 2) * 10000
    )
    if (
        (valid_number(max_spread_bps) and max_spread_bps > 0 and bps > max_spread_bps)
        or (
            valid_number(max_spread_points)
            and max_spread_points > 0
            and points > max_spread_points
        )
    ):
        return "REJECT_SPREAD"
    if depth_gating_active and (
        not valid_number(depth_qty)
        or not valid_number(min_depth_qty)
        or min_depth_qty < 0
        or depth_qty < min_depth_qty
    ):
        return "REJECT_DEPTH"
    return "ALLOW"


def spread_depth_decision_for_quote_error(error):
    reason = getattr(error, "reason", "")
    if reason.startswith("LTT_"):
        return "REJECT_STALE_QUOTE"
    if reason.startswith("SPREAD_"):
        return "REJECT_SPREAD"
    if reason == "DEPTH_LIMIT" or "Insufficient displayed" in str(error):
        return "REJECT_DEPTH"
    if reason or "Invalid option market" in str(error) or "Invalid option quote" in str(error):
        return "REJECT_INVALID_BOOK"
    return None


def quote_rejection_context(
    item, security_id, side, now, trade_time=None, future_tolerance_seconds=0.0
):
    def displayed_price(book_side):
        depth = item.get("depth")
        if not isinstance(depth, dict) or book_side not in depth:
            return "NOT_OBSERVED"
        levels = depth[book_side]
        if not isinstance(levels, list):
            return "UNVERIFIED"
        try:
            for level in levels:
                available = float(level["quantity"])
                if not math.isfinite(available) or available < 0:
                    return "UNVERIFIED"
                if not available:
                    continue
                price = float(level["price"])
                return price if math.isfinite(price) and price > 0 else "UNVERIFIED"
        except (KeyError, TypeError, ValueError, OverflowError):
            return "UNVERIFIED"
        return "NOT_OBSERVED"

    bid, ask = displayed_price("buy"), displayed_price("sell")
    spread_points = spread_bps = "UNVERIFIED"
    if isinstance(bid, float) and isinstance(ask, float) and ask >= bid:
        spread_points = round(ask - bid, 6)
        spread_bps = round((ask - bid) / ((ask + bid) / 2) * 10000, 4)
    observed_ltt = "UNVERIFIED" if item.get("last_trade_time") else "MISSING"
    age = "UNVERIFIED"
    future_delta = "UNVERIFIED"
    if trade_time is not None:
        observed_ltt = trade_time.isoformat()
        age = round((now - trade_time).total_seconds(), 6)
        future_delta = max(0.0, -age)
    return {
        "security_id": str(security_id) if re.fullmatch(r"[0-9]{1,20}", str(security_id)) else "UNVERIFIED",
        "order_side": side if side is not None else "NOT_OBSERVED",
        "observed_ltt": observed_ltt,
        "local_time_ist": now.astimezone(IST).isoformat(),
        "ltt_age_seconds": age,
        "future_delta_seconds": future_delta,
        "min_ltt_age_seconds": 0,
        "max_ltt_age_seconds": MAX_QUOTE_AGE_SECONDS,
        "exit_future_tolerance_seconds": future_tolerance_seconds,
        "bid": bid,
        "ask": ask,
        "spread_points": spread_points,
        "spread_bps": spread_bps,
        "max_spread_bps": PAPER_LIVE_MAX_SPREAD_BPS,
        "max_spread_points": PAPER_LIVE_MAX_SPREAD_POINTS,
        "quote_age_s": age,
    }


def executable_quote(
    payload, security_id, quantity, now, side=None, details=None,
    *, protective_exit=False,
):
    if quantity <= 0:
        raise ValueError("Invalid option quantity")
    if side not in (None, "buy", "sell"):
        raise ValueError("Invalid order side")
    try:
        item = payload["data"]["NSE_FNO"][str(security_id)]
        if not isinstance(item, dict):
            raise TypeError("Invalid option quote")
    except (KeyError, TypeError) as error:
        raise ValueError("Invalid option quote or market depth") from error
    try:
        trade_time = datetime.strptime(
            item["last_trade_time"], "%d/%m/%Y %H:%M:%S"
        ).replace(tzinfo=IST)
    except (KeyError, TypeError, ValueError):
        reason = "LTT_INVALID" if item.get("last_trade_time") else "LTT_MISSING"
        raise QuoteRejection(
            reason, "Option last-trade timestamp is missing or invalid",
            quote_rejection_context(
                item,
                security_id,
                side,
                now,
                future_tolerance_seconds=(
                    PAPER_LIVE_EXIT_FUTURE_TOLERANCE_SECONDS
                    if protective_exit else 0.0
                ),
            ),
        ) from None
    age = (now - trade_time).total_seconds()
    future_delta = max(0.0, -age)
    future_tolerance = (
        PAPER_LIVE_EXIT_FUTURE_TOLERANCE_SECONDS if protective_exit else 0.0
    )
    if (
        (age < 0 and (not protective_exit or future_delta > future_tolerance))
        or age > MAX_QUOTE_AGE_SECONDS
    ):
        raise QuoteRejection(
            "LTT_FUTURE" if age < 0 else "LTT_STALE",
            "Option last-trade timestamp is stale or future-dated",
            quote_rejection_context(
                item, security_id, side, now, trade_time, future_tolerance
            ),
        )
    try:
        buys = item["depth"]["buy"]
        sells = item["depth"]["sell"]
    except (KeyError, TypeError) as error:
        raise ValueError("Invalid option quote or market depth") from error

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
    spread_bps = (best_ask - best_bid) / ((best_ask + best_bid) / 2) * 10000
    decision = evaluate_spread_depth(
        "ENTRY" if side == "buy" else None,
        bid=best_bid,
        ask=best_ask,
        spread_points=best_ask - best_bid,
        spread_bps=spread_bps,
        max_spread_bps=PAPER_LIVE_MAX_SPREAD_BPS,
        max_spread_points=PAPER_LIVE_MAX_SPREAD_POINTS,
        depth_qty=quantity,
        min_depth_qty=quantity,
        quote_age_s=age,
        max_quote_age_s=MAX_QUOTE_AGE_SECONDS,
        depth_gating_active=side == "buy",
    )
    if (
        decision == "REJECT_SPREAD" and side == "buy"
        and PAPER_LIVE_MAX_SPREAD_BPS and spread_bps > PAPER_LIVE_MAX_SPREAD_BPS
    ):
        raise QuoteRejection(
            "SPREAD_LIMIT",
            f"Option entry spread exceeds configured limit ({spread_bps:.1f} bps)",
            {
                **quote_rejection_context(item, security_id, side, now, trade_time),
                "spread_depth_decision": decision,
            },
        )
    if (
        decision == "REJECT_SPREAD" and side == "buy"
        and PAPER_LIVE_MAX_SPREAD_POINTS
    ):
        raise QuoteRejection(
            "SPREAD_POINTS_LIMIT", "Option entry spread exceeds configured point limit",
            {
                **quote_rejection_context(item, security_id, side, now, trade_time),
                "spread_depth_decision": decision,
            },
        )
    if details is not None:
        details.update({
            "observed_at": now.isoformat(), "best_bid": best_bid,
            "best_ask": best_ask, "spread_points": best_ask - best_bid,
            "spread_bps": spread_bps,
            "quote_age_s": age,
            "depth_qty": quantity if side == "buy" else None,
            "min_depth_qty": quantity if side == "buy" else None,
            "spread_depth_decision": decision,
            "last_trade_time": trade_time.isoformat(),
            "ltt_age_seconds": round(age, 6),
            "future_delta_seconds": round(future_delta, 6),
            "exit_future_tolerance_seconds": future_tolerance,
        })
    return bid, ask, trade_time


def select_option_strike(contracts, spot, side, itm_steps):
    """Walk available same-side strikes from ATM, preserving ATM tie ordering."""
    if side not in ("ce", "pe") or not isinstance(itm_steps, int) or itm_steps < 0:
        raise ValueError("Invalid option side or ITM steps")
    valid = {}
    for key, sides in contracts.items():
        strike = float(key)
        if not math.isfinite(strike) or strike <= 0:
            raise ValueError("Invalid option chain strike")
        contract = sides.get(side) if isinstance(sides, dict) else None
        if isinstance(contract, dict) and contract.get("security_id") not in (None, "", 0, "0"):
            valid[key] = strike
    if not valid:
        raise ValueError("No available contracts for the requested option side")
    atm = min(valid, key=lambda key: abs(valid[key] - spot))
    strikes = sorted(valid, key=valid.get)
    offset = -itm_steps if side == "ce" else itm_steps
    selected = strikes[max(0, min(len(strikes) - 1, strikes.index(atm) + offset))]
    if itm_steps and not (
        valid[selected] < spot if side == "ce" else valid[selected] > spot
    ):
        raise ValueError("No ITM strike available in the requested direction")
    return selected


def signal_side(indicators):
    """Map indicator values to the existing CE/PE state conditions."""
    if indicators is None:
        return None
    close, ema, rsi, vwap = (
        indicators["close"], indicators["ema_9"], indicators["rsi"], indicators["vwap"]
    )
    trend_up = not PAPER_LIVE_REQUIRE_TREND_ALIGNMENT or (close > ema and close > vwap)
    trend_down = not PAPER_LIVE_REQUIRE_TREND_ALIGNMENT or (close < ema and close < vwap)
    if trend_up and rsi > RSI_OVERBOUGHT:
        return "ce"
    if trend_down and rsi < RSI_OVERSOLD:
        return "pe"
    return None


def previous_bar_breakout_confirmed(side, indicators, previous_candle):
    if side not in {"ce", "pe"} or not isinstance(previous_candle, dict):
        return False
    try:
        close = float(indicators["close"])
        previous_high = float(previous_candle.get("High", previous_candle.get("high")))
        previous_low = float(previous_candle.get("Low", previous_candle.get("low")))
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    if not all(math.isfinite(value) for value in (close, previous_high, previous_low)):
        return False
    if previous_low > previous_high:
        return False
    return close > previous_high if side == "ce" else close < previous_low


def _is_banknifty_symbol(symbol):
    normalized = re.sub(r"[^A-Z0-9]", "", str(symbol).upper())
    return normalized in {"BANKNIFTY", "NIFTYBANK"}


def latest_atr(frame, period=14):
    """Average true range of completed futures candles; None when unavailable."""
    if len(frame) < period + 1:
        return None
    previous_close = frame["Close"].shift(1)
    true_range = pd.concat(
        [
            frame["High"] - frame["Low"],
            (frame["High"] - previous_close).abs(),
            (frame["Low"] - previous_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    value = true_range.iloc[1:].rolling(period).mean().iloc[-1]
    if not math.isfinite(value) or value <= 0:
        return None
    return float(value)


def blended_tranche_average(tranches):
    weighted = Decimal("0")
    quantity = 0
    for tranche in tranches:
        leg_qty = int(tranche.get("qty", 0))
        leg_price = Decimal(str(tranche.get("entry_price", "0")))
        if leg_qty <= 0 or leg_price <= 0:
            raise ValueError("Invalid pyramid tranche")
        weighted += leg_qty * leg_price
        quantity += leg_qty
    if quantity <= 0:
        raise ValueError("Pyramid position has no quantity")
    return weighted / quantity


def pyramid_fee_cushion(entry_price, bid, quantity):
    """Estimated two-order cushion for a prospective scale-in; never broker-confirmed."""
    if quantity <= 0:
        return Decimal("Infinity")
    return Decimal("40") / quantity + Decimal("0.0015") * max(
        Decimal(str(entry_price)), Decimal(str(bid))
    )


def pyramid_profit_eligible(tranches, bid, minimum_points):
    try:
        average = blended_tranche_average(tranches)
    except (KeyError, TypeError, ValueError):
        return False, Decimal("0"), Decimal("0")
    bid_value = Decimal(str(bid))
    gain = bid_value - average
    cushion = pyramid_fee_cushion(average, bid_value, sum(
        int(tranche.get("qty", 0)) for tranche in tranches
    ))
    return gain >= cushion + Decimal(str(minimum_points)), gain, cushion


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
                 entry_deadline=None, index_security_id=None):
        self.client = client
        self._api_circuit_breaker = TransportBreaker()
        self._vix_security_id = None
        self._entry_in_progress = False
        self._vix_observer = VixObserver(
            self._fetch_vix_quote,
            enabled=VIX_OBSERVER_ENABLED,
            poll_interval_seconds=VIX_POLL_INTERVAL_SECONDS,
            stale_after_seconds=VIX_STALE_AFTER_SECONDS,
            should_poll=lambda: (
                self.position is None and not self._entry_in_progress
            ),
        )
        self._pcr_observer = PcrObserver(
            self._fetch_pcr_chain,
            INDEX_SYMBOL,
            enabled=PCR_OBSERVER_ENABLED,
            poll_interval_seconds=PCR_POLL_INTERVAL_SECONDS,
            stale_after_seconds=PCR_STALE_AFTER_SECONDS,
            should_poll=lambda: (
                self.position is None and not self._entry_in_progress
            ),
        )
        self._regime_guard = MarketRegimeGuard(
            vix_filter_enabled=VIX_FILTER_ENABLED,
            regime_filter_enabled=REGIME_FILTER_ENABLED,
            vix_min=VIX_MIN_THRESHOLD,
            vix_normal_max=VIX_NORMAL_MAX,
            vix_elevated_max=VIX_ELEVATED_MAX,
            vix_max=VIX_MAX_THRESHOLD,
            max_intraday_spike_pct=VIX_MAX_INTRADAY_SPIKE_PCT,
            stale_after_seconds=VIX_STALE_AFTER_SECONDS,
        )
        self._request_times = {}
        self._quote_rejection_logs = {}
        self._data_auth_rejected = False
        self._data_auth_notice = False
        self._quote_retry_after = 0.0
        self._quote_backoff_seconds = 2.0
        self._quote_deferred_log_at = float("-inf")
        self._quote_deferred_suppressed = 0
        self._expiries = None
        self.master = master
        self.future = future
        self.index_security_id = str(
            index_security_id if index_security_id is not None
            else INDEX_SECURITY_ID
        )
        self.report_path = report_path
        self.report = resume_report if resume_report is not None else {
            "mode": "PAPER_LIVE_DATA",
            "index_symbol": INDEX_SYMBOL,
            "index_security_id": self.index_security_id,
            "index_exchange_segment": INDEX_EXCHANGE_SEGMENT,
            "started_at": datetime.now(IST).isoformat(),
            "futures_security_id": future,
            "live_orders_enabled": False,
            "unverified_live_items": {
                "mfe": "NOT_OBSERVED",
                "mae": "NOT_OBSERVED",
                "tick_level_fill_slippage": "NOT_OBSERVED",
                "broker_fees": "UNVERIFIED",
            },
            "fill_model": "buy asks and sell bids using displayed depth and quantity",
            "limitations": [
                "Simulated fills are not guaranteed executions.",
                "Quote depth update time is unavailable; last trade time is checked instead.",
                "Brokerage, taxes and additional slippage are not modeled; net P&L is unknown.",
            ],
            "closed_trades": [],
            "open_position": None,
            "market_regime": {},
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
        if self.position is not None:
            complete = all(key in self.position for key in (
                "quantity", "lot_size", "entry_time", "entry_price"
            ))
            tranches = self.position.get("tranches")
            if "tranches" in self.position and (
                not isinstance(tranches, list) or not tranches
            ):
                raise ValueError("Invalid saved paper tranche state")
            if tranches is None and complete:
                tranches = [{
                    "leg_index": 0,
                    "entry_price": self.position["entry_price"],
                    "qty": self.position["quantity"],
                    "lot_size": self.position["lot_size"],
                    "entry_ts": self.position["entry_time"],
                    "order_id": "PAPER_NOT_OBSERVED",
                    "state": "BASE_OPEN",
                    "scale_in_slippage": "NOT_OBSERVED",
                }]
            if complete:
                self.position["tranches"] = tranches
                self.position.setdefault("state", "SCALED_OPEN" if len(tranches) > 1 else "BASE_OPEN")
                self.position.setdefault("_pyramid_lock", False)
            if "step_trail" not in self.position:
                legacy_peak = self.position.pop("trailing_peak_price", None)
                legacy_stop = self.position.pop("trailing_stop_price", None)
                self.position.pop("trailing_step_count", None)
                if legacy_peak is not None or legacy_stop is not None:
                    self.position["step_trail"] = {
                        "peak_bid": legacy_peak,
                        "stop_price": legacy_stop,
                    }
            if "step_trail" in self.position:
                trail = self.position["step_trail"]
            else:
                trail = None
        else:
            trail = None
        self.report.setdefault("market_regime", {})
        if trail is not None:
            if not isinstance(trail, dict) or not {"peak_bid", "stop_price"} <= trail.keys():
                raise ValueError("Invalid saved paper step-trail state")
            for value in (trail["peak_bid"], trail["stop_price"]):
                if value is not None and (
                    isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value <= 0
                ):
                    raise ValueError("Invalid saved paper step-trail price")
            if trail["stop_price"] is not None and (
                trail["peak_bid"] is None or trail["stop_price"] > trail["peak_bid"]
            ):
                raise ValueError("Saved paper step-trail stop exceeds its observed peak")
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

    def start_vix_observer(self):
        if not VIX_OBSERVER_ENABLED:
            return
        try:
            self._vix_security_id = resolve_india_vix_security_id(self.master)
        except (RuntimeError, ValueError) as error:
            self._vix_observer.mark_error(error)
            return
        self._vix_observer.start()

    def stop_vix_observer(self):
        self._vix_observer.stop()

    def start_pcr_observer(self):
        self._pcr_observer.start()

    def stop_pcr_observer(self):
        self._pcr_observer.stop()

    def _fetch_pcr_chain(self):
        source_http = self.client.dhan_http
        client_id = source_http.client_id
        access_token = source_http.access_token
        context = DhanContext(client_id, access_token)
        observer_client = dhanhq(context)
        observer_client.dhan_http.session.close()
        observer_http = PaperMarketDataHTTP(client_id, access_token)
        observer_client.dhan_http = observer_http
        try:
            expiry_response = response_data(observer_client.expiry_list(
                int(self.index_security_id), INDEX_EXCHANGE_SEGMENT,
            ))
            expiries = expiry_response.get("data")
            if not isinstance(expiries, list):
                raise ValueError("Invalid PCR observer expiry response")
            today = datetime.now(IST).date()
            expiry = (
                select_banknifty_monthly_expiry(expiries, today)
                if _is_banknifty_symbol(INDEX_SYMBOL)
                else select_active_expiry(expiries, today)
            )
            if not expiry:
                raise ValueError("No active expiry for PCR observer")
            chain_response = response_data(observer_client.option_chain(
                int(self.index_security_id), INDEX_EXCHANGE_SEGMENT, expiry,
            ))
            chain = chain_response.get("data")
            if not isinstance(chain, dict):
                raise ValueError("Invalid PCR observer option chain")
            return chain
        finally:
            observer_http.session.close()

    def _fetch_vix_quote(self):
        source_http = self.client.dhan_http
        client_id = source_http.client_id
        access_token = source_http.access_token
        context = DhanContext(client_id, access_token)
        observer_client = dhanhq(context)
        observer_client.dhan_http.session.close()
        observer_http = PaperMarketDataHTTP(client_id, access_token)
        observer_client.dhan_http = observer_http
        try:
            payload = response_data(observer_client.quote_data({
                "IDX_I": [int(self._vix_security_id)],
            }))
            return extract_vix_quote(payload, self._vix_security_id)
        finally:
            observer_http.session.close()

    def record_regime_evaluation(self, side, structure, is_expiry_day=None):
        telemetry = self._regime_guard.evaluate(
            self._vix_observer.snapshot(),
            structure,
            is_expiry_day=is_expiry_day,
        )
        telemetry["side"] = side.upper() if isinstance(side, str) else None
        telemetry.update(evaluate_pcr(
            self._pcr_observer.snapshot(), side, enabled=PCR_FILTER_ENABLED,
            strict_unavailable=PCR_FAIL_CLOSED_ON_UNAVAILABLE,
            stale_after_seconds=PCR_STALE_AFTER_SECONDS,
        ))
        telemetry["spread_depth_decision"] = (
            "NO_SIGNAL" if side is None else "AWAITING_ENTRY_QUOTE"
        )
        self.report["market_regime"] = telemetry
        logger.info(
            "PAPER_REGIME_EVAL %s",
            json.dumps(telemetry, separators=(",", ":"), allow_nan=False),
        )
        self.persist()
        return telemetry

    def record_spread_depth_decision(
        self, regime, decision, *, quote_details=None, rejection=None,
    ):
        regime["spread_depth_decision"] = decision
        if quote_details:
            for key in ("spread_points", "spread_bps", "quote_age_s", "depth_qty"):
                if key in quote_details:
                    regime[key] = quote_details[key]
        if rejection:
            regime["quote_rejection"] = rejection
        self.report["market_regime"] = regime
        logger.info(
            "PAPER_REGIME_EVAL %s",
            json.dumps(regime, separators=(",", ":"), allow_nan=False),
        )
        self.persist()

    def pcr_blocks_new_entry(self, regime, side, now):
        decision = regime.get("pcr_decision", "")
        if not isinstance(decision, str) or not decision.startswith("BLOCK_PCR_"):
            return False
        self.entry_skip_notice(
            ("pcr_filter", decision, now.date()),
            f"PAPER_ENTRY_SKIPPED reason={decision} side={side.upper()}",
        )
        return True

    def _defer_exit_quote(self, rate_limited):
        now = time.monotonic()
        delay = self._quote_backoff_seconds if rate_limited else 1.0
        if rate_limited:
            self._quote_backoff_seconds = min(8.0, delay * 2)
        self._quote_retry_after = max(self._quote_retry_after, now + delay)
        if now - self._quote_deferred_log_at < QUOTE_REJECTION_LOG_INTERVAL_SECONDS:
            self._quote_deferred_suppressed += 1
            return
        logger.warning(
            "PAPER_EXIT_QUOTE_DEFERRED reason=%s retry_after_seconds=%.1f "
            "suppressed_repeats=%d",
            "RATE_LIMIT" if rate_limited else "TRANSIENT_ERROR",
            delay,
            self._quote_deferred_suppressed,
        )
        self._quote_deferred_log_at = now
        self._quote_deferred_suppressed = 0

    def next_exit_poll_delay(self):
        now = time.monotonic()
        next_allowed = self._request_times.get("quote", now - 1.1) + 1.1
        due = max(next_allowed, self._quote_retry_after)
        return max(0.05, min(1.0, due - now))

    def request_data(self, kind, method, *args, protective_exit=False, **kwargs):
        intervals = {"data": 0.25, "chain": 3.1, "quote": 1.1}
        kinds = ("data", "chain") if kind == "chain" else (kind,)
        if protective_exit:
            if kind != "quote":
                raise ValueError("Protective exit requests must use quote data")
            if time.monotonic() < self._quote_retry_after:
                raise QuoteRetryDeferred("Protective quote retry is in backoff")
        if kind != "quote" and not self._api_circuit_breaker.allow_request():
            retry_after = max(0.0, self._api_circuit_breaker.retry_at - time.monotonic())
            raise CircuitOpenError(
                f"{INDEX_SYMBOL} data circuit OPEN; retry in {retry_after:.1f}s"
            )
        if kind != "quote" and self._api_circuit_breaker.state == "HALF_OPEN":
            reset_complete = False
            try:
                self.client.dhan_http.session.reset()
                reset_complete = True
            finally:
                if not reset_complete:
                    self._api_circuit_breaker.record_failure()

        attempts = 1 if protective_exit else 3
        attempt = 0
        auth_recovered = False
        if self._data_auth_rejected or token_rejected(self.client.dhan_http.access_token):
            try:
                self.recover_data_auth()
            except AuthError as error:
                self.pause_data_auth(error)
            auth_recovered = True
        while True:
            now = time.monotonic()
            wait = max(
                (self._request_times.get(key, float("-inf")) + intervals[key] - now)
                for key in kinds
            )
            if wait > 0:
                time.sleep(wait)
            now = time.monotonic()
            for key in kinds:
                self._request_times[key] = now
            try:
                result = response_data(method(*args, **kwargs))
                if kind != "quote":
                    self._api_circuit_breaker.record_success()
                if protective_exit:
                    self._quote_retry_after = 0.0
                    self._quote_backoff_seconds = 2.0
                return result
            except DhanDataAuthError as error:
                self._data_auth_rejected = True
                reject_access_token(self.client.dhan_http.access_token)
                if auth_recovered:
                    self.pause_data_auth(error)
                auth_recovered = True
                try:
                    self.recover_data_auth()
                except AuthError as recovery_error:
                    self.pause_data_auth(recovery_error)
            except DhanRateLimitError as error:
                if protective_exit:
                    self._defer_exit_quote(rate_limited=True)
                    raise QuoteRetryDeferred(
                        "Protective quote deferred after Dhan rate limit"
                    ) from error
                if attempt == attempts - 1:
                    if kind != "quote":
                        self._api_circuit_breaker.record_failure()
                    raise type(error)(f"{kind} request: {error}") from error
                delay = 2 ** (attempt + 1)
                print(f"{kind} request: {error}; retrying in {delay} seconds", flush=True)
                time.sleep(delay)
                attempt += 1
            except DhanTransientDataError as error:
                if protective_exit:
                    self._defer_exit_quote(rate_limited=False)
                    raise QuoteRetryDeferred(
                        "Protective quote deferred after transient data error"
                    ) from error
                if kind != "quote" and str(error) == "Dhan transport unavailable after 3 attempts":
                    self._api_circuit_breaker.record_failure()
                    raise type(error)(f"{kind} request: {error}") from error
                if attempt == attempts - 1:
                    if kind != "quote":
                        self._api_circuit_breaker.record_failure()
                    raise type(error)(f"{kind} request: {error}") from error
                delay = 2 ** (attempt + 1)
                print(f"{kind} request: {error}; retrying in {delay} seconds", flush=True)
                time.sleep(delay)
                attempt += 1
            except (requests.RequestException, IncompleteRead, ProtocolError,
                    ConnectionResetError, TimeoutError, Urllib3TimeoutError):
                if kind != "quote":
                    self._api_circuit_breaker.record_failure()
                raise
            except (ValueError, KeyError, TypeError):
                if kind != "quote":
                    self._api_circuit_breaker.record_non_transient_failure()
                raise
            except RuntimeError as error:
                if kind != "quote":
                    self._api_circuit_breaker.record_non_transient_failure()
                raise RuntimeError(f"{kind} request: {error}") from error

    def recover_data_auth(self):
        previous = self.client.dhan_http
        credentials = recover_access_token(
            previous.client_id, interactive=False, rejected_token=previous.access_token,
        )
        if credentials.access_token == previous.access_token:
            raise ExpiredTokenError(AUTO_LOGIN_PAUSE_MESSAGE)
        self.client.dhan_http = PaperMarketDataHTTP(
            credentials.client_id, credentials.access_token,
        )
        previous.session.close()
        self._data_auth_rejected = False
        self._data_auth_notice = False
        print("Market-data token rejected; retrying with updated credentials", flush=True)

    def pause_data_auth(self, error):
        self._api_circuit_breaker.record_failure()
        if not self._data_auth_notice:
            print(AUTO_LOGIN_PAUSE_MESSAGE, flush=True)
            self._data_auth_notice = True
        raise DhanDataAuthError(AUTO_LOGIN_PAUSE_MESSAGE) from error

    def log_quote_rejection(self, error, option_side=None, strike=None, selection=None):
        key = (error.context["security_id"], error.context["order_side"], error.reason)
        now = time.monotonic()
        previous, suppressed = self._quote_rejection_logs.get(key, (float("-inf"), 0))
        if now - previous < QUOTE_REJECTION_LOG_INTERVAL_SECONDS:
            self._quote_rejection_logs[key] = (previous, suppressed + 1)
            return
        context = {
            "reason": error.reason, **error.context,
            "option_side": option_side if option_side in ("CE", "PE") else "NOT_OBSERVED",
            "strike": (
                strike if isinstance(strike, (int, float)) and math.isfinite(strike)
                and strike > 0 else "NOT_OBSERVED"
            ),
            "suppressed_repeats": suppressed,
            **(selection or {}),
        }
        logger.warning(
            "PAPER_QUOTE_REJECTED %s",
            json.dumps(context, separators=(",", ":"), allow_nan=False),
        )
        self._quote_rejection_logs[key] = (now, 0)

    def quote(
        self, security_id, quantity, side, details=None, *,
        option_side=None, strike=None, protective_exit=False,
        selection=None,
    ):
        data = self.request_data(
            "quote",
            self.client.quote_data,
            {"NSE_FNO": [int(security_id)]},
            protective_exit=protective_exit,
        )
        try:
            return executable_quote(
                data,
                security_id,
                quantity,
                datetime.now(IST),
                side,
                details,
                protective_exit=protective_exit,
            )
        except QuoteRejection as error:
            self.log_quote_rejection(error, option_side, strike, selection)
            raise

    def effective_entry_windows(self, now):
        earliest = PAPER_LIVE_ENTRY_START_TIME or clock_time.min
        latest = min(
            PAPER_LIVE_ENTRY_END_TIME or clock_time.max,
            trading_deadline(now, TRADING_END_TIME).time(),
        )
        return tuple(
            (max(start, earliest), min(end, latest))
            for start, end in PAPER_LIVE_TRADING_WINDOWS
            if max(start, earliest) < min(end, latest)
        )

    def entry_window_open(self, now):
        current = now.astimezone(IST).time()
        return any(start <= current < end for start, end in self.effective_entry_windows(now))

    def entry_pause_notice(self, now):
        current = now.astimezone(IST)
        if self.entry_window_open(now):
            return
        effective = self.effective_entry_windows(now)
        next_start = next(
            (start for start, _ in effective if start > current.time()), None
        )
        windows = ",".join(format_trading_window(window) for window in effective) or "(none)"
        resume = (
            f"next window opens {next_start.isoformat(timespec='minutes')}"
            if next_start is not None else "no further window today"
        )
        self.guard_notice(
            ("entry_window", current.date(), next_start),
            f"Entries paused outside entry windows {windows} IST at "
            f"{current.isoformat(timespec='minutes')}; {resume}. Open positions keep exiting normally.",
        )

    def guard_notice(self, key, message):
        notices = self.__dict__.setdefault("_guard_notices", set())
        if key not in notices:
            notices.add(key)
            logger.info("PAPER_GUARD_NOTICE %s", message)
            print(message, flush=True)

    def banknifty_trailing_enabled(self):
        symbol = self.report.get("index_symbol", INDEX_SYMBOL)
        return (
            PAPER_LIVE_STEP_TRAIL_ENABLED
            and _is_banknifty_symbol(symbol)
        )

    def log_step_trail(
        self, position, reason, bid, now, exit_price=None, threshold_points=None
    ):
        trail = position["step_trail"]
        entry = Decimal(str(position["entry_price"]))
        peak = trail["peak_bid"]
        stop = trail["stop_price"]
        logger.info(
            "PAPER_STEP_TRAIL %s",
            json.dumps({
                "reason": reason,
                "timestamp": now.astimezone(IST).isoformat(),
                "index_symbol": self.report.get("index_symbol", INDEX_SYMBOL),
                "security_id": str(position["security_id"]),
                "side": position.get("side", "NOT_OBSERVED"),
                "strike": position.get("strike", "NOT_OBSERVED"),
                "quantity": position.get("quantity", "NOT_OBSERVED"),
                "lot_size": position.get("lot_size", "NOT_OBSERVED"),
                "lots": position.get("lots", "NOT_OBSERVED"),
                "entry_price": float(entry),
                "peak_bid": peak,
                "peak_points": (
                    float(Decimal(str(peak)) - entry) if peak is not None else None
                ),
                "trigger_bid": bid,
                "threshold_points": threshold_points,
                "trailed_stop_price": stop,
                "trailed_stop_points": (
                    float(Decimal(str(stop)) - entry) if stop is not None else None
                ),
                "exit_price": exit_price,
                "exit_points": (
                    float(Decimal(str(exit_price)) - entry)
                    if exit_price is not None else None
                ),
                "points": float(Decimal(str(bid)) - entry),
            }, separators=(",", ":"), allow_nan=False),
        )

    def update_step_trail(self, bid, now):
        if not self.banknifty_trailing_enabled():
            return
        position = self.position
        trail = position.setdefault("step_trail", {"peak_bid": None, "stop_price": None})
        previous_peak = trail["peak_bid"]
        peak = bid if previous_peak is None else max(previous_peak, bid)
        trail["peak_bid"] = peak
        entry = Decimal(str(position["entry_price"]))
        activation = Decimal(str(PAPER_LIVE_TRAILING_ACTIVATION_POINTS))
        step = Decimal(str(PAPER_LIVE_TRAILING_STEP_POINTS))
        gain = Decimal(str(peak)) - entry
        events = []
        current_stop = trail["stop_price"]
        if gain >= activation:
            previous_stop = (
                Decimal(str(current_stop))
                if current_stop is not None
                else Decimal(str(position["stop_loss"]))
            )
            next_stop = max(previous_stop, Decimal(str(peak)) - step)
            if next_stop > previous_stop:
                reason = "TRAIL_ARMED" if current_stop is None else "TRAIL_STEPPED"
                current_stop = next_stop
                trail["stop_price"] = float(current_stop)
                position["stop_loss"] = float(current_stop)
                events.append((reason, gain))
        if peak != previous_peak or events:
            self.persist()
        for reason, threshold in events:
            self.log_step_trail(
                position, reason, bid, now, threshold_points=float(threshold)
            )

    def balance_blocks_entry(self):
        if balance_allows_index(INDEX_SYMBOL, 0, PAPER_LIVE_MIN_BALANCE_ALL_INDEXES):
            return False
        now = time.monotonic()
        checked_at = getattr(self, "_balance_checked_at", float("-inf"))
        if now - checked_at >= 300:
            self._balance_checked_at = now
            try:
                funds = self.request_data("data", self.client.get_fund_limits)
                raw = funds.get("availabelBalance", funds.get("availableBalance"))
                self._balance = None if isinstance(raw, bool) else float(raw)
                if self._balance is not None and not math.isfinite(self._balance):
                    self._balance = None
            except (RuntimeError, ValueError, TypeError, KeyError, requests.RequestException):
                self._balance = None
        balance = getattr(self, "_balance", None)
        if balance_allows_index(INDEX_SYMBOL, balance, PAPER_LIVE_MIN_BALANCE_ALL_INDEXES):
            return False
        self.entry_skip_notice(
            ("balance_guard", datetime.now(IST).date()),
            "PAPER_ENTRY_SKIPPED reason=BALANCE_BELOW_MIN_NIFTY_ONLY "
            f"index_symbol={INDEX_SYMBOL} balance={balance} "
            f"minimum={PAPER_LIVE_MIN_BALANCE_ALL_INDEXES}",
        )
        return True

    def loss_limit_reached(self):
        if not PAPER_LIVE_MAX_CONSECUTIVE_LOSSES:
            return False
        streak = 0
        for trade in reversed(self.report["closed_trades"]):
            pnl = trade["gross_pnl"]
            if not isinstance(pnl, (int, float)) or not math.isfinite(pnl):
                raise ValueError("Invalid gross P&L in paper trade history")
            if pnl >= 0:
                break
            streak += 1
            if streak >= PAPER_LIVE_MAX_CONSECUTIVE_LOSSES:
                return True
        return False

    def loss_cooldown_status(self, now):
        if not PAPER_LIVE_LOSS_COOLDOWN_SECONDS:
            return None
        for trade in reversed(self.report["closed_trades"]):
            pnl = trade["gross_pnl"]
            if not isinstance(pnl, (int, float)) or not math.isfinite(pnl):
                raise ValueError("Invalid gross P&L in paper trade history")
            if pnl < 0:
                exited = datetime.fromisoformat(trade["exit_time"])
                if exited.tzinfo is None or exited > now:
                    raise ValueError("Invalid loss exit time in paper trade history")
                remaining = PAPER_LIVE_LOSS_COOLDOWN_SECONDS - (now - exited).total_seconds()
                return exited, max(0.0, remaining)
        return None

    def loss_cooling_down(self, now):
        status = self.loss_cooldown_status(now)
        return status is not None and status[1] > 0

    def entry_skip_notice(self, key, message):
        notices = self.__dict__.setdefault("_entry_skip_notices", set())
        if key not in notices:
            notices.add(key)
            logger.info(message)

    def loss_cooldown_blocks_entry(self, now):
        status = self.loss_cooldown_status(now)
        if status is None or status[1] <= 0:
            return False
        exited, remaining = status
        self.entry_skip_notice(
            ("loss_cooldown", exited.isoformat()),
            "PAPER_ENTRY_SKIPPED reason=LOSS_COOLDOWN_ACTIVE "
            f"remaining_seconds={math.ceil(remaining)} protective_exits=active",
        )
        return True

    def weekly_entry_cutoff_blocks_entry(self, now):
        if not weekly_option_entry_cutoff_active(INDEX_SYMBOL, now):
            return False
        index_symbol = str(self.report.get("index_symbol", INDEX_SYMBOL))
        self.entry_skip_notice(
            ("weekly_entry_cutoff", index_symbol, now.date()),
            "PAPER_ENTRY_SKIPPED reason=WEEKLY_ENTRY_CUTOFF_1100_IST "
            f"index_symbol={index_symbol} "
            f"cutoff_ist={PAPER_LIVE_WEEKLY_ENTRY_CUTOFF_IST.isoformat(timespec='minutes')} "
            f"local_time_ist={now.astimezone(IST).time().isoformat(timespec='seconds')}",
        )
        return True

    def contract_cooling_down(self, security_id, now):
        if not PAPER_LIVE_STOP_COOLDOWN_SECONDS:
            return False
        for trade in reversed(self.report["closed_trades"]):
            if str(trade["security_id"]) == security_id and trade["exit_reason"] == "STOP_LOSS":
                stopped = datetime.fromisoformat(trade["exit_time"])
                if stopped.tzinfo is None or stopped > now:
                    raise ValueError("Invalid stop-loss exit time in paper trade history")
                return (now - stopped).total_seconds() < PAPER_LIVE_STOP_COOLDOWN_SECONDS
        return False

    def maybe_enter(
        self, indicators, now, previous_indicators=None, atr=None, previous_candle=None,
        regime_metrics=None,
    ):
        if self.position or self.report["realized_gross_pnl"] <= -MAX_DAILY_LOSS:
            return
        entry_check_now = datetime.now(IST)
        if self.entry_deadline is not None and entry_check_now >= self.entry_deadline:
            return
        if self.weekly_entry_cutoff_blocks_entry(entry_check_now):
            return
        # Gate before any expiry/option-chain/quote request so blocked periods spend no API budget.
        if not self.entry_window_open(entry_check_now):
            self.entry_pause_notice(entry_check_now)
            return
        if self.balance_blocks_entry():
            return
        if self.loss_cooldown_blocks_entry(entry_check_now):
            return
        if self.loss_limit_reached():
            return
        side = signal_side(indicators)
        regime = self.record_regime_evaluation(side, regime_metrics)
        logger.info(
            "PAPER_SIGNAL_EVAL side=%s previous_side=%s rsi=%.2f close=%.2f ema_9=%.2f vwap=%.2f",
            side, signal_side(previous_indicators) if previous_indicators else None,
            indicators["rsi"], indicators["close"], indicators["ema_9"], indicators["vwap"],
        )
        if side is None:
            return
        if regime["regime_decision"].startswith("BLOCK:"):
            reason = regime["regime_decision"].split(":", 1)[1]
            self.entry_skip_notice(
                ("market_regime", reason, entry_check_now.date()),
                f"PAPER_ENTRY_SKIPPED reason={reason} side={side.upper()}",
            )
            return
        if self.pcr_blocks_new_entry(regime, side, entry_check_now):
            return
        if PAPER_LIVE_MIN_TREND_SEPARATION_BPS and (
            trend_separation_bps(indicators) < PAPER_LIVE_MIN_TREND_SEPARATION_BPS
        ):
            self.entry_skip_notice(
                ("chop_filter", side, entry_check_now.isoformat()),
                "PAPER_ENTRY_SKIPPED reason=CHOP_EMA_VWAP_TOO_CLOSE "
                f"side={side.upper()} separation_bps={trend_separation_bps(indicators):.2f} "
                f"minimum={PAPER_LIVE_MIN_TREND_SEPARATION_BPS}",
            )
            return
        if PAPER_LIVE_PREVIOUS_BAR_BREAKOUT and not previous_bar_breakout_confirmed(
            side, indicators, previous_candle
        ):
            self.entry_skip_notice(
                ("previous_bar_breakout", side, entry_check_now.isoformat()),
                "PAPER_ENTRY_SKIPPED reason=PREVIOUS_BAR_BREAKOUT_NOT_CONFIRMED "
                f"side={side.upper()}",
            )
            return
        if (PAPER_LIVE_REQUIRE_SIGNAL_TRANSITION
                and signal_side(previous_indicators) == side):
            return
        entry_setup = "RSI"
        if PAPER_LIVE_REQUIRE_TREND_ALIGNMENT:
            entry_setup += "+EMA9_VWAP"
        if PAPER_LIVE_PREVIOUS_BAR_BREAKOUT:
            entry_setup += "+PREVIOUS_BAR_BREAKOUT"
        stop_points, target_points = STOP_LOSS_POINTS, TARGET_POINTS
        if PAPER_LIVE_ATR_STOP_MULTIPLIER:
            if atr is None:
                print("Entry skipped: ATR unavailable for volatility-scaled stops", flush=True)
                return
            stop_points = PAPER_LIVE_ATR_STOP_MULTIPLIER * atr
            target_points = PAPER_LIVE_ATR_TARGET_MULTIPLIER * atr
        if self._expiries is None:
            if not self.index_security_id:
                raise RuntimeError("BANKNIFTY index ID was not resolved from instrument master")
            expiries = self.request_data(
                "data", self.client.expiry_list, int(self.index_security_id),
                INDEX_EXCHANGE_SEGMENT
            ).get("data")
            if not isinstance(expiries, list):
                raise ValueError("Invalid option expiry response")
            self._expiries = expiries
        expiries = self._expiries
        expiry = (
            select_banknifty_monthly_expiry(expiries, now.date())
            if _is_banknifty_symbol(INDEX_SYMBOL)
            else select_active_expiry(expiries, now.date())
        )
        expiry_context = option_expiry_context(expiry, now.date())
        is_expiry_day = expiry_context["is_expiry_day"]
        if PAPER_LIVE_SKIP_EXPIRY_DAY and is_expiry_day is True:
            self.guard_notice(
                ("skip_expiry", now.date()),
                f"Entries paused: active expiry {expiry} is today "
                "(PAPER_LIVE_SKIP_EXPIRY_DAY=true)",
            )
            return
        regime = self.record_regime_evaluation(
            side, regime_metrics, is_expiry_day=is_expiry_day
        )
        if regime["regime_decision"].startswith("BLOCK:"):
            reason = regime["regime_decision"].split(":", 1)[1]
            self.entry_skip_notice(
                ("market_regime", reason, entry_check_now.date()),
                f"PAPER_ENTRY_SKIPPED reason={reason} side={side.upper()}",
            )
            return
        if self.pcr_blocks_new_entry(regime, side, entry_check_now):
            return
        chain = self.request_data(
            "chain", self.client.option_chain, int(self.index_security_id),
            INDEX_EXCHANGE_SEGMENT, expiry
        ).get("data")
        if not isinstance(chain, dict) or not chain.get("oc"):
            raise ValueError("Invalid option chain")
        spot = float(chain["last_price"])
        if not math.isfinite(spot) or spot <= 0:
            raise ValueError("Invalid index price in option chain")
        itm_steps = (
            PAPER_LIVE_EXPIRY_ITM_STEPS
            if is_expiry_day is True and PAPER_LIVE_EXPIRY_ITM_STEPS
            else PAPER_LIVE_ITM_STEPS
        )
        expiry_cycle = (
            "monthly_only" if _is_banknifty_symbol(INDEX_SYMBOL)
            else "weekly_and_monthly"
        )
        selection = {
            "itm_steps": itm_steps,
            "spot_reference": spot,
        }
        try:
            strike = select_option_strike(chain["oc"], spot, side, itm_steps)
        except ValueError as error:
            logger.warning(
                "PAPER_OPTION_REJECTED %s",
                json.dumps({
                    **selection, "option_side": side.upper(), "expiry": expiry,
                    "reason": str(error), "security_id": "NOT_OBSERVED",
                    "strike": "NOT_OBSERVED",
                }, separators=(",", ":"), allow_nan=False),
            )
            return
        contract = chain["oc"][strike][side]
        if not isinstance(contract, dict) or contract.get("security_id") is None:
            raise ValueError("Selected option contract has no security ID")
        security_id = str(contract["security_id"])
        if PAPER_LIVE_STOP_COOLDOWN_SECONDS and self.contract_cooling_down(security_id, datetime.now(IST)):
            return
        metadata = option_contract_metadata(
            self.master,
            security_id,
            INDEX_SYMBOL,
            expiry=expiry,
            strike=float(strike),
            option_type=side,
        )
        logger.info(
            "PAPER_OPTION_SELECTED %s",
            json.dumps({
                **selection, "strike": float(strike), "security_id": security_id,
                "option_side": side.upper(), "expiry": expiry,
                **expiry_context, "expiry_cycle": expiry_cycle,
            }, separators=(",", ":"), allow_nan=False),
        )
        lot_size = metadata["lot_size"]
        quantity = lot_size * NUM_LOTS
        if quantity <= 0:
            raise ValueError("Invalid position quantity")
        quote_details = {}
        self._entry_in_progress = True
        try:
            _, ask, trade_time = self.quote(
                security_id, quantity, "buy", quote_details,
                option_side=side.upper(), strike=float(strike),
                selection=selection,
            )
        except QuoteRejection as error:
            self._entry_in_progress = False
            decision = (
                spread_depth_decision_for_quote_error(error)
                or "REJECT_INVALID_BOOK"
            )
            self.record_spread_depth_decision(
                regime, decision, rejection=error.context,
            )
            raise
        except (RuntimeError, ValueError, KeyError, TypeError, requests.RequestException) as error:
            self._entry_in_progress = False
            decision = spread_depth_decision_for_quote_error(error)
            if decision:
                self.record_spread_depth_decision(
                    regime, decision, rejection={"reason": str(error)},
                )
            raise
        entry_now = datetime.now(IST)
        if ((self.entry_deadline is not None and entry_now >= self.entry_deadline)
                or not self.entry_window_open(entry_now)):
            print("Entry skipped: entry window closed while fetching data", flush=True)
            self._entry_in_progress = False
            return
        if self.weekly_entry_cutoff_blocks_entry(entry_now):
            self._entry_in_progress = False
            return
        decision = quote_details.get("spread_depth_decision", "REJECT_INVALID_BOOK")
        if decision != "ALLOW":
            self._entry_in_progress = False
            self.record_spread_depth_decision(
                regime, decision, quote_details=quote_details,
            )
            raise ValueError(f"Entry quote rejected by spread/depth gate: {decision}")
        self.record_spread_depth_decision(
            regime, decision, quote_details=quote_details,
        )
        self.report["market_regime"] = regime
        self.position = {
            "security_id": security_id, "expiry": metadata["expiry"],
            **expiry_context, "expiry_cycle": expiry_cycle,
            "strike": metadata["strike"], "tick_size": metadata["tick_size"],
            "side": side.upper(), "quantity": quantity, "lot_size": lot_size,
            "lots": NUM_LOTS, "entry_price": ask,
            "tranches": [{
                "leg_index": 0, "entry_price": ask, "qty": quantity,
                "lot_size": lot_size, "entry_ts": entry_now.isoformat(),
                "order_id": "PAPER_NOT_OBSERVED", "state": "BASE_OPEN",
                "scale_in_slippage": "NOT_OBSERVED",
            }],
            "state": "BASE_OPEN", "_pyramid_lock": False,
            "entry_time": entry_now.isoformat(),
            "entry_last_trade_time": trade_time.isoformat(),
            "entry_setup": entry_setup,
            "market_regime": regime,
            "entry_quote": quote_details,
            "entry_indicators": {key: float(indicators[key]) for key in ("close", "ema_9", "vwap", "rsi")},
            "mfe_points": "NOT_OBSERVED",
            "mae_points": "NOT_OBSERVED",
            "tick_level_fill_slippage": "NOT_OBSERVED",
            "broker_fees": "UNVERIFIED",
            "strike_selection": selection,
            "entry_controls": {
                "stop_cooldown_seconds": PAPER_LIVE_STOP_COOLDOWN_SECONDS,
                "max_consecutive_losses": PAPER_LIVE_MAX_CONSECUTIVE_LOSSES,
                "max_spread_bps": PAPER_LIVE_MAX_SPREAD_BPS,
                "max_spread_points": PAPER_LIVE_MAX_SPREAD_POINTS,
                "loss_cooldown_seconds": PAPER_LIVE_LOSS_COOLDOWN_SECONDS,
                "exit_priority": PAPER_LIVE_EXIT_PRIORITY,
                "weekly_entry_cutoff_ist": PAPER_LIVE_WEEKLY_ENTRY_CUTOFF_IST.isoformat(
                    timespec="minutes"
                ),
                "expiry_itm_steps": PAPER_LIVE_EXPIRY_ITM_STEPS,
                "skip_expiry_day": PAPER_LIVE_SKIP_EXPIRY_DAY,
                "entry_start_time": (
                    PAPER_LIVE_ENTRY_START_TIME.isoformat(timespec="minutes")
                    if PAPER_LIVE_ENTRY_START_TIME is not None else None
                ),
                "entry_end_time": (
                    PAPER_LIVE_ENTRY_END_TIME.isoformat(timespec="minutes")
                    if PAPER_LIVE_ENTRY_END_TIME is not None else None
                ),
                "trading_windows": [
                    format_trading_window(window) for window in PAPER_LIVE_TRADING_WINDOWS
                ],
                "require_signal_transition": PAPER_LIVE_REQUIRE_SIGNAL_TRANSITION,
                "require_trend_alignment": PAPER_LIVE_REQUIRE_TREND_ALIGNMENT,
                "previous_bar_breakout": PAPER_LIVE_PREVIOUS_BAR_BREAKOUT,
                "atr_stop_multiplier": PAPER_LIVE_ATR_STOP_MULTIPLIER,
                "atr_target_multiplier": PAPER_LIVE_ATR_TARGET_MULTIPLIER,
                "step_trail_enabled": self.banknifty_trailing_enabled(),
                "pyramid_enabled": PAPER_LIVE_PYRAMID_ENABLED,
                "pyramid_max_legs": PAPER_LIVE_PYRAMID_MAX_LEGS,
                "pyramid_min_profit_points": PAPER_LIVE_PYRAMID_MIN_PROFIT_POINTS,
                "pyramid_step_qty": PAPER_LIVE_PYRAMID_STEP_QTY,
                "pyramid_move_sl_to_breakeven": PAPER_LIVE_PYRAMID_MOVE_SL_TO_BREAKEVEN,
                "pyramid_trail_in_profit": PAPER_LIVE_PYRAMID_TRAIL_IN_PROFIT,
                "pyramid_cutoff_time_ist": PAPER_LIVE_PYRAMID_CUTOFF_TIME_IST.isoformat(timespec="minutes"),
                "trailing_activation_points": PAPER_LIVE_TRAILING_ACTIVATION_POINTS,
                "trailing_step_points": PAPER_LIVE_TRAILING_STEP_POINTS,
                "futures_atr": atr,
                "stop_points": round(stop_points, 4),
                "target_points": round(target_points, 4),
                "regime_decision": regime["regime_decision"],
                "vix_filter_enabled": VIX_FILTER_ENABLED,
                "regime_filter_enabled": REGIME_FILTER_ENABLED,
                "pcr_filter_enabled": PCR_FILTER_ENABLED,
                "pcr_fail_closed_on_unavailable": PCR_FAIL_CLOSED_ON_UNAVAILABLE,
            },
            "step_trail": {"peak_bid": None, "stop_price": None},
            "stop_loss": max(0.05, ask - stop_points),
            "initial_stop_loss": max(0.05, ask - stop_points),
            "target": ask + target_points,
        }
        self._entry_in_progress = False
        logger.info(
            "PAPER_TRADE_ENTRY %s",
            json.dumps({
                "index_symbol": self.report.get("index_symbol", INDEX_SYMBOL),
                "security_id": security_id,
                "expiry": metadata["expiry"],
                **expiry_context,
                "expiry_cycle": expiry_cycle,
                "entry_setup": self.position["entry_setup"],
                "entry_indicators": self.position["entry_indicators"],
                "market_regime": self.position["market_regime"],
                "spread_depth_decision": self.position["market_regime"][
                    "spread_depth_decision"
                ],
            }, separators=(",", ":"), allow_nan=False),
        )
        self.persist()
        print(f"PAPER entry: {side.upper()} {strike}, quantity {quantity}, ask {ask:.2f}", flush=True)

    def maybe_pyramid(self):
        if PAPER_LIVE_EXIT_PRIORITY or not PAPER_LIVE_PYRAMID_ENABLED or not self.position:
            return
        position = self.position
        if position.get("tp1_done") or position.get("state") == "EXIT_PENDING" or position.get("_pyramid_lock"):
            return
        now = datetime.now(IST)
        if self.weekly_entry_cutoff_blocks_entry(now):
            return
        if now.time() >= PAPER_LIVE_PYRAMID_CUTOFF_TIME_IST:
            return
        if (clock_time(11, 30) <= now.time() < clock_time(13, 30)
                or not self.entry_window_open(now)
                or (self.entry_deadline is not None and now >= self.entry_deadline)):
            return
        tranches = position.setdefault("tranches", [])
        max_legs = PAPER_LIVE_PYRAMID_MAX_LEGS
        if len(tranches) >= max_legs:
            return
        position["_pyramid_lock"] = True
        try:
            lot_size = int(position["lot_size"])
            step_qty = (
                int(PAPER_LIVE_PYRAMID_STEP_QTY)
                if PAPER_LIVE_PYRAMID_STEP_QTY
                else lot_size
            )
            step_qty = min(step_qty, lot_size)
            if step_qty <= 0:
                return
            previous_time = position.get("pyramid_last_leg_time")
            if previous_time:
                elapsed = (now - datetime.fromisoformat(previous_time)).total_seconds()
                if elapsed < 30:
                    return
            quote_details = {}
            bid, ask, trade_time = self.quote(
                position["security_id"], step_qty, "buy", quote_details,
                option_side=position.get("side"), strike=position.get("strike"),
            )
            now = datetime.now(IST)
            if (
                self.position is not position or position.get("state") == "EXIT_PENDING"
                or self.weekly_entry_cutoff_blocks_entry(now)
                or now.time() >= PAPER_LIVE_PYRAMID_CUTOFF_TIME_IST
                or clock_time(11, 30) <= now.time() < clock_time(13, 30)
                or not self.entry_window_open(now)
                or (self.entry_deadline is not None and now >= self.entry_deadline)
            ):
                logger.info("PAPER_PYRAMID_BLOCKED index=%s reason=ENTRY_GATE_CHANGED_DURING_QUOTE", INDEX_SYMBOL)
                return
            eligible, gain, cushion = pyramid_profit_eligible(
                tranches, bid, PAPER_LIVE_PYRAMID_MIN_PROFIT_POINTS
            )
            if not eligible:
                logger.info(
                    "PAPER_PYRAMID_BLOCKED %s",
                    json.dumps({
                        "reason": "NOT_IN_PROFIT_AFTER_FEE_CUSHION",
                        "index_symbol": self.report.get("index_symbol", INDEX_SYMBOL),
                        "security_id": position["security_id"],
                        "gain_points": float(gain),
                        "estimated_fee_cushion_points": float(cushion),
                        "minimum_profit_points": PAPER_LIVE_PYRAMID_MIN_PROFIT_POINTS,
                    }, separators=(",", ":"), allow_nan=False),
                )
                return
            leg_index = len(tranches)
            idempotency_key = (
                f'{self.report.get("index_symbol", INDEX_SYMBOL)}_'
                f'{position["security_id"]}_LEG_{leg_index}'
            )
            if any(tranche.get("idempotency_key") == idempotency_key for tranche in tranches):
                return
            tranches.append({
                "leg_index": leg_index,
                "entry_price": float(ask),
                "qty": step_qty,
                "lot_size": lot_size,
                "entry_ts": now.isoformat(),
                "order_id": "PAPER_NOT_OBSERVED",
                "state": "SCALED_OPEN",
                "scale_in_slippage": "NOT_OBSERVED",
                "idempotency_key": idempotency_key,
            })
            average = blended_tranche_average(tranches)
            position["entry_price"] = float(average)
            position["quantity"] = sum(int(tranche["qty"]) for tranche in tranches)
            position["lots"] = position["quantity"] // lot_size
            position["blended_average_price"] = float(average)
            position["pyramid_last_leg_time"] = now.isoformat()
            position["state"] = "SCALED_OPEN"
            if PAPER_LIVE_PYRAMID_MOVE_SL_TO_BREAKEVEN:
                position["stop_loss"] = max(
                    float(position["stop_loss"]), float(average)
                )
            if PAPER_LIVE_PYRAMID_TRAIL_IN_PROFIT:
                trail = position.setdefault("step_trail", {"peak_bid": None, "stop_price": None})
                step = Decimal(str(PAPER_LIVE_TRAILING_STEP_POINTS))
                candidate = max(average, Decimal(str(bid)) - step)
                current = (
                    Decimal(str(trail["stop_price"]))
                    if trail["stop_price"] is not None
                    else Decimal(str(position["stop_loss"]))
                )
                new_stop = max(current, candidate)
                trail["stop_price"] = float(new_stop)
                position["stop_loss"] = float(new_stop)
            stop_points = position["entry_controls"].get("stop_points", STOP_LOSS_POINTS)
            remaining_budget = Decimal(str(MAX_DAILY_LOSS)) + Decimal(
                str(self.report["realized_gross_pnl"])
            )
            projected_stop_risk = Decimal(str(stop_points)) * position["quantity"]
            if projected_stop_risk > remaining_budget:
                tranches.pop()
                position["tranches"] = tranches
                position["quantity"] = sum(int(tranche["qty"]) for tranche in tranches)
                position["lots"] = position["quantity"] // lot_size
                position["entry_price"] = float(blended_tranche_average(tranches))
                position["blended_average_price"] = float(blended_tranche_average(tranches))
                position["state"] = "BASE_OPEN"
                position.pop("_pyramid_lock", None)
                position.pop("pyramid_last_leg_time", None)
                return
            position["target"] = float(average + Decimal(str(position["entry_controls"].get("target_points", TARGET_POINTS))))
            logger.info(
                "PAPER_PYRAMID_SCALE_IN %s",
                json.dumps({
                    "index_symbol": self.report.get("index_symbol", INDEX_SYMBOL),
                    "security_id": position["security_id"],
                    "leg_index": leg_index,
                    "leg_entry_price": float(ask),
                    "leg_quantity": step_qty,
                    "blended_average_price": float(average),
                    "total_quantity": position["quantity"],
                    "trailing_stop_price": position["stop_loss"],
                    "gain_points": float(gain),
                    "estimated_fee_cushion_points": float(cushion),
                    "scale_in_slippage": "NOT_OBSERVED",
                    "broker_confirmed_fill": "NOT_OBSERVED",
                }, separators=(",", ":"), allow_nan=False),
            )
            self.persist()
        finally:
            position["_pyramid_lock"] = False

    def manage_partial_profit(self, position, bid, now, quote_details, trade_time):
        """TP1 partial booking, breakeven shift and runner trail; returns an exit reason or None."""
        if not PAPER_LIVE_TP1_ENABLED:
            return None
        entry = float(position["entry_price"])
        breakeven = entry + PAPER_LIVE_BREAKEVEN_BUFFER_POINTS
        if not position.get("tp1_done"):
            if bid < entry + PAPER_LIVE_TP1_POINTS:
                return None
            quantity = int(position["quantity"])
            lot = int(position.get("lot_size") or 0)
            lots = quantity // lot if lot > 0 and quantity % lot == 0 else 0
            # Whole lots only; at least one lot always stays open (1-lot trades skip the partial).
            book_lots = (
                min(lots - 1, max(1, int(lots * PAPER_LIVE_TP1_BOOK_PERCENT // 100)))
                if lots >= 2 else 0
            )
            book_quantity = book_lots * lot
            if book_quantity:
                pnl = round((bid - entry) * book_quantity, 2)
                partial = {
                    **{k: v for k, v in position.items() if not k.startswith("_")},
                    "tranches": list(position.get("tranches", [])),
                    "state": "CLOSED", "quantity": book_quantity, "partial": True,
                    "exit_time": now.isoformat(), "exit_price": bid,
                    "exit_last_trade_time": trade_time.isoformat(),
                    "exit_reason": "TP1_PARTIAL", "exit_quote": dict(quote_details),
                    "gross_pnl": pnl, "net_pnl": None,
                }
                self.report["closed_trades"].append(partial)
                self.report["realized_gross_pnl"] = round(
                    self.report["realized_gross_pnl"] + pnl, 2
                )
                position["initial_quantity"] = position.get("initial_quantity", quantity)
                position["quantity"] = quantity - book_quantity
                position["partial_realized_pnl"] = round(
                    position.get("partial_realized_pnl", 0.0) + pnl, 2
                )
            position["tp1_done"] = True
            position["tp1_time"] = now.isoformat()
            position["runner_peak"] = bid
            position["runner_stop"] = breakeven
            logger.info(
                "PAPER_TP1 %s",
                json.dumps({
                    "security_id": position["security_id"], "bid": bid,
                    "booked_quantity": book_quantity,
                    "remaining_quantity": position["quantity"],
                    "breakeven_stop": breakeven,
                }, separators=(",", ":"), allow_nan=False),
            )
            self.persist()
            return None
        peak = max(float(position.get("runner_peak", bid)), bid)
        stop = max(float(position.get("runner_stop", breakeven)), peak - PAPER_LIVE_RUNNER_TRAIL_POINTS)
        if peak != position.get("runner_peak") or stop != position.get("runner_stop"):
            position["runner_peak"], position["runner_stop"] = peak, stop
            self.persist()
        if bid <= stop:
            return "TRAILING_STOP" if stop > breakeven + 1e-9 else "BREAKEVEN_STOP"
        return None

    def maybe_exit(self, force_reason=None):
        if not self.position:
            return
        position = self.position
        position["state"] = "EXIT_PENDING"
        quote_details = {}
        bid, _, trade_time = self.quote(
            position["security_id"], position["quantity"], "sell", quote_details,
            option_side=position.get("side"), strike=position.get("strike"),
            protective_exit=True,
        )
        now = datetime.now(IST)
        held = now - datetime.fromisoformat(position["entry_time"])
        initial_stop = position.get("initial_stop_loss", position["stop_loss"])
        sl_price = float(initial_stop)
        target_price = position.get("target")
        reason = None
        if now >= trading_deadline(now, TRADING_END_TIME):
            reason = (
                "DAILY_CUTOFF"
                if now.astimezone(IST).time() >= clock_time(15, 0)
                else "SESSION_CUTOFF"
            )
        elif bid <= sl_price:
            reason = "STOP_LOSS"
        elif target_price is not None and bid >= float(target_price):
            reason = "TARGET"
        if not reason and force_reason:
            reason = force_reason
        if not reason:
            reason = self.manage_partial_profit(
                position, bid, now, quote_details, trade_time
            )
        if not reason and held >= timedelta(minutes=MAX_POSITION_HOLD_MINUTES):
            if not (
                PAPER_LIVE_PROMISING_HOLD_MAX_SECONDS
                and held < timedelta(seconds=PAPER_LIVE_PROMISING_HOLD_MAX_SECONDS)
                and bid > position["entry_price"]
            ):
                reason = "MAX_HOLD"
        if not reason:
            self.update_step_trail(bid, now)
            trail_stop = position.get("step_trail", {}).get("stop_price")
            if trail_stop is not None and bid <= trail_stop:
                reason = "TRAILING_STOP"
        if not reason:
            position["state"] = "SCALED_OPEN" if len(position.get("tranches", [])) > 1 else "BASE_OPEN"
            return
        position["state"] = "CLOSED"
        pnl = round((bid - position["entry_price"]) * position["quantity"], 2)
        breach_age_s = 0.0 if reason in {"STOP_LOSS", "TARGET"} else None
        exit_evaluation = {
            "sl_price": sl_price,
            "target_price": target_price,
            "observed_bid": bid,
            "breach_age_s": breach_age_s,
            "exit_reason": reason,
        }
        trade = {
            **position, "exit_time": now.isoformat(), "exit_price": bid,
            "exit_last_trade_time": trade_time.isoformat(), "exit_reason": reason,
            "exit_quote": quote_details, "exit_evaluation": exit_evaluation,
            "gross_pnl": pnl, "net_pnl": None,
        }
        logger.info(
            "PAPER_TRADE_EXIT %s",
            json.dumps({
                "index_symbol": self.report.get("index_symbol", INDEX_SYMBOL),
                "security_id": position["security_id"],
                "expiry": position.get("expiry", "NOT_OBSERVED"),
                "dte": position.get("dte", "NOT_OBSERVED"),
                "is_expiry_day": position.get("is_expiry_day", "NOT_OBSERVED"),
                "expiry_weekday": position.get("expiry_weekday", "NOT_OBSERVED"),
                "exit_reason": reason,
                "sl_price": sl_price,
                "target_price": target_price,
                "observed_bid": bid,
                "breach_age_s": breach_age_s,
                "gross_pnl": pnl,
            }, separators=(",", ":"), allow_nan=False),
        )
        self.report["closed_trades"].append(trade)
        self.report["realized_gross_pnl"] = round(
            self.report["realized_gross_pnl"] + pnl, 2
        )
        self.position = None
        self.persist()
        if reason == "TRAILING_STOP":
            self.log_step_trail(position, reason, bid, now, exit_price=bid)
        print(f"PAPER exit: {reason}, bid {bid:.2f}, gross P&L {pnl:+.2f}", flush=True)

    def warmup_candles(self, now=None):
        today = (now or datetime.now(IST)).date()
        data = self.request_data("data", self.client.intraday_minute_data,
            self.future, "NSE_FNO", "FUTIDX", today.isoformat(),
            (today + timedelta(days=1)).isoformat(), interval=1,
        )
        return completed_candles(data, now or datetime.now(IST))

    def candles(self, now):
        if PAPER_LIVE_EXIT_PRIORITY and self.position:
            return
        frame = self.warmup_candles(now)
        latest = frame.index[-1]
        if latest == self.last_candle:
            return
        indicators = get_latest_indicators(frame)
        if indicators is not None:
            previous = (
                get_latest_indicators(frame.iloc[:-1])
                if PAPER_LIVE_REQUIRE_SIGNAL_TRANSITION and len(frame) > 1 else None
            )
            atr = latest_atr(frame) if PAPER_LIVE_ATR_STOP_MULTIPLIER else None
            previous_candle = (
                frame.iloc[-2].to_dict()
                if PAPER_LIVE_PREVIOUS_BAR_BREAKOUT and len(frame) > 1 else None
            )
            regime_metrics = structure_regime_metrics(
                frame,
                indicators,
                lookback=REGIME_LOOKBACK_BARS,
                percentile=REGIME_LOW_VOL_PERCENTILE,
                extension_atr_multiplier=REGIME_EXTENSION_ATR_MULTIPLIER,
            )
            self.maybe_enter(
                indicators, now, previous, atr, previous_candle,
                regime_metrics=regime_metrics,
            )
        self.last_candle = latest
        self.report["last_completed_candle"] = latest.isoformat()
        self.persist()


def startup_history_warmup(bot, deadline, stopping):
    first_candle = datetime.combine(datetime.now(IST).date(), START, tzinfo=IST) + timedelta(minutes=1)
    while datetime.now(IST) < first_candle:
        now = datetime.now(IST)
        if stopping() or now >= deadline:
            raise RuntimeError(f"{INDEX_SYMBOL} startup endpoint=/v2/charts/intraday stopped before first completed candle")
        time.sleep(min(5, (first_candle - now).total_seconds(), (deadline - now).total_seconds()))
    for attempt in range(1, 5):
        if stopping() or datetime.now(IST) >= deadline:
            raise RuntimeError(f"{INDEX_SYMBOL} startup endpoint=/v2/charts/intraday stopped before data became available")
        try:
            bot.warmup_candles()
        except (DhanTransientDataError, CircuitOpenError, requests.RequestException,
                IncompleteRead, ProtocolError, TimeoutError, Urllib3TimeoutError, ValueError) as error:
            status = error.response.status_code if isinstance(error, requests.HTTPError) and error.response is not None else None
            permanent_http = status is not None and status not in (408, 429) and not 500 <= status <= 599
            print(
                f"STARTUP_{'ABORT' if permanent_http or attempt == 4 else 'RETRY'} "
                f"index={INDEX_SYMBOL} endpoint=/v2/charts/intraday "
                f"attempt={attempt}/4 reason={type(error).__name__}: {redact_sensitive(error)}",
                flush=True,
            )
            if permanent_http:
                raise RuntimeError(
                    f"{INDEX_SYMBOL} startup endpoint=/v2/charts/intraday "
                    f"attempt={attempt}/4 HTTP {status}"
                ) from error
            if attempt == 4:
                raise RuntimeError(
                    f"{INDEX_SYMBOL} startup endpoint=/v2/charts/intraday "
                    f"failed after 4 attempts ({type(error).__name__})"
                ) from error
            time.sleep(min(5 * 2 ** (attempt - 1), max(0, (deadline - datetime.now(IST)).total_seconds())))
        except RuntimeError as error:
            print(
                f"STARTUP_ABORT index={INDEX_SYMBOL} endpoint=/v2/charts/intraday "
                f"attempt={attempt}/4 reason={type(error).__name__}: {redact_sensitive(error)}",
                flush=True,
            )
            raise
        else:
            if stopping() or datetime.now(IST) >= deadline:
                raise RuntimeError(
                    f"{INDEX_SYMBOL} startup endpoint=/v2/charts/intraday "
                    "stopped before data became available"
                )
            print(f"STARTUP_READY index={INDEX_SYMBOL} endpoint=/v2/charts/intraday", flush=True)
            return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--duration-minutes", type=int, default=0,
                        help=(
                            "Stop after this many minutes; 0 means the session cutoff, "
                            "no later than 15:00 IST"
                        ))
    parser.add_argument("--resume", type=Path,
                        help="Resume a same-day report with an unpriced open paper position")
    parser.add_argument("--restart", action="store_true",
                        help="Force-stop verified Windows paper runners and resume their saved report")
    args = parser.parse_args()
    if args.duration_minutes < 0:
        parser.error("--duration-minutes cannot be negative")
    if os.getenv("DHAN_BASE_URL", "https://api.dhan.co").rstrip("/") != "https://api.dhan.co":
        raise RuntimeError("Unexpected Dhan API endpoint")
    now = datetime.now(IST)
    start, end = session_window(now)
    if args.restart:
        stop_paper_processes(running_paper_processes(), Path(__file__))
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
            raise SystemExit(f"{INDEX_SYMBOL} startup interrupted before market open")
        deadline = min(end, datetime.now(IST) + timedelta(minutes=args.duration_minutes)) if args.duration_minutes else end
        try:
            context = get_dhan_context()
        except ValueError:
            try:
                credentials = recover_access_token(get_client_id(), interactive=False)
            except (AuthError, ValueError):
                raise SystemExit(AUTO_LOGIN_PAUSE_MESSAGE) from None
            context = DhanContext(credentials.client_id, credentials.access_token)
        retry_delay = 5
        startup_attempt = 0
        startup_max_attempts = 4
        startup_endpoint = "profile"
        while not stopping and datetime.now(IST) < deadline and startup_attempt < startup_max_attempts:
            startup_attempt += 1
            try:
                startup_endpoint = "profile"
                if token_rejected(context.get_access_token()):
                    credentials = recover_access_token(
                        context.get_client_id(), rejected_token=context.get_access_token(),
                    )
                    context = DhanContext(credentials.client_id, credentials.access_token)
                try:
                    profile = verify_profile(context.get_client_id(), context.get_access_token())
                except ExpiredTokenError:
                    print("Dhan rejected the saved token; re-authenticating with PIN/TOTP", flush=True)
                    credentials = recover_access_token(
                        context.get_client_id(), interactive=False,
                        rejected_token=context.get_access_token(),
                    )
                    context = DhanContext(credentials.client_id, credentials.access_token)
                    profile = verify_profile(context.get_client_id(), context.get_access_token())
                if str(profile.get("dhanClientId", "")) != context.get_client_id():
                    raise RuntimeError("Dhan profile does not match the configured client")
                startup_endpoint = "instrument_master"
                master = load_master()
                break
            except AutoLoginCooldownError:
                raise SystemExit(f"{INDEX_SYMBOL} startup authentication cooldown: {AUTO_LOGIN_PAUSE_MESSAGE}") from None
            except (TransientAuthError, requests.RequestException, IncompleteRead,
                    ProtocolError, TimeoutError, Urllib3TimeoutError) as error:
                if isinstance(error, requests.HTTPError) and error.response is not None:
                    status = error.response.status_code
                    if status not in (408, 429) and not 500 <= status <= 599:
                        raise SystemExit(
                            f"{INDEX_SYMBOL} startup endpoint={startup_endpoint} "
                            f"attempt={startup_attempt}/{startup_max_attempts} HTTP {status}"
                        ) from None
                print(
                    f"STARTUP_RETRY index={INDEX_SYMBOL} endpoint={startup_endpoint} "
                    f"path={'/v2/profile' if startup_endpoint == 'profile' else MASTER_URL} "
                    f"attempt={startup_attempt}/{startup_max_attempts} reason={type(error).__name__}",
                    flush=True,
                )
                if startup_attempt == startup_max_attempts:
                    raise SystemExit(
                        f"{INDEX_SYMBOL} startup endpoint={startup_endpoint} "
                        f"failed after {startup_attempt} attempts ({type(error).__name__})"
                    ) from None
                time.sleep(min(retry_delay, max(0, (deadline - datetime.now(IST)).total_seconds())))
                retry_delay = min(retry_delay * 2, 60)
            except AuthError as error:
                raise SystemExit(
                    f"Paper startup authentication failed: {redact_sensitive(error)}. "
                    "Run 'python auth.py --totp' or 'python auth.py' in this "
                    "BANKNIFTY project, then restart the paper runner."
                ) from None
        else:
            raise SystemExit(
                f"{INDEX_SYMBOL} startup endpoint={startup_endpoint} stopped before data became available "
                f"after {startup_attempt} attempts"
            )
        index_security_id = select_index(master)
        future = select_future(master, now.date())
        if resume_report is not None and resume_report.get("futures_security_id") != future:
            raise RuntimeError("Existing report uses a different futures contract; reconcile it first")
        report_path = report_path or REPORT_DIR / f"paper_live_{now:%Y%m%d_%H%M%S}.json"
        if resume_report is not None:
            print(f"Recovering prior paper session from {report_path}", flush=True)
        client = dhanhq(context)
        client.dhan_http = PaperMarketDataHTTP(
            context.get_client_id(), context.get_access_token()
        )
        bot = PaperLive(
            client, master, future, report_path, resume_report,
            entry_deadline=deadline, index_security_id=index_security_id,
        )
        next_candle_check = 0.0
        failed = False
        try:
            bot.start_vix_observer()
            bot.start_pcr_observer()
            if bot.position:
                print(f"STARTUP_WARMUP_SKIPPED index={INDEX_SYMBOL} reason=OPEN_POSITION", flush=True)
            else:
                startup_history_warmup(bot, deadline, lambda: stopping)
            print(f"Paper-only live-data session started; report: {report_path}", flush=True)
            while not stopping and datetime.now(IST) < deadline:
                try:
                    bot.maybe_exit()
                    maybe_pyramid = getattr(bot, "maybe_pyramid", None)
                    if callable(maybe_pyramid):
                        maybe_pyramid()
                    if time.monotonic() >= next_candle_check:
                        next_candle_check = time.monotonic() + 15
                        bot.candles(datetime.now(IST))
                except DhanDataAuthError:
                    next_candle_check = time.monotonic() + 15
                except (RuntimeError, ValueError, KeyError, TypeError, requests.RequestException) as error:
                    # quote() already logs these rejections with repeat suppression.
                    if not isinstance(error, (QuoteRejection, QuoteRetryDeferred)):
                        print(f"Market data unavailable: {type(error).__name__}: {error}", flush=True)
                wait = (
                    bot.next_exit_poll_delay()
                    if bot.position
                    else 5.0
                )
                remaining = max(
                    0, (deadline - datetime.now(IST)).total_seconds()
                )
                time.sleep(min(wait, remaining))
        except Exception:
            failed = True
            raise
        finally:
            if bot.position:
                try:
                    bot.maybe_exit("SESSION_END")
                except (RuntimeError, ValueError, KeyError, TypeError, requests.RequestException) as error:
                    print(f"Open simulated position could not be priced: {type(error).__name__}", flush=True)
            bot.stop_vix_observer()
            bot.stop_pcr_observer()
            bot.report["status"] = (
                "OPEN_POSITION_UNPRICED" if bot.position else "ERROR" if failed else "FINISHED"
            )
            bot.persist()
            print(f"Paper session ended; report: {report_path}", flush=True)
        if bot.position:
            raise SystemExit(f"{INDEX_SYMBOL} OPEN_POSITION_UNPRICED: operator reconciliation required")


if __name__ == "__main__":
    main()
