import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import auth
import dhan_rate_limiter
from scripts import validate_token


@pytest.fixture
def credentials(monkeypatch, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(auth, "TOKEN_FILE", project / ".dhan_token.json")
    monkeypatch.setenv("DHAN_CLIENT_ID", "test-client")
    monkeypatch.setenv("DHAN_ACCESS_TOKEN", "stale-shell-token")
    monkeypatch.setenv("DHAN_PERSIST_TOKEN_TO_ENV", "true")
    env_file = project / ".env"
    env_file.write_bytes(
        b"# keep\r\nDHAN_ACCESS_TOKEN=old-token\r\n"
        b"export DHAN_ACCESS_TOKEN='old-token'\r\nOTHER=value\r\n"
    )
    directory = tmp_path / "shared"
    directory.mkdir()
    return project, env_file, directory


def test_renewal_atomically_updates_env_and_shared_state_and_reuses_it(
    monkeypatch, tmp_path, credentials,
):
    project, env_file, directory = credentials
    calls = []

    def http(method, url, headers=None, payload=None, timeout=10):
        calls.append((method, url, headers))
        if url.endswith("/v2/RenewToken"):
            return 200, {"accessToken": "new-token", "expiryTime": "2099-01-01T00:00:00Z"}
        return 200, {"dhanClientId": "test-client"}

    monkeypatch.setattr(auth, "_http_json", http)
    assert validate_token.refresh_token(
        "test-client", "stale-shell-token", directory, auth, dhan_rate_limiter, env_file,
    ) == "renewed"
    content = env_file.read_text(encoding="utf-8")
    state_path = directory / f"dhan_auth_{validate_token._token_digest('test-client')}.json"
    state_content = state_path.read_text(encoding="utf-8")
    assert content.count("DHAN_ACCESS_TOKEN=") == 1
    assert "DHAN_ACCESS_TOKEN=new-token\n" in content
    assert b"DHAN_ACCESS_TOKEN=new-token\n" in env_file.read_bytes()
    assert "old-token" not in content and "# keep\n" in content and "OTHER=value\n" in content
    assert "old-token" not in state_content and json.loads(state_content)["access_token"] == "new-token"
    assert os.environ["DHAN_ACCESS_TOKEN"] == "new-token"
    assert calls[0][0] == "GET" and calls[0][2]["access-token"] == "old-token"

    second = tmp_path / "second"
    second.mkdir()
    (second / ".env").write_text("DHAN_ACCESS_TOKEN=other-old-token\n", encoding="utf-8")
    monkeypatch.setattr(auth, "TOKEN_FILE", second / ".dhan_token.json")
    assert validate_token.refresh_token("test-client", "other-old-token", directory, auth, dhan_rate_limiter) == "shared_reused"
    assert (second / ".env").read_text(encoding="utf-8") == "DHAN_ACCESS_TOKEN=new-token\n"
    assert sum(url.endswith("/v2/RenewToken") for _, url, _ in calls) == 1


def test_newer_local_file_does_not_replace_successful_shared_token(monkeypatch, credentials):
    _, env_file, directory = credentials
    calls = []

    def http(method, url, headers=None, payload=None, timeout=10):
        calls.append(url)
        if url.endswith("/v2/RenewToken"):
            return 200, {"accessToken": "new-token", "expiryTime": "2099-01-01T00:00:00Z"}
        return 200, {"dhanClientId": "test-client"}

    monkeypatch.setattr(auth, "_http_json", http)
    validate_token.refresh_token("test-client", "old-token", directory, auth, dhan_rate_limiter)
    state_path = directory / f"dhan_auth_{validate_token._token_digest('test-client')}.json"
    completed = json.loads(state_path.read_text(encoding="utf-8"))["completed_at"]
    env_file.write_text("DHAN_ACCESS_TOKEN=old-token\nOTHER=updated\n", encoding="utf-8")
    os.utime(env_file, (completed + 1, completed + 1))
    assert validate_token.refresh_token(
        "test-client", "stale-shell-token", directory, auth, dhan_rate_limiter, env_file,
    ) == "shared_reused"
    assert json.loads(state_path.read_text(encoding="utf-8"))["access_token"] == "new-token"
    assert env_file.read_text(encoding="utf-8") == "DHAN_ACCESS_TOKEN=new-token\nOTHER=updated\n"
    assert os.environ["DHAN_ACCESS_TOKEN"] == "new-token"
    assert sum(url.endswith("/v2/RenewToken") for url in calls) == 1


def test_expired_token_generates_new_token_without_renewal(monkeypatch, credentials):
    _, env_file, directory = credentials
    auth.save_credentials(auth.DhanCredentials("test-client", "old-token", expiry="2000-01-01"))
    monkeypatch.setenv("DHAN_PIN", "test-pin")
    monkeypatch.setenv("DHAN_TOTP_CODE", "123456")
    calls = []

    def http(method, url, headers=None, payload=None, timeout=10):
        calls.append((method, url))
        if "/app/generateAccessToken?" in url:
            return 200, {"accessToken": "new-token", "expiryTime": "2099-01-01T00:00:00Z"}
        return 200, {"dhanClientId": "test-client"}

    monkeypatch.setattr(auth, "_http_json", http)
    assert validate_token.refresh_token("test-client", "old-token", directory, auth, dhan_rate_limiter) == "generated"
    assert calls[0][0] == "POST" and "/app/generateAccessToken?" in calls[0][1]
    assert all(not url.endswith("/v2/RenewToken") for _, url in calls)
    assert "DHAN_ACCESS_TOKEN=new-token\n" in env_file.read_text(encoding="utf-8")


def test_rejected_token_waits_for_cooldown_before_generation(monkeypatch, credentials):
    _, _, directory = credentials
    monkeypatch.setenv("DHAN_PIN", "test-pin")
    monkeypatch.setenv("DHAN_TOTP_CODE", "123456")
    clock = [1000.0]
    monkeypatch.setattr(validate_token.time, "time", lambda: clock[0])
    monkeypatch.setattr(auth.time, "monotonic", lambda: clock[0])
    calls = []

    def http(method, url, headers=None, payload=None, timeout=10):
        calls.append((method, url))
        if url.endswith("/v2/RenewToken"):
            return 401, {}
        if "/app/generateAccessToken?" in url:
            return 200, {"accessToken": "new-token", "expiryTime": "2099-01-01T00:00:00Z"}
        return 200, {"dhanClientId": "test-client"}

    monkeypatch.setattr(auth, "_http_json", http)
    with pytest.raises(validate_token.ValidationError, match="rejected"):
        validate_token.refresh_token("test-client", "old-token", directory, auth, dhan_rate_limiter)
    with pytest.raises(validate_token.ValidationError, match="cooldown"):
        validate_token.refresh_token("test-client", "old-token", directory, auth, dhan_rate_limiter)
    assert len(calls) == 1
    clock[0] += 65
    validate_token.refresh_token("test-client", "old-token", directory, auth, dhan_rate_limiter)
    assert [method for method, _ in calls] == ["GET", "POST", "GET"]


def test_manually_replaced_token_can_recover_during_cooldown(monkeypatch, credentials):
    _, env_file, directory = credentials
    calls = []

    def http(method, url, headers=None, payload=None, timeout=10):
        calls.append(url)
        if url.endswith("/v2/RenewToken"):
            return 401, {}
        return 200, {"dhanClientId": "test-client"}

    monkeypatch.setattr(auth, "_http_json", http)
    with pytest.raises(validate_token.ValidationError, match="rejected"):
        validate_token.refresh_token("test-client", "old-token", directory, auth, dhan_rate_limiter)
    state_path = directory / f"dhan_auth_{validate_token._token_digest('test-client')}.json"
    attempted = json.loads(state_path.read_text(encoding="utf-8"))["attempted_at"]
    env_file.write_text("DHAN_ACCESS_TOKEN=manual-token\n", encoding="utf-8")
    os.utime(env_file, (attempted + 1, attempted + 1))
    assert validate_token.refresh_token(
        "test-client", "stale-shell-token", directory, auth, dhan_rate_limiter, env_file,
    ) == "manual_verified"
    assert calls[-1].endswith("/v2/profile")
    assert os.environ["DHAN_ACCESS_TOKEN"] == "manual-token"


def test_wall_clock_jump_does_not_bypass_shared_cooldown(monkeypatch, credentials):
    _, _, directory = credentials
    clock = {"wall": 1000.0, "monotonic": 10.0}
    monkeypatch.setattr(validate_token.time, "time", lambda: clock["wall"])
    monkeypatch.setattr(validate_token.time, "monotonic", lambda: clock["monotonic"])
    http = Mock(return_value=(401, {}))
    monkeypatch.setattr(auth, "_http_json", http)
    with pytest.raises(validate_token.ValidationError, match="rejected"):
        validate_token.refresh_token("test-client", "old-token", directory, auth, dhan_rate_limiter)
    clock.update(wall=4600.0, monotonic=11.0)
    with pytest.raises(validate_token.ValidationError, match="cooldown"):
        validate_token.refresh_token("test-client", "old-token", directory, auth, dhan_rate_limiter)
    http.assert_called_once()


def test_expired_token_without_login_fails_without_network(monkeypatch, credentials):
    _, _, directory = credentials
    auth.save_credentials(auth.DhanCredentials("test-client", "old-token", expiry="2000-01-01"))
    http = Mock()
    monkeypatch.setattr(auth, "_http_json", http)
    with pytest.raises(validate_token.ValidationError, match="configure PIN and TOTP"):
        validate_token.refresh_token("test-client", "old-token", directory, auth, dhan_rate_limiter)
    http.assert_not_called()


def test_shared_auth_lock_rejects_concurrent_process(credentials):
    _, _, directory = credentials
    code = (
        "import sys; from pathlib import Path; import dhan_rate_limiter as limiter; "
        "f=(Path(sys.argv[1])/'dhan_auth.lock').open('a+b'); limiter._lock(f); "
        "print('READY',flush=True); sys.stdin.readline(); limiter._lock(f,unlock=True); f.close()"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", code, str(directory)], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        assert process.stdout.readline().strip() == "READY"
        with pytest.raises(validate_token.ValidationError, match="Another token validation"):
            validate_token.refresh_token("test-client", "old-token", directory, auth, dhan_rate_limiter)
    finally:
        process.communicate(input="\n", timeout=10)
    assert process.returncode == 0


@pytest.mark.parametrize("index,segment", [
    ("BANKNIFTY", "NSE_FNO"), ("NIFTY", "NSE_FNO"), ("SENSEX", "BSE_FNO"),
])
def test_worker_validates_paper_guards_and_each_index(monkeypatch, tmp_path, index, segment):
    root = tmp_path / index
    root.mkdir()
    monkeypatch.setitem(validate_token.preflight.WORKSPACES, index, root)
    monkeypatch.setattr(sys, "path", list(sys.path))
    config = SimpleNamespace(
        TRADING_MODE="PAPER", PAPER_TRADING=True, LIVE_TRADING_MODE=False,
        ALLOW_LIVE_ORDERS=False, LIVE_FEED_VALIDATED=False,
        LIVE_ORDER_GUARD_VALIDATED=False, INDEX_SYMBOL=index, INDEX_EXCHANGE_SEGMENT="IDX_I",
        OPTION_EXCHANGE_SEGMENT=segment, FUTURES_EXCHANGE_SEGMENT=segment,
    )
    monkeypatch.setitem(sys.modules, "config", config)
    monkeypatch.setitem(sys.modules, "paper_live", SimpleNamespace())
    monkeypatch.setenv("DHAN_SHARED_LOCK_DIR", str(tmp_path))
    monkeypatch.setenv("PAPER_TRADING", "true")
    monkeypatch.setenv("DHAN_CLIENT_ID", "test-client")
    monkeypatch.setenv("DHAN_ACCESS_TOKEN", "old-token")
    refresh = Mock(return_value="renewed")
    monkeypatch.setattr(validate_token, "refresh_token", refresh)
    check = Mock(return_value={"ok": True, "directory": str(tmp_path)})
    monkeypatch.setattr(validate_token.preflight, "run_checks", check)
    result = validate_token.worker(index)
    assert result["ok"], result
    refresh.assert_called_once()
    assert check.call_args.args[0] == index
    config.ALLOW_LIVE_ORDERS = True
    assert not validate_token.worker(index)["ok"]
    refresh.assert_called_once()


def test_parent_prints_each_index_and_excludes_secrets(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(validate_token.preflight, "WORKSPACES", {
        name: tmp_path for name in ("BANKNIFTY", "NIFTY", "SENSEX")
    })
    def run(args, **kwargs):
        result = {"ok": True, "directory": "shared", "token_action": "renewed"}
        return SimpleNamespace(returncode=0, stdout=json.dumps(result), stderr="private-token")
    monkeypatch.setattr(validate_token.subprocess, "run", run)
    assert validate_token.main([]) == 0
    output = capsys.readouterr().out
    assert all(f"[PASS] {name}" in output for name in ("BANKNIFTY", "NIFTY", "SENSEX"))
    assert "private-token" not in output


def test_parent_checks_shared_directory_before_any_refresh(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(validate_token.preflight, "WORKSPACES", {
        name: tmp_path for name in ("BANKNIFTY", "NIFTY", "SENSEX")
    })
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        name = args[args.index("--worker") + 1]
        result = {"ok": True, "directory": name}
        return SimpleNamespace(returncode=0, stdout=json.dumps(result))

    monkeypatch.setattr(validate_token.subprocess, "run", run)
    assert validate_token.main([]) == 1
    assert len(calls) == 3 and all("--probe" in args for args in calls)
    assert capsys.readouterr().out.count("[FAIL]") == 3


def test_invalid_shared_state_fails_closed(monkeypatch, credentials):
    _, _, directory = credentials
    state_path = directory / f"dhan_auth_{validate_token._token_digest('test-client')}.json"
    state_path.write_text('{"version":1,"attempted_at":NaN,"status":"success"}', encoding="utf-8")
    http = Mock()
    monkeypatch.setattr(auth, "_http_json", http)
    with pytest.raises(validate_token.ValidationError, match="Invalid shared authentication state"):
        validate_token.refresh_token("test-client", "old-token", directory, auth, dhan_rate_limiter)
    http.assert_not_called()
