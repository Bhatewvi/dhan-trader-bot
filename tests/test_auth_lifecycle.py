import base64
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import auth


def _jwt(expiry: datetime) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(
        json.dumps({"exp": int(expiry.timestamp())}).encode()
    ).rstrip(b"=").decode()
    return f"{header}.{payload}.signature"


def test_jwt_expiry_states_are_deterministic():
    now = datetime(2026, 11, 30, 3, 0, tzinfo=timezone.utc)
    credentials = auth.DhanCredentials(
        client_id="client",
        access_token=_jwt(now + timedelta(hours=2)),
    )
    state, expiry, remaining = auth.inspect_token_state(
        credentials,
        now=now,
        lead_seconds=1800,
    )
    assert state == auth.TokenState.ACTIVE_VALID
    assert expiry is not None
    assert remaining == 7200

    expiring = auth.DhanCredentials(
        client_id="client",
        access_token=_jwt(now + timedelta(seconds=900)),
    )
    assert auth.inspect_token_state(
        expiring, now=now, lead_seconds=1800
    )[0] == auth.TokenState.EXPIRING_SOON

    expired = auth.DhanCredentials(
        client_id="client",
        access_token=_jwt(now - timedelta(seconds=1)),
    )
    assert auth.inspect_token_state(expired, now=now)[0] == auth.TokenState.EXPIRED


def test_missing_and_unparseable_states():
    assert auth.inspect_token_state(
        auth.DhanCredentials("client", "")
    )[0] == auth.TokenState.MISSING
    assert auth.inspect_token_state(
        auth.DhanCredentials("client", "opaque-token")
    )[0] == auth.TokenState.UNPARSEABLE_EXP


def test_explicit_credentials_are_checked_instead_of_environment_token(monkeypatch):
    now = datetime(2026, 11, 30, 3, 0, tzinfo=timezone.utc)
    monkeypatch.setenv("DHAN_ACCESS_TOKEN", _jwt(now + timedelta(hours=2)))
    expired = auth.DhanCredentials("client", _jwt(now - timedelta(seconds=1)))
    assert auth.inspect_token_state(expired, now=now)[0] == auth.TokenState.EXPIRED


def test_expired_token_renewal_is_non_retryable(monkeypatch):
    now = datetime(2026, 11, 30, 3, 0, tzinfo=timezone.utc)
    credentials = auth.DhanCredentials(
        client_id="client",
        access_token=_jwt(now - timedelta(seconds=1)),
    )
    calls = []
    monkeypatch.setattr(
        auth,
        "_http_json",
        lambda *args, **kwargs: calls.append((args, kwargs)) or (200, {}),
    )
    with pytest.raises(auth.ExpiredTokenError, match="cannot renew"):
        auth.renew_active_token(credentials, now=now)
    assert calls == []


def test_active_token_renewal_uses_headers_profile_and_persists(monkeypatch):
    now = datetime(2026, 11, 30, 3, 0, tzinfo=timezone.utc)
    credentials = auth.DhanCredentials(
        client_id="client",
        access_token=_jwt(now + timedelta(seconds=900)),
    )
    new_token = _jwt(now + timedelta(hours=12))
    seen = []

    def fake_http(method, url, headers=None, payload=None, timeout=10):
        seen.append((method, url, headers, payload))
        if url.endswith("/v2/RenewToken"):
            return 200, {
                "accessToken": new_token,
                "expiryTime": int((now + timedelta(hours=12)).timestamp()),
                "dhanClientId": "client",
            }
        if url.endswith("/v2/profile"):
            return 200, {"status": "success"}
        raise AssertionError("unexpected URL")

    monkeypatch.setattr(auth, "_http_json", fake_http)
    monkeypatch.setattr(auth, "save_credentials", lambda value: seen.append(("saved", value)))
    monkeypatch.setattr(auth, "update_env_token", lambda value: seen.append(("env", value)))

    renewed = auth.renew_active_token(credentials, now=now)
    assert renewed.access_token == new_token
    assert seen[0][1].endswith("/v2/RenewToken")
    assert seen[0][2] == {
        "access-token": credentials.access_token,
        "dhanClientId": "client",
    }
    assert seen[1][1].endswith("/v2/profile")


