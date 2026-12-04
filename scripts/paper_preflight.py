"""Operator-run multi-index PAPER pre-flight; never creates or modifies orders."""

import argparse
import json
import math
import os
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

WORKSPACES = {
    "BANKNIFTY": Path(r"F:\Playwright\Finance\Working\dhan-trader-bot"),
    "NIFTY": Path(r"F:\Playwright\Finance\WorkingNIFTY\dhan-trader-bot-NIFTY"),
    "SENSEX": Path(r"F:\Playwright\Finance\WorkingSENSEX\dhan-trader-bot-SENSEX"),
}
BASE_URL = "https://api.dhan.co/v2"
IST = ZoneInfo("Asia/Kolkata")


class PreflightError(Exception):
    """A safe, non-sensitive operator-facing failure."""


def api_json(session, method, path, headers, payload=None):
    allowed = {
        ("GET", "/profile"), ("GET", "/fundlimit"),
        ("POST", "/optionchain/expirylist"), ("POST", "/optionchain"),
    }
    if (method, path) not in allowed:
        raise PreflightError("Unsupported API endpoint; no request sent")
    response = session.request(
        method, BASE_URL + path, headers=headers, json=payload,
        timeout=15, allow_redirects=False,
    )
    if response.status_code != 200:
        raise PreflightError(f"{path}: HTTP {response.status_code}; no login attempted")
    try:
        result = response.json()
    except ValueError:
        raise PreflightError(f"{path}: invalid JSON response") from None
    if not isinstance(result, dict) or str(result.get("status", "")).lower() in {"failure", "failed", "error"}:
        raise PreflightError(f"{path}: invalid or unsuccessful response")
    return result


def shared_directory():
    configured = os.getenv("DHAN_SHARED_LOCK_DIR", "").strip()
    directory = Path(configured).expanduser() if configured else Path.home() / ".dhan_trader_bot"
    if not directory.is_absolute():
        raise PreflightError("Shared lock directory must be absolute")
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile(dir=directory) as probe:
        probe.write(b"preflight")
        probe.flush()
    return directory.resolve()


def check_guards(config, expected):
    flags = (
        config.LIVE_TRADING_MODE, config.ALLOW_LIVE_ORDERS,
        config.LIVE_FEED_VALIDATED, config.LIVE_ORDER_GUARD_VALIDATED,
    )
    paper_flag = os.getenv("PAPER_TRADING", "true").strip().lower()
    if config.TRADING_MODE != "PAPER" or not config.PAPER_TRADING or paper_flag not in {"true", "1", "yes", "on"}:
        raise PreflightError("PAPER mode is not explicitly safe")
    if any(flags):
        raise PreflightError("A LIVE guard is enabled; PAPER pre-flight blocked")
    if config.INDEX_SYMBOL.strip().upper() != expected or config.INDEX_EXCHANGE_SEGMENT != "IDX_I":
        raise PreflightError("Workspace index or index exchange segment does not match")


