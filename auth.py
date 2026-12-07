"""
DhanHQ Authentication Module (v2.2.0).

This module provides OAuth and TOTP authentication using DhanLogin.
Simply run: python auth.py

Usage:
    # OAuth Flow (opens browser)
    python auth.py

    # PIN + TOTP Flow (programmatic)
    python auth.py --totp

    # In your code
    from auth import get_access_token, get_dhan_context
    context = get_dhan_context()  # Returns DhanContext for API calls
"""

import json
import getpass
import os
import sys
import webbrowser
import base64
import hmac
import hashlib
import random
import re
import struct
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Callable, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from dotenv import dotenv_values
from dhan_rate_limiter import create_dhan_context, paced_call

try:
    from dhanhq import DhanContext, DhanLogin
except ImportError:
    print("Error: dhanhq>=2.2.0 not installed. Run: pip install dhanhq>=2.2.0")
    sys.exit(1)

# Token file location (in project root)
TOKEN_FILE = Path(__file__).parent / ".dhan_token.json"
_TOKEN_LOCK = threading.RLock()
AUTO_LOGIN_COOLDOWN_SECONDS = 65.0
AUTO_LOGIN_PAUSE_MESSAGE = (
    "Access token expired/rejected - update DHAN_ACCESS_TOKEN in .env "
    "or wait for 65s auto-login cooldown"
)
_LAST_AUTO_LOGIN_ATTEMPT: Optional[float] = None
_ACTIVE_CREDENTIALS: Optional["DhanCredentials"] = None
_REJECTED_TOKENS: set[str] = set()
RENEW_URL = "/v2/RenewToken"
PROFILE_URL = "/v2/profile"
GENERATE_TOKEN_URL = "/app/generateAccessToken"


class TokenState(str, Enum):
    MISSING = "MISSING"
    EXPIRED = "EXPIRED"
    EXPIRING_SOON = "EXPIRING_SOON"
    ACTIVE_VALID = "ACTIVE_VALID"
    UNPARSEABLE_EXP = "UNPARSEABLE_EXP"


class AuthError(RuntimeError):
    pass


class ExpiredTokenError(AuthError):
    pass


class TransientAuthError(AuthError):
    pass


class AutoLoginCooldownError(TransientAuthError):
    pass


class NonRetryableAuthError(AuthError):
    pass


def redact_sensitive(value: object) -> str:
    """Remove known credential names and values from text."""
    text = str(value)
    if not text:
        return text
    secrets = (
        os.getenv("DHAN_ACCESS_TOKEN"),
        os.getenv("DHAN_CLIENT_ID"),
        os.getenv("DHAN_PIN"),
        os.getenv("DHAN_TOTP_CODE"),
        os.getenv("DHAN_TOTP_SECRET"),
    )
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return text


