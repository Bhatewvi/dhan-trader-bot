"""Shared test configuration.

Redirects the application log to a temporary file before any test module
imports config/utils, so test runs never pollute the production
logs/trading.log used by real paper sessions. A deliberately provided
LOG_FILE environment variable still wins.
"""

import os
import tempfile
from pathlib import Path
import pytest


os.environ["PYTHON_DOTENV_DISABLED"] = "1"
os.environ.setdefault("PAPER_LIVE_MIN_BALANCE_ALL_INDEXES", "0")
os.environ.setdefault("PAPER_LIVE_MIN_TREND_SEPARATION_BPS", "0")
for _name in ("DHAN_ACCESS_TOKEN", "DHAN_CLIENT_ID", "DHAN_PIN", "DHAN_TOTP_CODE", "DHAN_TOTP_SECRET"):
    os.environ.pop(_name, None)
_credential_directory = tempfile.TemporaryDirectory(prefix="dhan-test-credentials-")
import auth

auth.TOKEN_FILE = Path(_credential_directory.name) / ".dhan_token.json"


def pytest_unconfigure(config):
    _credential_directory.cleanup()


@pytest.fixture(autouse=True)
def isolate_auth_cache(monkeypatch, tmp_path, tmp_path_factory):
    shared = tmp_path_factory.mktemp("shared_dhan")
    (shared / "dhan_rate_state.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("DHAN_SHARED_LOCK_DIR", str(shared))
    import auth

    monkeypatch.setattr(auth, "TOKEN_FILE", tmp_path / ".dhan_token.json")
    monkeypatch.setattr(auth, "_ACTIVE_CREDENTIALS", None)
    monkeypatch.setattr(auth, "_LAST_AUTO_LOGIN_ATTEMPT", None)
    monkeypatch.setattr(auth, "_REJECTED_TOKENS", set())
    for name in ("DHAN_ACCESS_TOKEN", "DHAN_CLIENT_ID", "DHAN_PIN", "DHAN_TOTP_CODE", "DHAN_TOTP_SECRET"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DHAN_PERSIST_TOKEN_TO_ENV", "false")

os.environ.setdefault(
    "LOG_FILE", os.path.join(tempfile.gettempdir(), "dhan_trader_bot_test.log")
)
os.environ.update({
    "TRADING_MODE": "PAPER",
    "INDEX_SYMBOL": "SENSEX",
    "INDEX_SECURITY_ID": "",
    "INDEX_EXCHANGE_SEGMENT": "IDX_I",
    "OPTION_EXCHANGE_SEGMENT": "BSE_FNO",
    "FUTURES_EXCHANGE_SEGMENT": "BSE_FNO",
    "STRIKE_INTERVAL": "100",
    "STOP_LOSS_POINTS": "15.0",
    "TARGET_POINTS": "25.0",
    "TRAILING_STOP_ACTIVATION_POINTS": "20.0",
    "TRAILING_STOP_DISTANCE_POINTS": "5.0",
    "LIVE_TRADING_MODE": "false",
    "ALLOW_LIVE_ORDERS": "false",
    "LIVE_FEED_VALIDATED": "false",
    "LIVE_ORDER_GUARD_VALIDATED": "false",
})
