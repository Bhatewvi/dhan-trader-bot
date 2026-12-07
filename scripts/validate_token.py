"""Operator-run token refresh and multi-index PAPER preflight."""

import argparse
import errno
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from dotenv import dotenv_values

if __package__:
    from . import paper_preflight as preflight
else:
    import paper_preflight as preflight


class ValidationError(RuntimeError):
    """A safe, non-sensitive validation failure."""


def _write_state(path, state):
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".dhan-auth-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _read_state(path):
    try:
        with path.open(encoding="utf-8") as handle:
            state = json.load(handle)
    except FileNotFoundError:
        return {}
    except (ValueError, UnicodeError):
        raise ValidationError("Invalid shared authentication state; repair it before retrying") from None
    if not isinstance(state, dict) or state.get("version") != 1:
        raise ValidationError("Invalid shared authentication state; repair it before retrying")
    attempted = state.get("attempted_at")
    monotonic_attempted = state.get("attempted_monotonic")
    if (not isinstance(attempted, (int, float)) or isinstance(attempted, bool)
            or not math.isfinite(attempted) or attempted < 0
            or not isinstance(monotonic_attempted, (int, float))
            or isinstance(monotonic_attempted, bool)
            or not math.isfinite(monotonic_attempted) or monotonic_attempted < 0
            or state.get("status") not in {"attempting", "success"}):
        raise ValidationError("Invalid shared authentication state; repair it before retrying")
    token = state.get("access_token")
    expiry = state.get("expiry")
    rejected = state.get("rejected_digest")
    completed = state.get("completed_at")
    if ((token is not None and (not isinstance(token, str) or not token
                                or any(char.isspace() for char in token)))
            or (expiry is not None and not isinstance(expiry, str))
            or (completed is not None and (
                not isinstance(completed, (int, float)) or isinstance(completed, bool)
                or not math.isfinite(completed) or completed < 0
            ))
            or (rejected is not None and (
                not isinstance(rejected, str) or re.fullmatch(r"[0-9a-f]{64}", rejected) is None
            ))):
        raise ValidationError("Invalid shared authentication state; repair it before retrying")
    return state


