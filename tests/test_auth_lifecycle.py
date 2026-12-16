import base64
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from urllib.error import HTTPError
from unittest.mock import Mock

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


@pytest.mark.parametrize("profile", [{}, {"dhanClientId": "different-client"}])
def test_generation_never_persists_unmatched_profile(monkeypatch, profile):
    http = Mock(side_effect=[(200, {"accessToken": "new-token"}), (200, profile)])
    monkeypatch.setattr(auth, "_http_json", http)
    save = Mock()
    monkeypatch.setattr(auth, "save_credentials", save)
    with pytest.raises(auth.NonRetryableAuthError, match="profile"):
        auth.generate_fresh_token("client", "test-pin", "123456")
    save.assert_not_called()


def test_renewal_never_persists_conflicting_response_identity(monkeypatch):
    credentials = auth.DhanCredentials("client", "active-token")
    http = Mock(side_effect=[
        (200, {"accessToken": "new-token", "dhanClientId": "different-client"}),
        (200, {"dhanClientId": "client"}),
    ])
    monkeypatch.setattr(auth, "_http_json", http)
    save = Mock()
    monkeypatch.setattr(auth, "save_credentials", save)
    with pytest.raises(auth.NonRetryableAuthError, match="identity"):
        auth.renew_active_token(credentials)
    save.assert_not_called()


@pytest.mark.parametrize("existing", [None, ""])
def test_missing_token_can_use_explicitly_enabled_generation(monkeypatch, existing):
    monkeypatch.setenv("DHAN_CLIENT_ID", "client")
    monkeypatch.setattr(
        auth, "load_credentials",
        lambda: None if existing is None else auth.DhanCredentials("client", existing),
    )
    fresh = auth.DhanCredentials("client", "new-token")
    generate = Mock(return_value=fresh)
    monkeypatch.setattr(auth, "generate_fresh_token", generate)
    with pytest.raises(auth.AuthError):
        auth.ensure_access_token()
    assert auth.ensure_access_token(allow_fresh_totp=True) == fresh
    generate.assert_called_once_with(client_id="client")


def test_rejected_token_refresh_is_verified_persisted_and_reused(monkeypatch):
    monkeypatch.setenv("DHAN_CLIENT_ID", "client")
    monkeypatch.setenv("DHAN_ACCESS_TOKEN", "old-token")
    monkeypatch.setenv("DHAN_PIN", "123456")
    monkeypatch.setenv("DHAN_TOTP_CODE", "654321")
    auth.save_credentials(auth.DhanCredentials("client", "old-token"))
    http = Mock(side_effect=[
        (200, {"accessToken": "new-token"}),
        (200, {"dhanClientId": "client"}),
    ])
    monkeypatch.setattr(auth, "_http_json", http)

    fresh = auth.recover_access_token("client", rejected_token="old-token")
    reused = auth.recover_access_token("client", rejected_token="old-token")

    assert fresh.access_token == reused.access_token == "new-token"
    assert auth.load_credentials().access_token == "new-token"
    assert http.call_count == 2
    assert urlsplit(http.call_args_list[0].args[1]).path == "/app/generateAccessToken"
    assert http.call_args_list[1].kwargs["headers"]["access-token"] == "new-token"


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
            return 200, {"dhanClientId": "client"}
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


@pytest.mark.parametrize(("body", "error_type", "message"), [
    (b'{"errorCode":"DH-906","errorMessage":"Invalid Token"}',
     auth.ExpiredTokenError, "re-authenticate"),
    (b'{"errorCode":"DH-901"}', auth.ExpiredTokenError, "re-authenticate"),
    (b'{"errorCode":"DH-906","errorMessage":"private data"}',
     auth.NonRetryableAuthError, "HTTP 400"),
    (b"\xff", auth.NonRetryableAuthError, "HTTP 400"),
])
def test_profile_http_400_classifies_token_rejection_without_leaking_details(
    monkeypatch, body, error_type, message
):
    def reject(request, timeout):
        raise HTTPError(request.full_url, 400, "Bad Request", {}, io.BytesIO(body))

    monkeypatch.setattr(auth, "urlopen", reject)
    with pytest.raises(error_type, match=message) as caught:
        auth.verify_profile("client", "private-token")
    assert "private" not in str(caught.value)


def test_renewal_detects_http_400_invalid_token_response(monkeypatch):
    now = datetime(2026, 11, 30, 3, 0, tzinfo=timezone.utc)
    credentials = auth.DhanCredentials("client", _jwt(now + timedelta(hours=1)))

    def reject(request, timeout):
        raise HTTPError(
            request.full_url, 400, "Bad Request", {},
            io.BytesIO(b'{"errorCode":"DH-906","errorMessage":"Invalid Token"}'),
        )

    monkeypatch.setattr(auth, "urlopen", reject)
    with pytest.raises(auth.ExpiredTokenError, match="expired or invalid"):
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
    with pytest.raises(auth.AutoLoginCooldownError, match="65s"):
        auth.renew_active_token(credentials, now=now)


def test_totp_generation_and_profile(monkeypatch):
    now = datetime(2026, 11, 30, 3, 0, tzinfo=timezone.utc)
    new_token = _jwt(now + timedelta(hours=12))
    seen = []

    def fake_http(method, url, headers=None, payload=None, timeout=10):
        seen.append((method, url, payload))
        if urlsplit(url).path == "/app/generateAccessToken":
            return 200, {"accessToken": new_token, "expiryTime": "12h"}
        if url.endswith("/v2/profile"):
            return 200, {"dhanClientId": "client"}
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
    assert seen[0][0] == "POST"
    assert urlsplit(seen[0][1]).path == "/app/generateAccessToken"
    assert parse_qs(urlsplit(seen[0][1]).query) == {
        "dhanClientId": ["client"],
        "pin": ["123456"],
        "totp": ["654321"],
    }
    assert seen[0][2] is None


