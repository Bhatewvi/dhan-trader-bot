"""User-wide Dhan REST serialization, pacing and safe transport recovery."""

import errno
import json
import math
import os
import random
import tempfile
import threading
import time
from contextlib import contextmanager
from http.client import IncompleteRead
from pathlib import Path
from urllib.parse import urlsplit

import requests
from dhanhq import DhanContext
from dhanhq.dhan_http import DhanHTTP
from urllib3.exceptions import ProtocolError, TimeoutError as Urllib3TimeoutError

if os.name == "nt":
    import msvcrt
else:
    import fcntl

INTERVALS = {"quote": 1.15, "chain": 3.15, "data": 0.25, "orders": 0.15, "other": 0.15}
CHAIN_GLOBAL_INTERVAL = 0.81
_THREAD_LOCK = threading.Lock()


def endpoint_bucket(url):
    path = urlsplit(url).path.lower().removeprefix("/v2").strip("/")
    if path.startswith("marketfeed"):
        return "quote"
    if path.startswith("optionchain"):
        return "chain"
    if path.startswith("charts"):
        return "data"
    if path.startswith(("orders", "super/orders", "forever/orders")):
        return "orders"
    return "other"


def pacing_bucket(url, kwargs=None):
    bucket = endpoint_bucket(url)
    if bucket != "chain":
        return bucket
    request_kwargs = kwargs or {}
    payload = request_kwargs.get("json")
    if not isinstance(payload, dict):
        body = request_kwargs.get("data")
        if isinstance(body, (str, bytes, bytearray)):
            try:
                payload = json.loads(body)
            except (TypeError, ValueError):
                return bucket
    if not isinstance(payload, dict):
        return bucket
    underlying = payload.get("UnderlyingScrip")
    segment = payload.get("UnderlyingSeg")
    if (
        isinstance(underlying, (int, str)) and not isinstance(underlying, bool)
        and str(underlying).strip().isascii() and str(underlying).strip().isdigit()
        and isinstance(segment, str) and segment.strip()
    ):
        return f"chain:{segment.strip().upper()}:{int(str(underlying).strip())}"
    return bucket


def _lock(handle, unlock=False):
    handle.seek(0)
    if os.name == "nt":
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK if unlock else msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN if unlock else fcntl.LOCK_EX | fcntl.LOCK_NB)


class RequestPacer:
    def __init__(self, directory, bucket):
        self.directory = directory
        self.bucket = bucket
        self.path = directory / "dhan_rate_state.json"
        try:
            self.state = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise RuntimeError("Missing Dhan shared rate state; requests blocked") from None
        except (ValueError, UnicodeError):
            raise RuntimeError("Invalid Dhan shared rate state; requests blocked") from None
        if not isinstance(self.state, dict):
            raise RuntimeError("Invalid Dhan shared rate state; requests blocked")
        for value in self.state.values():
            if not isinstance(value, dict) or any(
                not isinstance(value.get(key), (int, float))
                or isinstance(value[key], bool)
                or not math.isfinite(value[key]) or value[key] < 0
                for key in ("monotonic", "epoch")
            ):
                raise RuntimeError("Invalid Dhan shared rate state; requests blocked")

    def delay(self):
        is_chain = self.bucket == "chain" or self.bucket.startswith("chain:")
        if is_chain:
            relevant = self.state.items()
        else:
            previous = self.state.get(self.bucket)
            relevant = ((self.bucket, previous),) if previous is not None else ()
        delay = 0.0
        for key, previous in relevant:
            if is_chain:
                if key != "chain" and not key.startswith("chain:"):
                    continue
                same_scrip = key == self.bucket or key.startswith(self.bucket + ":")
                interval = INTERVALS["chain"] if (
                    self.bucket == "chain" or key == "chain" or same_scrip
                ) else CHAIN_GLOBAL_INTERVAL
            elif key == self.bucket:
                interval = INTERVALS[self.bucket]
            else:
                continue
            elapsed = time.monotonic() - previous["monotonic"]
            if elapsed < 0:
                elapsed = time.time() - previous["epoch"]
            delay = max(delay, interval - max(0.0, elapsed))
        return max(0.0, delay)

    def wait(self):
        if self.delay() > 0:
            raise RuntimeError("Dhan pacing slot was not available")
        self.record()

    def record(self):
        self.state[self.bucket] = {"monotonic": time.monotonic(), "epoch": time.time()}
        fd, name = tempfile.mkstemp(dir=self.directory, prefix=".dhan-rate-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self.state, handle, allow_nan=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(name, self.path)
        finally:
            if os.path.exists(name):
                os.unlink(name)


def shared_rate_directory():
    configured = os.getenv("DHAN_SHARED_LOCK_DIR", "").strip()
    directory = Path(configured).expanduser() if configured else Path.home() / ".dhan_trader_bot"
    if not directory.is_absolute():
        raise ValueError("DHAN_SHARED_LOCK_DIR must be an absolute shared directory")
    return directory


def initialize_shared_rate_state():
    directory = shared_rate_directory()
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "dhan_api.lock").open("a+b") as handle:
        while True:
            with _THREAD_LOCK:
                try:
                    _lock(handle)
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                else:
                    try:
                        stamp = {"monotonic": time.monotonic(), "epoch": time.time()}
                        state = {bucket: stamp for bucket in INTERVALS}
                        try:
                            with (directory / "dhan_rate_state.json").open("x", encoding="utf-8") as state_file:
                                json.dump(state, state_file, allow_nan=False)
                                state_file.flush()
                                os.fsync(state_file.fileno())
                        except FileExistsError:
                            raise RuntimeError("Dhan shared rate state already exists; initialization refused") from None
                        return
                    finally:
                        _lock(handle, unlock=True)
            time.sleep(0.05)


