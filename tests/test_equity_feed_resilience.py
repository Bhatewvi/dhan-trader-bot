import asyncio
import os
import socket
import subprocess
import sys
import textwrap
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import equity_trader
from equity_feed_health import (
    DEGRADED,
    HEALTHY,
    STALE,
    TRANSIENT,
    UNEXPECTED,
    FeedHealth,
    backoff_delay,
    classify_feed_error,
)
from equity_trader import (
    DhanFeedSource,
    EquityBot,
    EquityWorker,
    validate_equity_isolation,
)
from models import Tick
from tests.test_equity_trader import SYMBOL_IDS, _config

PROJECT_ROOT = Path(__file__).resolve().parent.parent
IST = equity_trader.IST


class ConnectionClosedError(Exception):
    """Same class name as websockets' 1011 keepalive-timeout error."""


def _winerror_121():
    return OSError(0, "The semaphore timeout period has expired", None, 121)


@pytest.mark.parametrize(
    "error",
    [
        _winerror_121(),
        ConnectionClosedError("sent 1011 (internal error) keepalive ping timeout"),
        TimeoutError("timed out during opening handshake"),
        asyncio.TimeoutError(),
        socket.gaierror(11001, "getaddrinfo failed"),
    ],
)
def test_transport_and_dns_faults_are_transient(error):
    assert classify_feed_error(error) == TRANSIENT


def test_wrapped_transport_fault_is_transient_and_logic_errors_are_not():
    try:
        try:
            raise socket.gaierror(11001, "getaddrinfo failed")
        except OSError as inner:
            raise RuntimeError("feed failed") from inner
    except RuntimeError as wrapped:
        assert classify_feed_error(wrapped) == TRANSIENT
    assert classify_feed_error(ValueError("bad subscription")) == UNEXPECTED


def test_backoff_is_exponential_bounded_and_jitter_only_shortens():
    no_jitter = [backoff_delay(n, 1.0, 30.0, rng=lambda: 0.0) for n in range(8)]
    assert no_jitter == [1, 2, 4, 8, 16, 30, 30, 30]
    assert backoff_delay(3, 1.0, 30.0, rng=lambda: 1.0) == pytest.approx(4.0)
    assert backoff_delay(10**6, 1.0, 30.0) <= 30.0
    assert backoff_delay(5, 0, 30.0) == 0.0
    assert all(0 < backoff_delay(4, 1.0, 30.0) <= 16.0 for _ in range(50))


def test_feed_health_degraded_stale_healthy_transitions():
    now = [100.0]
    health = FeedHealth(stale_after_seconds=10, clock=lambda: now[0])
    assert health.state() == STALE and not health.entries_allowed()
    health.record_packet()
    assert health.state() == HEALTHY and health.entries_allowed()
    now[0] += 11
    assert health.state() == STALE
    health.record_packet()
    health.record_fault("TRANSIENT:gaierror")
    assert health.state() == DEGRADED
    health.record_packet()  # a late queued quote must not reopen entries
    assert health.state() == DEGRADED
    health.record_recovery()
    assert health.state() == HEALTHY


def _fake_feed_module(script, threads=None, loops=None):
    """script(attempt) -> exception to raise on connect, or None to deliver one packet."""
    attempts = []

    class FakeFeed:
        NSE = 1
        Full = 2

        def __init__(self, context, instruments, version):
            self.attempt = len(attempts) + 1
            attempts.append(self)
            self.loop = None
            if threads is not None:
                threads.append(threading.current_thread().name)

        def run_forever(self):
            error = script(self.attempt)
            if error is not None:
                raise error

        def get_data(self):
            return {"security_id": "1001", "exchange_segment": 1, "LTP": "100"}

    return SimpleNamespace(MarketFeed=FakeFeed), attempts


class RecordingEvent(threading.Event):
    def __init__(self):
        super().__init__()
        self.waits = []

    def wait(self, timeout=None):
        self.waits.append(timeout)
        return super().wait(0)