def test_totp_http_request_uses_encoded_query_without_json_body(monkeypatch):
    seen = []

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def getcode(self):
            return self.status

        def read(self):
            return b'{"accessToken":"new-token"}'

    def fake_urlopen(request, timeout):
        seen.append(request)
        return Response()

    monkeypatch.setattr(auth, "urlopen", fake_urlopen)
    monkeypatch.setattr(auth, "verify_profile", lambda *_: {})
    monkeypatch.setattr(auth, "save_credentials", lambda _: None)
    monkeypatch.setattr(auth, "update_env_token", lambda _: None)

    auth.generate_fresh_token(client_id="client+id", pin="12&345", totp_code="012345")

    request = seen[0]
    assert request.method == "POST"
    assert request.data is None
    assert parse_qs(urlsplit(request.full_url).query) == {
        "dhanClientId": ["client+id"],
        "pin": ["12&345"],
        "totp": ["012345"],
    }


@pytest.mark.parametrize("explicit_code", [None, "012345"])
def test_totp_request_uses_fresh_secret_or_explicit_code(monkeypatch, explicit_code):
    seen = []

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def getcode(self):
            return self.status

        def read(self):
            return b'{"accessToken":"new-token"}'

    monkeypatch.setattr(auth, "urlopen", lambda request, timeout: seen.append(request) or Response())
    monkeypatch.setattr(auth, "verify_profile", lambda *_: {})
    monkeypatch.setattr(auth, "save_credentials", lambda _: None)
    monkeypatch.setattr(auth, "update_env_token", lambda _: None)
    monkeypatch.setattr(auth, "_totp_code", lambda _: "654321")
    monkeypatch.setenv("DHAN_TOTP_SECRET", "test-secret")
    monkeypatch.setenv("DHAN_TOTP_CODE", "111111")
    auth.generate_fresh_token("client+id", "12&345", explicit_code)
    assert seen[0].method == "POST"
    assert seen[0].data is None
    assert parse_qs(urlsplit(seen[0].full_url).query) == {
        "dhanClientId": ["client+id"], "pin": ["12&345"],
        "totp": [explicit_code or "654321"],
    }


@pytest.mark.parametrize("failure", ["rejected", "cancelled", "transient"])
def test_console_login_is_bounded_and_preserves_transient_errors(monkeypatch, failure):
    generate = Mock(side_effect=auth.NonRetryableAuthError("private rejection"))
    prompts = Mock(return_value="123456")
    if failure == "cancelled":
        prompts.side_effect = EOFError
    elif failure == "transient":
        generate.side_effect = auth.TransientAuthError("temporary")
    monkeypatch.setattr(auth, "generate_fresh_token", generate)
    monkeypatch.setattr(auth.getpass, "getpass", prompts)
    error = auth.TransientAuthError if failure == "transient" else auth.NonRetryableAuthError
    with pytest.raises(error):
        auth.recover_access_token("client", interactive=True)
    assert generate.call_count == (4 if failure == "rejected" else 1)
    assert prompts.call_count == {"rejected": 6, "cancelled": 1, "transient": 0}[failure]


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


def test_env_token_overwrite_deduplicates_and_preserves_other_lines(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_bytes(
        b"# preserved\r\nOTHER=value  \r\nDHAN_ACCESS_TOKEN=old-token\r\n"
        b" export DHAN_ACCESS_TOKEN='other-old-token' \r\n"
        b"DHAN_ACCESS_TOKEN = third-old-token\r\n"
        b"AFTER=keep\r\n"
    )
    monkeypatch.setattr(auth, "TOKEN_FILE", tmp_path / ".dhan_token.json")
    monkeypatch.setenv("DHAN_PERSIST_TOKEN_TO_ENV", "true")
    auth.update_env_token("new-token")
    text = env_file.read_text(encoding="utf-8")
    assert text.count("DHAN_ACCESS_TOKEN=") == 1
    assert "DHAN_ACCESS_TOKEN=new-token\n" in text
    assert b"DHAN_ACCESS_TOKEN=new-token\n" in env_file.read_bytes()
    assert "old-token" not in text
    assert "# preserved\nOTHER=value  \n" in text
    assert "AFTER=keep\n" in text


def test_env_token_overwrite_rejects_newline_injection(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    original = b"DHAN_ACCESS_TOKEN=old-token\nOTHER=keep\n"
    env_file.write_bytes(original)
    monkeypatch.setattr(auth, "TOKEN_FILE", tmp_path / ".dhan_token.json")
    monkeypatch.setenv("DHAN_PERSIST_TOKEN_TO_ENV", "true")
    with pytest.raises(ValueError, match="Invalid access token"):
        auth.update_env_token("new-token\nOTHER=changed")
    assert env_file.read_bytes() == original


@pytest.mark.parametrize("token", ["new-token\r\n", "new token", 123])
def test_invalid_token_response_is_rejected_before_persistence(token):
    with pytest.raises(auth.NonRetryableAuthError, match="valid access token"):
        auth._extract_token_response({"accessToken": token})