@dataclass
class DhanCredentials:
    """Stored Dhan credentials and tokens."""

    client_id: str
    access_token: str
    app_id: str = ""
    expiry: Optional[str] = None

    def to_dict(self) -> dict:
        """Convert to dictionary for JSON storage."""
        return {
            "client_id": self.client_id,
            "access_token": self.access_token,
            "app_id": self.app_id,
            "expiry": self.expiry,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "DhanCredentials":
        """Create from dictionary."""
        return cls(
            client_id=data["client_id"],
            access_token=data["access_token"],
            app_id=data.get("app_id", ""),
            expiry=data.get("expiry"),
        )


def save_credentials(credentials: DhanCredentials) -> None:
    """Atomically save credentials without printing secret material."""
    global _ACTIVE_CREDENTIALS
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        dir=str(TOKEN_FILE.parent),
        prefix=f".{TOKEN_FILE.name}.",
        suffix=".tmp",
        text=True,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(credentials.to_dict(), handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, TOKEN_FILE)
    except Exception:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise
    os.environ["DHAN_CLIENT_ID"] = credentials.client_id
    os.environ["DHAN_ACCESS_TOKEN"] = credentials.access_token
    _ACTIVE_CREDENTIALS = credentials


def token_rejected(token: str) -> bool:
    with _TOKEN_LOCK:
        return token in _REJECTED_TOKENS


def reject_access_token(token: str) -> None:
    with _TOKEN_LOCK:
        _REJECTED_TOKENS.add(token)


def _available_credentials(client_id: str) -> Optional[DhanCredentials]:
    global _ACTIVE_CREDENTIALS
    env = dotenv_values(TOKEN_FILE.parent / ".env")
    candidates = (
        _ACTIVE_CREDENTIALS, load_credentials(),
        DhanCredentials(client_id, (env.get("DHAN_ACCESS_TOKEN") or "").strip()),
        DhanCredentials(client_id, os.getenv("DHAN_ACCESS_TOKEN", "").strip()),
    )
    for credentials in candidates:
        if (credentials is not None and credentials.client_id == client_id
                and credentials.access_token not in _REJECTED_TOKENS
                and inspect_token_state(credentials)[0] not in {TokenState.MISSING, TokenState.EXPIRED}):
            _ACTIVE_CREDENTIALS = credentials
            return credentials
    return None


def _claim_auto_login_slot() -> None:
    global _LAST_AUTO_LOGIN_ATTEMPT
    now = time.monotonic()
    if (_LAST_AUTO_LOGIN_ATTEMPT is not None
            and now - _LAST_AUTO_LOGIN_ATTEMPT < AUTO_LOGIN_COOLDOWN_SECONDS):
        raise AutoLoginCooldownError(AUTO_LOGIN_PAUSE_MESSAGE)
    _LAST_AUTO_LOGIN_ATTEMPT = now


def update_env_token(access_token: str) -> None:
    """Optionally atomically update DHAN_ACCESS_TOKEN in the project .env."""
    if not _env_bool("DHAN_PERSIST_TOKEN_TO_ENV", False):
        return
    env_file = TOKEN_FILE.parent / ".env"
    if not access_token or any(char.isspace() for char in access_token):
        raise ValueError("Invalid access token for .env persistence")
    lines = env_file.read_text(encoding="utf-8").splitlines() if env_file.exists() else []
    replaced = False
    output = []
    for line in lines:
        if re.match(r"^\s*(?:export\s+)?DHAN_ACCESS_TOKEN\s*=", line):
            if not replaced:
                output.append("DHAN_ACCESS_TOKEN=" + access_token)
            replaced = True
        else:
            output.append(line)
    if not replaced:
        output.append("DHAN_ACCESS_TOKEN=" + access_token)

    fd, temp_name = tempfile.mkstemp(
        dir=str(env_file.parent),
        prefix=".env.",
        suffix=".tmp",
        text=True,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("\n".join(output) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, env_file)
    except Exception:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


def load_credentials() -> DhanCredentials | None:
    """Load credentials from token file if exists."""
    if not TOKEN_FILE.exists():
        return None
    try:
        with open(TOKEN_FILE, "r") as f:
            data = json.load(f)
        return DhanCredentials.from_dict(data)
    except (json.JSONDecodeError, KeyError):
        return None


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _decode_jwt_expiry(token: str) -> Optional[datetime]:
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        payload = parts[1]
        payload += "=" * (-len(payload) % 4)
        decoded = base64.urlsafe_b64decode(payload.encode("ascii"))
        claims = json.loads(decoded.decode("utf-8"))
        exp = claims.get("exp")
        if exp is None:
            return None
        return datetime.fromtimestamp(float(exp), tz=timezone.utc)
    except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _parse_expiry(value: object) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        epoch = float(value)
        if epoch >= 100_000_000_000:
            epoch /= 1000
        try:
            return datetime.fromtimestamp(epoch, tz=timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return _parse_expiry(int(text))
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        except ValueError:
            return None
    return None


def inspect_token_state(
    credentials: Optional[DhanCredentials] = None,
    now: Optional[datetime] = None,
    lead_seconds: Optional[int] = None,
) -> tuple[TokenState, Optional[datetime], int]:
    """Inspect local token expiry without exposing token material."""
    if credentials is None:
        token = os.getenv("DHAN_ACCESS_TOKEN", "")
        if not token:
            credentials = load_credentials()
            token = credentials.access_token if credentials else ""
    else:
        token = credentials.access_token
    if not token or token == "YOUR_ACCESS_TOKEN":
        return TokenState.MISSING, None, 0

    expiry = _parse_expiry(credentials.expiry if credentials else None)
    if expiry is None:
        expiry = _decode_jwt_expiry(token)
    if expiry is None:
        return TokenState.UNPARSEABLE_EXP, None, 0

    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    remaining = int((expiry - now).total_seconds())
    if remaining <= 0:
        return TokenState.EXPIRED, expiry, remaining

    try:
        lead = lead_seconds if lead_seconds is not None else int(
            os.getenv("DHAN_TOKEN_REFRESH_LEAD_SECONDS", "1800")
        )
    except ValueError:
        lead = 1800
    if remaining <= lead:
        return TokenState.EXPIRING_SOON, expiry, remaining
    return TokenState.ACTIVE_VALID, expiry, remaining


def _http_json(
    method: str,
    url: str,
    headers: Optional[dict[str, str]] = None,
    payload: Optional[dict] = None,
    timeout: float = 10.0,
) -> tuple[int, dict]:
    return paced_call(url, _unpaced_http_json, method, url, headers, payload, timeout)


def _unpaced_http_json(
    method: str,
    url: str,
    headers: Optional[dict[str, str]] = None,
    payload: Optional[dict] = None,
    timeout: float = 10.0,
) -> tuple[int, dict]:
    global _LAST_AUTO_LOGIN_ATTEMPT
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
    request_headers = {"Accept": "application/json"}
    if payload is not None:
        request_headers["Content-Type"] = "application/json"
    if headers:
        request_headers.update(headers)
    request = Request(url, data=data, headers=request_headers, method=method)
    if urlsplit(url).path.lower() in {"/app/generateaccesstoken", "/v2/renewtoken"}:
        _LAST_AUTO_LOGIN_ATTEMPT = time.monotonic()
    try:
        with urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", response.getcode())
            raw = response.read()
    except HTTPError as error:
        status = error.code
        try:
            with error:
                raw = error.read(65536)
        except (TimeoutError, OSError) as read_error:
            raise TransientAuthError("Dhan authentication response could not be read") from read_error
    except (URLError, TimeoutError, OSError) as error:
        raise TransientAuthError("Dhan authentication network request failed") from error

    try:
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        parsed = {}
    return status, parsed if isinstance(parsed, dict) else {"data": parsed}


def _extract_token_response(parsed: dict) -> tuple[str, Optional[str]]:
    data = parsed.get("data") if isinstance(parsed.get("data"), dict) else parsed
    token = (
        data.get("accessToken")
        or data.get("access_token")
        or parsed.get("accessToken")
        or parsed.get("access_token")
    )
    expiry = (
        data.get("expiryTime")
        or data.get("expiry_time")
        or data.get("exp")
        or parsed.get("expiryTime")
        or parsed.get("expiry_time")
        or parsed.get("exp")
    )
    if not isinstance(token, str) or not token or any(char.isspace() for char in token):
        raise NonRetryableAuthError("Dhan did not return a valid access token")
    return token, str(expiry) if expiry is not None else None


def _response_mentions_expired(parsed: dict) -> bool:
    if not parsed:
        return False
    combined = json.dumps(parsed, ensure_ascii=True).lower()
    return any(
        phrase in combined
        for phrase in (
            "expired",
            "invalid access token",
            "invalid token",
            "token is not active",
        )
    )


def _totp_code(secret: str) -> str:
    padded = secret.strip().replace(" ", "").upper()
    padded += "=" * (-len(padded) % 8)
    try:
        key = base64.b32decode(padded)
    except (base64.binascii.Error, ValueError) as error:
        raise NonRetryableAuthError("DHAN_TOTP_SECRET is not valid Base32") from error
    counter = int(time.time()) // 30
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{binary % 1_000_000:06d}"


def verify_profile(client_id: str, access_token: str) -> dict:
    base_url = os.getenv("DHAN_BASE_URL", "https://api.dhan.co").rstrip("/")
    status, parsed = _http_json(
        "GET",
        base_url + PROFILE_URL,
        headers={
            "access-token": access_token,
            "dhanClientId": client_id,
        },
    )
    if status >= 400:
        if status in {401, 403} or (
            status == 400 and (
                parsed.get("errorCode") == "DH-901" or _response_mentions_expired(parsed)
            )
        ):
            raise ExpiredTokenError(
                "Dhan rejected the token during profile verification; re-authenticate"
            )
        if status == 429 or status >= 500:
            raise TransientAuthError("Dhan profile verification is temporarily unavailable")
        code = parsed.get("errorCode")
        code_suffix = (
            f", {code}" if isinstance(code, str)
            and re.fullmatch(r"DH-\d{3}|8\d{2}", code) else ""
        )
        raise NonRetryableAuthError(
            f"Dhan profile verification failed (HTTP {status}{code_suffix})"
        )
    if str(parsed.get("dhanClientId", "")) != client_id:
        raise NonRetryableAuthError("Dhan profile identity is missing or does not match")
    return parsed


def generate_fresh_token(
    client_id: Optional[str] = None,
    pin: Optional[str] = None,
    totp_code: Optional[str] = None,
) -> DhanCredentials:
    """Serialize token generation and reserve its slot even on HTTP failure."""
    with _TOKEN_LOCK:
        _claim_auto_login_slot()
        return _generate_fresh_token(client_id, pin, totp_code)


def _generate_fresh_token(
    client_id: Optional[str] = None,
    pin: Optional[str] = None,
    totp_code: Optional[str] = None,
) -> DhanCredentials:
    """Generate a fresh access token via TOTP and verify it with profile."""
    client_id = (client_id or os.getenv("DHAN_CLIENT_ID", "")).strip()
    pin = (pin or os.getenv("DHAN_PIN", "")).strip()
    code = (totp_code or "").strip()
    secret = os.getenv("DHAN_TOTP_SECRET", "").strip()

    if not client_id or not pin:
        raise NonRetryableAuthError(
            "DHAN_CLIENT_ID and DHAN_PIN are required for TOTP refresh"
        )
    if not code and secret:
        code = _totp_code(secret)
    if not code:
        code = os.getenv("DHAN_TOTP_CODE", "").strip()
    if not code or len(code) != 6 or not code.isdigit():
        raise NonRetryableAuthError(
            "A 6-digit DHAN_TOTP_CODE is required for TOTP refresh"
        )

    auth_url = os.getenv("DHAN_AUTH_BASE_URL", "https://auth.dhan.co").rstrip("/")
    query = urlencode({
        "dhanClientId": client_id,
        "pin": pin,
        "totp": code,
    })
    status, parsed = _http_json(
        "POST",
        auth_url + GENERATE_TOKEN_URL + "?" + query,
    )
    if status >= 400:
        if status in {401, 403}:
            raise NonRetryableAuthError(
                "Dhan rejected PIN/TOTP credentials; re-authenticate"
            )
        if status == 429 or status >= 500:
            raise TransientAuthError("Dhan token generation is temporarily unavailable")
        raise NonRetryableAuthError(f"Dhan rejected TOTP token generation (HTTP {status})")

    access_token, expiry = _extract_token_response(parsed)
    verify_profile(client_id, access_token)
    credentials = DhanCredentials(
        client_id=client_id,
        access_token=access_token,
        expiry=expiry,
    )
    save_credentials(credentials)
    update_env_token(access_token)
    return credentials


def recover_access_token(
    client_id: str, interactive: bool = False,
    rejected_token: Optional[str] = None,
) -> DhanCredentials:
    global _ACTIVE_CREDENTIALS
    with _TOKEN_LOCK:
        if rejected_token:
            _REJECTED_TOKENS.add(rejected_token)
        credentials = _available_credentials(client_id)
        if credentials is not None:
            return credentials
        if not os.getenv("DHAN_PIN", "").strip() or not (
            os.getenv("DHAN_TOTP_SECRET", "").strip() or os.getenv("DHAN_TOTP_CODE", "").strip()
        ):
            if not interactive:
                raise NonRetryableAuthError(AUTO_LOGIN_PAUSE_MESSAGE)
        credentials = _recover_access_token(client_id, interactive)
        _ACTIVE_CREDENTIALS = credentials
        return credentials


def _recover_access_token(client_id: str, interactive: bool) -> DhanCredentials:
    """Try configured TOTP credentials, then offer bounded secure console login."""
    try:
        return generate_fresh_token(client_id=client_id)
    except (ExpiredTokenError, NonRetryableAuthError):
        if not interactive:
            raise
        print("Automatic login unavailable or rejected. Enter fresh Dhan login details here.")

    for attempt in range(3):
        try:
            pin = getpass.getpass("Dhan PIN (hidden): ").strip()
            code = getpass.getpass("Current TOTP from authenticator (hidden): ").strip()
        except (EOFError, KeyboardInterrupt):
            raise NonRetryableAuthError("Dhan login cancelled") from None
        if not pin or len(code) != 6 or not code.isdigit():
            print("A PIN and a current six-digit TOTP are required.")
            continue
        try:
            return generate_fresh_token(client_id=client_id, pin=pin, totp_code=code)
        except (ExpiredTokenError, NonRetryableAuthError):
            print(f"Dhan rejected the login (attempt {attempt + 1}/3). Check PIN and current TOTP.")
    raise NonRetryableAuthError("Dhan login could not be completed after three attempts")


def renew_active_token(
    credentials: Optional[DhanCredentials] = None,
    now: Optional[datetime] = None,
    opener: Optional[Callable] = None,
) -> DhanCredentials:
    with _TOKEN_LOCK:
        return _renew_active_token(credentials, now, opener)


def _renew_active_token(
    credentials: Optional[DhanCredentials] = None,
    now: Optional[datetime] = None,
    opener: Optional[Callable] = None,
) -> DhanCredentials:
    """Renew an active token with bounded transient retries."""
    del opener  # Reserved for dependency injection; urllib is the current transport.
    credentials = credentials or load_credentials()
    if not credentials:
        raise AuthError("No saved Dhan credentials are available")

    state, _expiry, _remaining = inspect_token_state(credentials, now=now)
    if token_rejected(credentials.access_token):
        raise ExpiredTokenError(AUTO_LOGIN_PAUSE_MESSAGE)
    if state == TokenState.MISSING:
        raise AuthError("Dhan access token is missing")
    if state == TokenState.EXPIRED:
        raise ExpiredTokenError(
            "Dhan access token is expired; RenewToken cannot renew it"
        )

    base_url = os.getenv("DHAN_BASE_URL", "https://api.dhan.co").rstrip("/")
    try:
        max_attempts = int(
            os.getenv("DHAN_TOKEN_REFRESH_MAX_ATTEMPTS", "4")
        )
    except ValueError:
        max_attempts = 4
    max_attempts = max(1, min(max_attempts, 10))

    for attempt in range(max_attempts):
        _claim_auto_login_slot()
        status, parsed = _http_json(
            "GET",
            base_url + RENEW_URL,
            headers={
                "access-token": credentials.access_token,
                "dhanClientId": credentials.client_id,
            },
        )
        if status == 401 or status == 403:
            raise ExpiredTokenError(
                "Dhan rejected the active token; re-authenticate with TOTP or Web login"
            )
        if status == 400 and _response_mentions_expired(parsed):
            raise ExpiredTokenError(
                "Dhan rejected the active token as expired or invalid"
            )
        if status == 429 or status >= 500:
            if attempt + 1 >= max_attempts:
                raise TransientAuthError(
                    "Dhan token renewal remained unavailable after bounded retries"
                )
            base_delay = min(0.25 * (2**attempt), 8.0)
            jitter = random.uniform(0.0, 0.25)
            time.sleep(base_delay + jitter)
            continue
        if status >= 400:
            raise NonRetryableAuthError(
                "Dhan rejected token renewal as a non-retryable request"
            )

        access_token, expiry = _extract_token_response(parsed)
        verify_profile(credentials.client_id, access_token)
        response_data = parsed.get("data")
        if not isinstance(response_data, dict):
            response_data = {}
        response_client = parsed.get("dhanClientId") or response_data.get("dhanClientId")
        if response_client is not None and str(response_client) != credentials.client_id:
            raise NonRetryableAuthError("Dhan renewal identity does not match")
        renewed = DhanCredentials(
            client_id=credentials.client_id,
            access_token=access_token,
            expiry=expiry,
        )
        save_credentials(renewed)
        update_env_token(access_token)
        return renewed

    raise TransientAuthError("Dhan token renewal failed")


def ensure_access_token(
    allow_fresh_totp: bool = False,
    now: Optional[datetime] = None,
) -> DhanCredentials:
    """Single-flight ensure for an active or renewed token."""
    with _TOKEN_LOCK:
        credentials = load_credentials()
        if credentials is None:
            token = os.getenv("DHAN_ACCESS_TOKEN", "").strip()
            client_id = os.getenv("DHAN_CLIENT_ID", "").strip()
            if token and client_id:
                credentials = DhanCredentials(client_id, token)
        if credentials is None:
            if allow_fresh_totp and client_id:
                return generate_fresh_token(client_id=client_id)
            raise AuthError("No Dhan credentials are available")

        state, _expiry, _remaining = inspect_token_state(credentials, now=now)
        if state == TokenState.MISSING and allow_fresh_totp:
            return generate_fresh_token(client_id=credentials.client_id)
        if token_rejected(credentials.access_token):
            if allow_fresh_totp:
                return recover_access_token(
                    credentials.client_id, rejected_token=credentials.access_token,
                )
            raise ExpiredTokenError(AUTO_LOGIN_PAUSE_MESSAGE)
        if state == TokenState.ACTIVE_VALID:
            return credentials
        if state == TokenState.EXPIRED:
            if allow_fresh_totp:
                return generate_fresh_token(
                    client_id=credentials.client_id,
                )
            raise ExpiredTokenError(
                "Dhan access token is expired; re-authenticate through TOTP or Web"
            )
        if state in {TokenState.EXPIRING_SOON, TokenState.UNPARSEABLE_EXP}:
            try:
                return renew_active_token(credentials, now=now)
            except ExpiredTokenError:
                if allow_fresh_totp:
                    return generate_fresh_token(client_id=credentials.client_id)
                raise
        raise AuthError("Dhan token lifecycle state is unknown")


def get_access_token() -> str:
    """
    Get access token from saved credentials or environment variable.

    Returns:
        Access token string

    Raises:
        ValueError: If no token is available
    """
    with _TOKEN_LOCK:
        credentials = _available_credentials(get_client_id())
    if credentials:
        return credentials.access_token

    raise ValueError(
        "No access token found. Run 'python auth.py' to authenticate, "
        "or set DHAN_ACCESS_TOKEN environment variable."
    )


def get_client_id() -> str:
    """
    Get client ID from saved credentials or environment variable.

    Returns:
        Client ID string

    Raises:
        ValueError: If no client ID is available
    """
    env_client_id = os.getenv("DHAN_CLIENT_ID")
    if env_client_id and env_client_id != "YOUR_CLIENT_ID":
        return env_client_id

    credentials = load_credentials()
    if credentials:
        return credentials.client_id

    raise ValueError(
        "No client ID found. Run 'python auth.py' to authenticate, "
        "or set DHAN_CLIENT_ID environment variable."
    )


def get_dhan_context() -> DhanContext:
    """
    Get DhanContext for API initialization.

    Returns:
        DhanContext object for use with dhanhq, MarketFeed, OrderUpdate

    Raises:
        ValueError: If credentials not available
    """
    return create_dhan_context(get_client_id(), get_access_token())


def oauth_login() -> DhanCredentials:
    """
    Perform OAuth browser-based login using DhanLogin.

    Returns:
        DhanCredentials with access token
    """
    print("=" * 60)
    print("DhanHQ OAuth Authentication")
    print("=" * 60)
    print()
    print("Enter your Dhan API credentials (from https://developers.dhan.co/):")
    print()

    client_id = input("Client ID: ").strip()
    if not client_id:
        print("Error: Client ID is required")
        sys.exit(1)

    app_id = input("App ID: ").strip()
    if not app_id:
        print("Error: App ID is required")
        sys.exit(1)

    app_secret = input("App Secret: ").strip()
    if not app_secret:
        print("Error: App Secret is required")
        sys.exit(1)

    print()
    print("-" * 60)
    print("Starting OAuth flow...")
    print()

    # Initialize DhanLogin
    dhan_login = DhanLogin(client_id)

    # Step 1: Generate consent
    print("Step 1: Generating login session...")
    try:
        consent_id = paced_call(
            DhanLogin.AUTH_BASE_URL + "/app/generate-consent",
            dhan_login.generate_login_session, app_id, app_secret,
        )
        print(f"[OK] Consent ID generated: {consent_id}")
    except Exception as e:
        print(f"Error generating login session: {e}")
        sys.exit(1)

    print()
    print("A browser window will open for you to login to Dhan.")
    input("Press Enter to open the browser...")

    # Open browser for login
    login_url = f"https://login.dhan.co/?consent_id={consent_id}"
    webbrowser.open(login_url)

    print()
    print("-" * 60)
    print("After logging in, copy the 'token_id' from the redirect URL.")
    print("The URL will look like: https://yourapp.com/?token_id=XXXXX")
    print("-" * 60)
    print()

    # Step 2: Get token ID from user
    token_id = input("Enter the Token ID from the redirect URL: ").strip()
    if not token_id:
        print("Error: Token ID is required")
        sys.exit(1)

    # Step 3: Exchange token ID for access token
    print()
    print("Step 2: Exchanging Token ID for Access Token...")
    try:
        access_token = paced_call(
            DhanLogin.AUTH_BASE_URL + "/app/consumeApp-consent",
            dhan_login.consume_token_id, token_id, app_id, app_secret,
        )
        print("[OK] Access token obtained successfully!")
    except Exception as e:
        print(f"Error obtaining access token: {e}")
        sys.exit(1)

    # Validate token with user profile
    print()
    print("Step 3: Validating token...")
    try:
        user_info = paced_call(
            DhanLogin.API_BASE_URL + "/profile", dhan_login.user_profile, access_token,
        )
        print(f"[OK] Logged in as: {user_info.get('name', 'Unknown')}")
    except Exception as e:
        print(f"Warning: Could not validate profile: {e}")

    # Create and save credentials
    credentials = DhanCredentials(
        client_id=client_id,
        access_token=access_token,
        app_id=app_id,
    )
    save_credentials(credentials)

    print()
    print("=" * 60)
    print("[OK] Authentication successful!")
    print("=" * 60)
    print()
    print("You can now run the trading bot with: python main.py")
    print()

    return credentials


def totp_login() -> DhanCredentials:
    """
    Perform PIN + TOTP programmatic login using DhanLogin.

    Returns:
        DhanCredentials with access token
    """
    print("=" * 60)
    print("DhanHQ PIN + TOTP Authentication")
    print("=" * 60)
    print()

    client_id = os.getenv("DHAN_CLIENT_ID", "").strip()
    if not client_id:
        client_id = input("Client ID: ").strip()
    if not client_id:
        print("Error: Client ID is required")
        sys.exit(1)

    pin = os.getenv("DHAN_PIN", "").strip()
    if not pin:
        pin = input("PIN: ").strip()
    if not pin:
        print("Error: PIN is required")
        sys.exit(1)

    totp = os.getenv("DHAN_TOTP_CODE", "").strip()
    if not totp:
        totp = input("TOTP (from authenticator app): ").strip()
    if not totp:
        print("Error: TOTP is required")
        sys.exit(1)

    print()
    print("Generating access token...")

    try:
        credentials = generate_fresh_token(
            client_id=client_id,
            pin=pin,
            totp_code=totp,
        )
    except AuthError as error:
        print(f"Error generating token: {redact_sensitive(error)}")
        sys.exit(1)
    except Exception as error:
        print(f"Error generating token: {redact_sensitive(error)}")
        sys.exit(1)

    print()
    print("=" * 60)
    print("[OK] Authentication successful!")
    print("=" * 60)
    print()

    return credentials


def renew_token() -> None:
    """Renew existing access token."""
    credentials = load_credentials()
    if not credentials:
        print("No saved credentials. Run 'python auth.py' first.")
        sys.exit(1)
    try:
        renew_active_token(credentials)
        print("[OK] Token renewed successfully!")
    except ExpiredTokenError as error:
        print(f"Renewal blocked: {redact_sensitive(error)}")
        print("Re-authenticate via 'python auth.py --totp' or the Web OAuth flow.")
        sys.exit(1)
    except AuthError as error:
        print(f"Renewal failed: {redact_sensitive(error)}")
        sys.exit(1)
    except Exception as error:
        print(f"Renewal failed: {redact_sensitive(error)}")
        sys.exit(1)


def clear_credentials() -> None:
    """Remove saved credentials."""
    if TOKEN_FILE.exists():
        TOKEN_FILE.unlink()
        print(f"[OK] Removed {TOKEN_FILE}")
    else:
        print("No saved credentials found.")


def show_status() -> None:
    """Show current authentication status."""
    print("=" * 60)
    print("DhanHQ Authentication Status")
    print("=" * 60)
    print()

    credentials = load_credentials()
    if credentials:
        print("[OK] Authenticated (saved token)")
        print(f"  Token file: {TOKEN_FILE}")
        state, _expiry, remaining = inspect_token_state(credentials)
        print(f"  Status: {state.value}")
        if remaining:
            print(f"  Remaining TTL: {remaining} seconds")
    else:
        env_token = os.getenv("DHAN_ACCESS_TOKEN")
        if env_token and env_token != "YOUR_ACCESS_TOKEN":
            print("[OK] Using environment variable DHAN_ACCESS_TOKEN")
        else:
            print("[X] Not authenticated")
            print()
            print("Run 'python auth.py' for OAuth login")
            print("Run 'python auth.py --totp' for PIN+TOTP login")


def main():
    """Main entry point for CLI."""
    import argparse

    parser = argparse.ArgumentParser(
        description="DhanHQ Authentication (v2.2.0)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python auth.py           # OAuth login (opens browser)
  python auth.py --totp    # PIN + TOTP login
  python auth.py --renew   # Renew existing token
  python auth.py --status  # Check authentication status
  python auth.py --logout  # Remove saved credentials
        """,
    )
    parser.add_argument(
        "--totp", "-t", action="store_true", help="Use PIN + TOTP authentication"
    )
    parser.add_argument(
        "--renew", "-r", action="store_true", help="Renew existing access token"
    )
    parser.add_argument(
        "--status", "-s", action="store_true", help="Show authentication status"
    )
    parser.add_argument(
        "--logout", "-l", action="store_true", help="Remove saved credentials"
    )

    args = parser.parse_args()

    if args.status:
        show_status()
    elif args.logout:
        clear_credentials()
    elif args.renew:
        renew_token()
    elif args.totp:
        totp_login()
    else:
        oauth_login()


if __name__ == "__main__":
    main()