def test_dns_failure_recovers_with_fresh_clients_backoff_and_no_synthetic_ticks(
    monkeypatch,
):
    contexts = []
    health = FeedHealth(stale_after_seconds=10)
    stopping = RecordingEvent()
    seen = []
    states_at_connect = []

    def script(attempt):
        states_at_connect.append(health.state())
        if attempt <= 3:
            return socket.gaierror(11001, "getaddrinfo failed")
        return None

    module, attempts = _fake_feed_module(script)
    monkeypatch.setitem(sys.modules, "dhanhq", module)
    monkeypatch.setattr(
        equity_trader, "get_dhan_context", lambda: contexts.append(object()) or contexts[-1]
    )

    def on_message(packet):
        seen.append(packet)
        stopping.set()

    source = DhanFeedSource(
        SYMBOL_IDS, retry_seconds=1.0, health=health, rng=lambda: 0.0
    )
    source._read_loop(on_message, stopping)

    assert len(attempts) == 4
    assert len({id(feed) for feed in attempts}) == 4
    assert len({id(context) for context in contexts}) == 4
    assert stopping.waits == [1.0, 2.0, 4.0]
    assert states_at_connect[1:] == [DEGRADED] * 3
    assert health.fault is None and health.reconnects == 3
    # Only the broker's own packet is forwarded; nothing is fabricated.
    assert seen == [{"security_id": "1001", "exchange_segment": 1, "LTP": "100"}]


def test_backoff_resets_after_data_flows_and_unexpected_errors_still_retry(monkeypatch):
    stopping = RecordingEvent()
    health = FeedHealth()
    plan = {1: ValueError("boom"), 2: _winerror_121()}
    module, attempts = _fake_feed_module(lambda attempt: plan.get(attempt))
    monkeypatch.setitem(sys.modules, "dhanhq", module)
    monkeypatch.setattr(equity_trader, "get_dhan_context", lambda: object())
    count = []

    def on_message(packet):
        count.append(packet)
        if len(count) == 2:
            stopping.set()

    source = DhanFeedSource(SYMBOL_IDS, retry_seconds=1.0, health=health, rng=lambda: 0.0)
    # Attempt 3 connects and streams two packets; first packet resets the attempt counter.
    source._read_loop(on_message, stopping)
    assert stopping.waits == [1.0, 2.0]
    assert len(attempts) == 3


def _worker(tmp_path, gate, executor, clock):
    return EquityWorker(
        "BHARTIARTL",
        "1001",
        _config(tmp_path),
        executor,
        clock_fn=lambda: clock[0],
        feed_gate=gate,
    )


class CountingExecutor:
    def __init__(self):
        self.calls = []

    async def execute(self, *, security_id, side, quantity, price):
        self.calls.append((side, quantity, price))
        return price


def test_degraded_feed_blocks_entries_but_protective_exit_stays_eligible(tmp_path):
    async def run():
        clock = [datetime(2026, 12, 17, 9, 15, tzinfo=IST)]
        healthy = [False]
        executor = CountingExecutor()
        worker = _worker(tmp_path, lambda: healthy[0], executor, clock)
        for minute in range(20):
            clock[0] = datetime(2026, 12, 17, 9, 15, tzinfo=IST) + timedelta(minutes=minute)
            price = 100 + minute
            await worker.process_tick(
                Tick("1001", price, clock[0], volume=100, bid=price - 0.05, ask=price + 0.05)
            )
        assert worker.position is None
        assert executor.calls == []
        assert worker.entries_blocked_by_feed > 0

        # With an open position the gate must not stop a stop-loss exit.
        from equity_trader import EquityPosition

        worker.position = EquityPosition(
            symbol="BHARTIARTL",
            security_id="1001",
            quantity=1,
            entry_price=100.0,
            entry_time=clock[0],
            stop_loss=99.5,
            target=101.0,
            high_water_mark=100.0,
        )
        clock[0] += timedelta(seconds=1)
        await worker.process_tick(Tick("1001", 99.0, clock[0], bid=99.0, ask=99.05))
        assert worker.position is None
        assert executor.calls == [("SELL", 1, 99.0)]

    asyncio.run(run())


def test_open_feed_gate_still_permits_entries(tmp_path):
    async def run():
        clock = [datetime(2026, 12, 17, 9, 15, tzinfo=IST)]
        executor = CountingExecutor()
        worker = _worker(tmp_path, lambda: True, executor, clock)
        for minute in range(16):
            clock[0] = datetime(2026, 12, 17, 9, 15, tzinfo=IST) + timedelta(minutes=minute)
            price = 100 + minute
            await worker.process_tick(
                Tick("1001", price, clock[0], volume=100, bid=price - 0.05, ask=price + 0.05)
            )
        assert worker.position is not None
        assert [call[0] for call in executor.calls] == ["BUY"]

    asyncio.run(run())