def _token_digest(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def refresh_token(client_id, local_token, directory, auth, limiter, env_file=None):
    """Single-flight refresh for this operator check, never for a trading hot path."""
    digest = _token_digest(client_id)
    state_path = directory / f"dhan_auth_{digest}.json"
    lock_path = directory / "dhan_auth.lock"
    with lock_path.open("a+b") as handle:
        try:
            limiter._lock(handle)
        except OSError as error:
            if error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise ValidationError("Another token validation is running; retry later") from None
            raise
        try:
            local_modified_at = None
            if env_file is not None:
                try:
                    before = env_file.stat()
                except FileNotFoundError:
                    before = None
                if before is not None:
                    values = dotenv_values(env_file)
                    try:
                        after = env_file.stat()
                    except FileNotFoundError:
                        raise ValidationError("Local credential file changed; retry validation") from None
                    if ((before.st_ino, before.st_size, before.st_mtime_ns)
                            != (after.st_ino, after.st_size, after.st_mtime_ns)):
                        raise ValidationError("Local credential file changed; retry validation")
                    if values.get("DHAN_CLIENT_ID") and values["DHAN_CLIENT_ID"].strip() != client_id:
                        raise ValidationError("Local client configuration changed; retry validation")
                    for key in ("DHAN_PIN", "DHAN_TOTP_SECRET", "DHAN_TOTP_CODE", "DHAN_SHARED_LOCK_DIR"):
                        if values.get(key) and values[key].strip() != os.getenv(key, "").strip():
                            raise ValidationError("Local authentication configuration changed; retry validation")
                    if values.get("DHAN_ACCESS_TOKEN"):
                        local_token = values["DHAN_ACCESS_TOKEN"].strip()
                        local_modified_at = after.st_mtime
            state = _read_state(state_path)
            now = time.time()
            monotonic_now = time.monotonic()
            attempted = state.get("attempted_at", 0)
            if attempted > now + 5:
                raise ValidationError("Shared authentication clock is invalid; retry after correction")
            if local_modified_at is not None and local_modified_at > now + 5:
                raise ValidationError("Local credential file timestamp is in the future")
            monotonic_elapsed = monotonic_now - state.get("attempted_monotonic", 0)
            elapsed = monotonic_elapsed if monotonic_elapsed >= 0 else now - attempted
            recent = bool(state) and elapsed < auth.AUTO_LOGIN_COOLDOWN_SECONDS
            shared_token = state.get("access_token")

            def adopt_local_token():
                if any(char.isspace() for char in local_token):
                    raise ValidationError("Access token has invalid whitespace; correct the configured token")
                saved = auth.load_credentials()
                credentials = (
                    saved if saved and saved.client_id == client_id
                    and saved.access_token == local_token
                    else auth.DhanCredentials(client_id, local_token)
                )
                if auth.inspect_token_state(credentials)[0] == auth.TokenState.EXPIRED:
                    raise ValidationError("Updated token is expired")
                auth.verify_profile(client_id, local_token)
                auth.save_credentials(credentials)
                auth.update_env_token(local_token)
                state.update(status="success", access_token=local_token,
                             expiry=credentials.expiry, rejected_digest=None,
                             completed_at=time.time())
                _write_state(state_path, state)
                return "manual_verified"

            if recent:
                if state.get("status") != "success" or not isinstance(shared_token, str) or not shared_token:
                    rejected_digest = state.get("rejected_digest")
                    if (rejected_digest and local_token
                            and _token_digest(local_token) != rejected_digest
                            and local_modified_at is not None and local_modified_at > attempted
                            and not any(char.isspace() for char in local_token)):
                        return adopt_local_token()
                    raise ValidationError("Authentication cooldown active; retry after 65 seconds")
                credentials = auth.DhanCredentials(client_id, shared_token, expiry=state.get("expiry"))
                if auth.inspect_token_state(credentials)[0] == auth.TokenState.EXPIRED:
                    raise ValidationError("Shared token expired; retry after the authentication cooldown")
                try:
                    auth.verify_profile(client_id, shared_token)
                except auth.ExpiredTokenError:
                    state.update(status="attempting", rejected_digest=_token_digest(shared_token))
                    _write_state(state_path, state)
                    raise ValidationError(
                        "Shared token rejected; configure PIN/TOTP and retry after the cooldown"
                    ) from None
                auth.save_credentials(credentials)
                auth.update_env_token(shared_token)
                return "shared_reused"

            saved = auth.load_credentials()
            if isinstance(shared_token, str) and shared_token:
                credentials = auth.DhanCredentials(client_id, shared_token, expiry=state.get("expiry"))
            elif (saved and saved.client_id == client_id
                  and (not local_token or saved.access_token == local_token)):
                credentials = saved
            else:
                credentials = auth.DhanCredentials(client_id, local_token)

            if credentials.access_token and any(char.isspace() for char in credentials.access_token):
                raise ValidationError("Access token has invalid whitespace; correct the configured token")
            state = {
                "version": 1,
                "attempted_at": now,
                "attempted_monotonic": monotonic_now,
                "status": "attempting",
                "access_token": shared_token,
                "expiry": state.get("expiry"),
                "rejected_digest": state.get("rejected_digest"),
            }
            _write_state(state_path, state)
            token_state = auth.inspect_token_state(credentials)[0]
            rejected = (
                bool(credentials.access_token)
                and state["rejected_digest"] == _token_digest(credentials.access_token)
            )
            if token_state in (auth.TokenState.MISSING, auth.TokenState.EXPIRED) or rejected:
                if not os.getenv("DHAN_PIN", "").strip() or not (
                    os.getenv("DHAN_TOTP_SECRET", "").strip()
                    or os.getenv("DHAN_TOTP_CODE", "").strip()
                ):
                    raise ValidationError("Token missing or expired; configure PIN and TOTP or update the token")
                credentials = auth.generate_fresh_token(client_id=client_id)
                action = "generated"
            else:
                try:
                    credentials = auth.renew_active_token(credentials)
                except auth.ExpiredTokenError:
                    state["rejected_digest"] = _token_digest(credentials.access_token)
                    _write_state(state_path, state)
                    raise ValidationError(
                        "Token rejected; configure PIN/TOTP and retry after the 65-second cooldown"
                    ) from None
                action = "renewed"
            state.update(
                status="success", access_token=credentials.access_token,
                expiry=credentials.expiry, rejected_digest=None, completed_at=time.time(),
            )
            _write_state(state_path, state)
            return action
        finally:
            limiter._lock(handle, unlock=True)


def worker(expected, probe=False, expected_directory=None):
    root = preflight.WORKSPACES[expected]
    sys.path.insert(0, str(root))
    os.environ["LOG_FILE"] = os.devnull
    try:
        values = dotenv_values(root / ".env")
        for key in ("DHAN_CLIENT_ID", "DHAN_ACCESS_TOKEN", "DHAN_PIN",
                    "DHAN_TOTP_SECRET", "DHAN_TOTP_CODE", "DHAN_SHARED_LOCK_DIR"):
            if values.get(key):
                os.environ[key] = values[key].strip()
        import config
        import auth
        import paper_live
        import dhan_rate_limiter

        preflight.check_guards(config, expected)
        segment = "BSE_FNO" if expected == "SENSEX" else "NSE_FNO"
        if (getattr(config, "OPTION_EXCHANGE_SEGMENT", segment) != segment
                or getattr(config, "FUTURES_EXCHANGE_SEGMENT", segment) != segment):
            raise ValidationError("Configured derivatives segment does not match the index")
        directory = preflight.shared_directory()
        directory_key = os.path.normcase(str(directory))
        if expected_directory is not None and directory_key != expected_directory:
            raise ValidationError("Shared lock directory changed; token refresh blocked")
        if probe:
            return {"ok": True, "directory": directory_key}
        try:
            client_id = auth.get_client_id()
        except ValueError:
            raise ValidationError("Dhan client ID missing; configure credentials before retrying") from None
        local_token = os.getenv("DHAN_ACCESS_TOKEN", "").strip()
        os.environ["DHAN_PERSIST_TOKEN_TO_ENV"] = "true"
        try:
            action = refresh_token(
                client_id, local_token, directory, auth, dhan_rate_limiter, root / ".env",
            )
        except auth.AutoLoginCooldownError:
            raise ValidationError("Authentication cooldown active; retry after 65 seconds") from None
        except auth.ExpiredTokenError:
            raise ValidationError("Token rejected; configure PIN/TOTP or update the token") from None
        except auth.NonRetryableAuthError:
            raise ValidationError("Authentication rejected or profile mismatch; check credentials") from None
        except auth.TransientAuthError:
            raise ValidationError("Authentication service unavailable; retry after the cooldown") from None
        result = preflight.run_checks(
            expected, config, auth, paper_live, dhan_rate_limiter,
            preflight.datetime.now(preflight.IST).date(),
        )
        result["token_action"] = action
        return result
    except (ValidationError, preflight.PreflightError) as error:
        return {"ok": False, "error": str(error)}
    except Exception as error:  # noqa: BLE001 - prevent vendor errors from exposing credentials
        return {"ok": False, "error": f"Authentication or readiness failed ({type(error).__name__})"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", choices=tuple(preflight.WORKSPACES), help=argparse.SUPPRESS)
    parser.add_argument("--probe", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--directory", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.worker and not args.probe and args.directory is None:
        parser.error("worker refresh requires a preflight-verified shared directory")
    if args.worker:
        result = worker(args.worker, probe=args.probe, expected_directory=args.directory)
        print(json.dumps(result), flush=True)
        return 0 if result["ok"] else 1

    print("Token validation: PAPER only; no orders or trading workers.", flush=True)
    def run_worker(name, root, extra):
        try:
            process = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), "--worker", name, *extra],
                cwd=root, capture_output=True, text=True, timeout=180, check=False,
            )
            result = json.loads(process.stdout.splitlines()[-1])
            if (not isinstance(result, dict) or not isinstance(result.get("ok"), bool)
                    or (result["ok"] and not isinstance(result.get("directory"), str))
                    or (result["ok"] and "--probe" not in extra
                        and result.get("token_action") not in {
                            "renewed", "generated", "shared_reused", "manual_verified",
                        })
                    or (process.returncode != 0 and result["ok"])):
                raise ValueError("Invalid worker result")
        except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
            result = {"ok": False, "error": "Workspace validation could not complete"}
        return result

    probes = {
        name: run_worker(name, root, ["--probe"])
        for name, root in preflight.WORKSPACES.items()
    }
    directories = {result["directory"] for result in probes.values() if result.get("ok")}
    if not all(result["ok"] for result in probes.values()) or len(directories) != 1:
        for name, result in probes.items():
            reason = result.get("error", "Shared configuration mismatch; refresh skipped")
            print(f"[FAIL] {name}: {reason}", flush=True)
        print("FAIL: token refresh skipped; check PAPER guards and shared lock directory.")
        return 1

    directory = next(iter(directories))
    results = {
        name: run_worker(name, root, ["--directory", directory])
        for name, root in preflight.WORKSPACES.items()
    }
    for name, result in results.items():
        if result["ok"] and result["directory"] != directory:
            result = {"ok": False, "error": "Shared lock directory changed during validation"}
            results[name] = result
        if result["ok"]:
            print(f"[PASS] {name}: token={result['token_action']}; profile, funds, master and option chain",
                  flush=True)
        else:
            print(f"[FAIL] {name}: {result.get('error', 'Validation failed')}", flush=True)
    if all(result["ok"] for result in results.values()):
        print("PASS: shared lock directory matches; quote freshness and fills remain UNVERIFIED.")
        return 0
    print("FAIL: token validation, readiness, or shared lock directory mismatch.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