def test_renewal_401_is_expired_not_transient(monkeypatch):
    now = datetime(2026, 11, 30, 3, 0, tzinfo=timezone.utc)
    credentials = auth.DhanCredentials(
        client_id="client",
        access_token=_jwt(now + timedelta(hours=1)),
    )
    monkeypatch.setattr(
        auth,
        "_http_json",
        lambda *args, **kwargs: (401, {"error": "expired"}),
    )
    with pytest.raises(auth.ExpiredTokenError):
        auth.renew_active_token(credentials, now=now)


def test_transient_429_is_bounded(monkeypatch):
    now = datetime(2026, 11, 30, 3, 0, tzinfo=timezone.utc)
    credentials = auth.DhanCredentials(
        client_id="client",
        access_token=_jwt(now + timedelta(hours=1)),
    )
    monkeypatch.setenv("DHAN_TOKEN_REFRESH_MAX_ATTEMPTS", "2")
    monkeypatch.setattr(auth, "_http_json", lambda *args, **kwargs: (429, {}))
    monkeypatch.setattr(auth.time, "sleep", lambda _delay: None)
    with pytest.raises(auth.TransientAuthError, match="bounded retries"):
        auth.renew_active_token(credentials, now=now)


def test_totp_generation_and_profile(monkeypatch):
    now = datetime(2026, 11, 30, 3, 0, tzinfo=timezone.utc)
    new_token = _jwt(now + timedelta(hours=12))
    seen = []

    def fake_http(method, url, headers=None, payload=None, timeout=10):
        seen.append((method, url, payload))
        if url.endswith("/app/generateAccessToken"):
            return 200, {"accessToken": new_token, "expiryTime": "12h"}
        if url.endswith("/v2/profile"):
            return 200, {"status": "success"}
        raise AssertionError("unexpected URL")

    monkeypatch.setattr(auth, "_http_json", fake_http)
    monkeypatch.setattr(auth, "save_credentials", lambda value: seen.append(("saved", value)))
    monkeypatch.setattr(auth, "update_env_token", lambda value: seen.append(("env", value)))

    credentials = auth.generate_fresh_token(
        client_id="client",
        pin="123456",
        totp_code="654321",
    )
    assert credentials.access_token == new_token
    assert seen[0][0:2] == ("POST", "https://auth.dhan.co/app/generateAccessToken")
    assert seen[0][2] == {
        "dhanClientId": "client",
        "pin": "123456",
        "totp": "654321",
    }


def test_single_flight_prevents_duplicate_expiring_refresh(monkeypatch):
    now = datetime(2026, 11, 30, 3, 0, tzinfo=timezone.utc)
    credentials = auth.DhanCredentials(
        client_id="client",
        access_token=_jwt(now + timedelta(seconds=300)),
    )
    holder = {"credentials": credentials}
    monkeypatch.setattr(
        auth,
        "load_credentials",
        lambda: holder["credentials"],
    )
    renew_calls = []

    def fake_renew(value, now=None):
        renew_calls.append(value.access_token)
        renewed = auth.DhanCredentials(
            client_id="client",
            access_token=_jwt(now + timedelta(hours=12)),
            expiry=(now + timedelta(hours=12)).isoformat(),
        )
        holder["credentials"] = renewed
        return renewed

    monkeypatch.setattr(auth, "renew_active_token", fake_renew)

    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: auth.ensure_access_token(now=now), range(4)))

    assert len(results) == 4
    assert len(renew_calls) == 1


def test_secret_redaction():
    import os

    os.environ["DHAN_ACCESS_TOKEN"] = "sensitive-access-token"
    os.environ["DHAN_PIN"] = "123456"
    os.environ["DHAN_TOTP_CODE"] = "654321"
    redacted = auth.redact_sensitive(
        "access sensitive-access-token pin 123456 code 654321"
    )
    assert "sensitive-access-token" not in redacted
    assert "123456" not in redacted
    assert "654321" not in redacted
    assert "[REDACTED]" in redacted


def test_env_example_contains_no_real_secret_values():
    text = (Path(__file__).parents[1] / ".env.example").read_text(encoding="utf-8")
    assert "DHAN_CLIENT_ID=" in text
    assert "DHAN_ACCESS_TOKEN=" in text
    assert "DHAN_PIN=" in text
    assert "DHAN_TOTP_SECRET=" in text
    for line in text.splitlines():
        if line.startswith(("DHAN_CLIENT_ID=", "DHAN_ACCESS_TOKEN=", "DHAN_PIN=", "DHAN_TOTP_SECRET=")):
            assert line.count("=") == 1
            assert line.split("=", 1)[1].strip() == ""