def test_disconnect_never_fabricates_ticks_or_fills(tmp_path):
    async def run():
        clock = [datetime(2026, 12, 17, 9, 30, tzinfo=IST)]
        executor = CountingExecutor()
        worker = _worker(tmp_path, lambda: False, executor, clock)
        real = Tick("1001", 100, clock[0], bid=99.95, ask=100.05)
        await worker.process_tick(real)
        clock[0] += timedelta(seconds=30)  # feed silent: nothing is offered
        assert worker.tick_queue.empty()
        assert worker.last_tick is real
        await worker.square_off()  # no position: nothing to sell
        assert executor.calls == []

    asyncio.run(run())


def test_equity_feed_thread_and_event_loop_stay_isolated_from_dns_failures(
    monkeypatch, tmp_path
):
    async def run():
        threads = []

        def script(attempt):
            time.sleep(0.05)  # blocking resolver/handshake inside the feed thread
            return socket.gaierror(11001, "getaddrinfo failed")

        module, attempts = _fake_feed_module(script, threads=threads)
        monkeypatch.setitem(sys.modules, "dhanhq", module)
        monkeypatch.setattr(equity_trader, "get_dhan_context", lambda: object())
        bot = EquityBot(
            _config(tmp_path, feed_mode="LIVE"),
            security_ids=SYMBOL_IDS,
            feed_source=DhanFeedSource(SYMBOL_IDS, retry_seconds=0.01, max_retry_seconds=0.02),
        )
        task = asyncio.create_task(bot.run())
        gaps = []
        last = time.perf_counter()
        deadline = last + 0.6
        while time.perf_counter() < deadline:
            await asyncio.sleep(0.01)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now
        bot.stopping.set()
        await asyncio.wait_for(task, timeout=3)

        assert len(attempts) >= 3
        assert max(gaps) < 0.2  # event loop never blocked by the failing feed
        assert set(threads) == {threads[0]} and threads[0].startswith("equity-feed")
        assert not bot.feed_health.entries_allowed()
        assert all(worker.position is None for worker in bot.workers.values())

    asyncio.run(run())


def test_equity_state_cannot_overlap_index_workspaces(tmp_path):
    roots = [tmp_path / "index_a", tmp_path / "index_b"]
    validate_equity_isolation(tmp_path / "equities", roots)
    with pytest.raises(RuntimeError, match="overlaps index workspace"):
        validate_equity_isolation(roots[0] / "artifacts", roots)
    with pytest.raises(RuntimeError, match="overlaps index workspace"):
        validate_equity_isolation(tmp_path, roots)
    assert str(equity_trader.DEFAULT_CONFIG.state_directory).startswith(str(PROJECT_ROOT))
    validate_equity_isolation(equity_trader.DEFAULT_CONFIG.state_directory)


def test_equity_reconnect_loop_in_own_process_touches_no_shared_locks(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    script = textwrap.dedent(
        """
        import socket, sys, threading, time
        from types import SimpleNamespace
        import equity_trader

        class Feed:
            NSE = 1
            Full = 2
            def __init__(self, *args, **kwargs):
                self.loop = None
            def run_forever(self):
                raise socket.gaierror(11001, "getaddrinfo failed")

        sys.modules["dhanhq"] = SimpleNamespace(MarketFeed=Feed)
        equity_trader.get_dhan_context = lambda: object()
        stopping = threading.Event()
        source = equity_trader.DhanFeedSource(
            {"BHARTIARTL": "1001", "RELIANCE": "1002"},
            retry_seconds=0.01, max_retry_seconds=0.02,
        )
        threading.Timer(0.5, stopping.set).start()
        source._read_loop(lambda packet: None, stopping)
        print("ATTEMPTS", source.connect_attempts)
        """
    )
    env = {
        **os.environ,
        "DHAN_SHARED_LOCK_DIR": str(shared),
        "PYTHON_DOTENV_DISABLED": "1",
    }
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    attempts = int(result.stdout.split("ATTEMPTS")[1].split()[0])
    assert attempts >= 3
    assert list(shared.iterdir()) == []  # no shared rate-limit/lock/SQLite files touched