def run_checks(expected, config, auth, paper, limiter, today):
    check_guards(config, expected)
    directory = shared_directory()
    client_id = auth.get_client_id()
    token = auth.get_access_token()
    headers = {
        "access-token": token, "client-id": client_id, "dhanClientId": client_id,
        "Content-Type": "application/json", "Accept": "application/json",
    }

    class DirectDhanSession(limiter.PacedSession):
        def _new_session(self):
            session = super()._new_session()
            session.trust_env = False
            return session

    session = DirectDhanSession()
    try:
        profile = api_json(session, "GET", "/profile", headers)
        if str(profile.get("dhanClientId", "")) != client_id:
            raise PreflightError("Profile identity mismatch or missing identity")
        funds = api_json(session, "GET", "/fundlimit", headers)
        balance = funds.get("availabelBalance", funds.get("availableBalance"))
        try:
            if isinstance(balance, bool) or not math.isfinite(float(balance)):
                raise ValueError("Invalid balance")
        except (TypeError, ValueError, OverflowError):
            raise PreflightError("Fund-limit response has no valid available balance") from None
        if "dhanClientId" in funds and str(funds["dhanClientId"]) != client_id:
            raise PreflightError("Fund-limit profile mismatch")

        master = paper.load_master()
        if expected == "SENSEX":
            index_id = paper.resolve_index_security_id(master, config.INDEX_SYMBOL)
        else:
            index_id = paper.select_index(master)
        paper.select_future(master, today)
        underlying = {"UnderlyingScrip": int(index_id), "UnderlyingSeg": config.INDEX_EXCHANGE_SEGMENT}
        expiries = api_json(session, "POST", "/optionchain/expirylist", headers, underlying).get("data")
        if expected == "BANKNIFTY":
            expiry = paper.select_banknifty_monthly_expiry(expiries, today)
            if expiry != paper.select_active_expiry(expiries, today):
                raise PreflightError("An earlier BANKNIFTY expiry was skipped; holiday adjustment is unverified")
        else:
            expiry = paper.select_active_expiry(expiries, today)
        if expected == "SENSEX" and expiry == today.isoformat():
            if config.PAPER_LIVE_EXPIRY_DAY_MODE == "skip":
                raise PreflightError("SENSEX expiry-day mode blocks new entries today")
            if config.PAPER_LIVE_EXPIRY_DAY_MODE == "next_expiry":
                from datetime import timedelta
                expiry = paper.select_active_expiry(expiries, today + timedelta(days=1))
        chain = api_json(session, "POST", "/optionchain", headers, {
            **underlying, "Expiry": expiry,
        }).get("data")
        if not isinstance(chain, dict) or not isinstance(chain.get("oc"), dict):
            raise PreflightError("Option chain unavailable or malformed")
        spot = float(chain.get("last_price", 0))
        if not math.isfinite(spot) or spot <= 0:
            raise PreflightError("Option chain has no usable underlying price")
        lots = {}
        for side in ("ce", "pe"):
            strike = paper.select_option_strike(chain["oc"], spot, side, config.PAPER_LIVE_ITM_STEPS)
            security_id = str(chain["oc"][strike][side]["security_id"])
            if expected == "SENSEX":
                metadata = paper.resolve_option_metadata(
                    master, security_id, config.INDEX_SYMBOL, expected_expiry=expiry,
                    expected_strike=float(strike), expected_option_type=side.upper(),
                )
            else:
                metadata = paper.option_contract_metadata(
                    master, security_id, config.INDEX_SYMBOL, expiry=expiry,
                    strike=float(strike), option_type=side,
                )
            lots[side.upper()] = metadata["lot_size"]
        return {
            "ok": True, "directory": os.path.normcase(str(directory)),
            "expiry": expiry, "lots": lots,
        }
    finally:
        session.close()


def worker(expected):
    root = WORKSPACES[expected]
    sys.path.insert(0, str(root))
    # Prevent imported bot logging from creating or modifying trading logs.
    os.environ["LOG_FILE"] = os.devnull
    try:
        import config
        import auth
        import paper_live
        import dhan_rate_limiter

        return run_checks(expected, config, auth, paper_live, dhan_rate_limiter,
                          datetime.now(IST).date())
    except PreflightError as error:
        return {"ok": False, "error": str(error)}
    except Exception as error:
        # Boundary sanitization: vendor/network exceptions may contain credentials.
        return {"ok": False, "error": f"Check failed ({type(error).__name__}); details withheld"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", choices=tuple(WORKSPACES), help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.worker:
        result = worker(args.worker)
        print(json.dumps(result), flush=True)
        return 0 if result["ok"] else 1

    print("PAPER pre-flight: read-only broker checks; no login, workers or orders.")
    results = {}
    for name, root in WORKSPACES.items():
        returncode = 1
        try:
            process = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), "--worker", name],
                cwd=root, capture_output=True, text=True, timeout=180, check=False,
            )
            returncode = process.returncode
            result = json.loads(process.stdout.splitlines()[-1])
            if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
                raise ValueError("Invalid worker result")
        except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
            result = {"ok": False, "error": "Workspace check could not complete; details withheld"}
        if returncode != 0 and result.get("ok"):
            result = {"ok": False, "error": "Workspace check exited unexpectedly"}
        results[name] = result
        if result["ok"]:
            print(f"[OK] {name}: PAPER guards, profile, funds, master and option chain; "
                  f"expiry {result['expiry']}; lot sizes CE/PE "
                  f"{result['lots']['CE']}/{result['lots']['PE']}.")
        else:
            print(f"[FAIL] {name}: {result.get('error', 'Check failed')}")
    directories = {result["directory"] for result in results.values() if result.get("ok")}
    if len(directories) == 1 and all(result.get("ok") for result in results.values()):
        print("[OK] All workspaces use the same writable shared lock directory.")
        print("PASS: read-only checks only. Quotes, fills, profitability and broker fees remain UNVERIFIED.")
        return 0
    print("[FAIL] Shared lock parity or another check could not be verified. NOT READY.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