@contextmanager
def request_slot(url, bucket=None):
    directory = shared_rate_directory()
    directory.mkdir(parents=True, exist_ok=True)
    selected_bucket = bucket or endpoint_bucket(url)
    # Locking beyond EOF is supported; seeding a byte races other lock holders.
    with (directory / "dhan_api.lock").open("a+b") as handle:
        while True:
            wait = 0.05
            with _THREAD_LOCK:
                try:
                    _lock(handle)
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                else:
                    try:
                        pacer = RequestPacer(directory, selected_bucket)
                        wait = pacer.delay()
                        if wait <= 0:
                            yield pacer
                            return
                    finally:
                        _lock(handle, unlock=True)
            time.sleep(wait)


def paced_call(url, method, *args, **kwargs):
    with request_slot(url) as pacer:
        pacer.wait()
        try:
            return method(*args, **kwargs)
        finally:
            pacer.record()


class PacedSession:
    def __init__(self, pool=None):
        self.pool = dict(pool or {})
        self.session = self._new_session()

    def _new_session(self):
        session = requests.Session()
        # Adapter-level retries would bypass the account-wide timestamp gate.
        session.mount("https://", requests.adapters.HTTPAdapter(**{**self.pool, "max_retries": 0}))
        return session

    def close(self):
        self.session.close()

    def reset(self):
        self.close()
        self.session = self._new_session()

    def request(self, method, url, **kwargs):
        kwargs.setdefault("allow_redirects", False)
        bucket = endpoint_bucket(url)
        rate_bucket = pacing_bucket(url, kwargs)
        path = urlsplit(url).path.lower()
        retry_safe = bucket in {"quote", "chain", "data"} or (
            method.upper() in {"GET", "HEAD"} and not path.endswith("/renewtoken")
        )
        for attempt in range(3):
            try:
                with request_slot(url, rate_bucket) as pacer:
                    pacer.wait()
                    try:
                        response = self.session.request(method, url, **kwargs)
                        response.content
                        return response
                    finally:
                        pacer.record()
            except (
                requests.ConnectionError, requests.Timeout,
                requests.exceptions.ChunkedEncodingError, ConnectionResetError, ProtocolError,
                IncompleteRead, TimeoutError, Urllib3TimeoutError,
            ):
                self.close()
                self.session = self._new_session()
                if not retry_safe or attempt == 2:
                    raise requests.ConnectionError(
                        "Dhan transport unavailable; request not replayed"
                        if not retry_safe else "Dhan transport unavailable after 3 attempts"
                    ) from None
                time.sleep((0.5, 1.5)[attempt] + random.uniform(0.0, 0.1))

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)

    def put(self, url, **kwargs):
        return self.request("PUT", url, **kwargs)

    def delete(self, url, **kwargs):
        return self.request("DELETE", url, **kwargs)


class PacedDhanHTTP(DhanHTTP):
    def __init__(self, client_id, access_token, disable_ssl=False, pool=None):
        super().__init__(client_id, access_token, disable_ssl, pool)
        self.session.close()
        self.session = PacedSession(pool)


def create_dhan_context(client_id, access_token):
    context = DhanContext(client_id, access_token)
    context.dhan_http.session.close()
    context.dhan_http = PacedDhanHTTP(client_id, access_token)
    return context
