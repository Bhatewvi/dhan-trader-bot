"""Offline P0 tests for live order accounting (no network, no real orders)."""

import asyncio
import importlib
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import config
import order_manager
from models import OptionType, OrderStatus, Position, Signal


def ok(data):
    return {"status": "success", "remarks": "", "data": data}


FAILURE = {"status": "failure", "remarks": {"error_code": "DH-905"}, "data": ""}


class FakeDhan:
    BUY, SELL, LIMIT, INTRA, DAY = "BUY", "SELL", "LIMIT", "INTRADAY", "DAY"

    def __init__(self, place=None, statuses=(), trades=None, by_correlation=FAILURE):
        self.place_response = place
        self.statuses = list(statuses)
        self.trades = trades or {}
        self.by_correlation = by_correlation
        self.placed = []
        self.cancelled = []
        self.status_reads = []

    def place_order(self, **kwargs):
        self.placed.append(kwargs)
        return self.place_response

    def get_order_by_id(self, order_id):
        self.status_reads.append(order_id)
        row = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return ok({"orderId": order_id, **row})

    def get_trade_book(self, order_id):
        return ok(self.trades.get(order_id, []))

    def get_order_by_correlationID(self, correlation_id):
        return self.by_correlation

    def cancel_order(self, order_id):
        self.cancelled.append(order_id)
        return ok({"orderId": order_id, "orderStatus": "CANCELLED"})


@pytest.fixture
def live_manager(monkeypatch):
    monkeypatch.setattr(order_manager, "ORDER_RECONCILE_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(order_manager, "ORDER_RECONCILE_ATTEMPTS", 3)
    monkeypatch.setattr(
        order_manager, "trading_deadline", lambda now, end: now + timedelta(days=1)
    )

    def build(fake):
        manager = order_manager.OrderManager(paper_trading=True)
        manager.paper_trading = False
        manager.dhan = fake
        return manager

    return build


def open_position(manager, quantity=20, entry=100.0):
    position = Position(
        security_id="OPT", symbol="SENSEX 84000 CE", option_type=OptionType.CALL,
        strike=84000, quantity=quantity, entry_price=entry,
        entry_time=datetime.now(), order_id="ENTRY", stop_loss=70.0, target=150.0,
    )
    manager._current_position = position
    manager._positions["ENTRY"] = position
    return position


def test_live_order_uses_nested_order_id_correlation_tag_and_trade_fill_prices(live_manager):
    fake = FakeDhan(
        place=ok({"orderId": "101", "orderStatus": "TRANSIT"}),
        statuses=[{"orderStatus": "TRANSIT"}, {"orderStatus": "TRADED", "filledQty": 20,
                  "remainingQuantity": 0, "averageTradedPrice": 999.0}],
        trades={"101": [
            {"orderId": "101", "tradedQuantity": 5, "tradedPrice": 100.0},
            {"orderId": "101", "tradedQuantity": 15, "tradedPrice": 104.0},
        ]},
    )
    manager = live_manager(fake)

    order = asyncio.run(manager.place_order("OPT", "BUY", quantity=20, price=110.0))

    assert fake.placed[0]["tag"].startswith("SXB")
    assert order.order_id == "101" and order.status is OrderStatus.FILLED
    assert order.filled_quantity == 20
    assert order.average_price == pytest.approx(103.0)  # trades VWAP, not 110 limit
    assert order.correlation_id == fake.placed[0]["tag"]


def test_unacknowledged_order_falls_back_to_correlation_lookup(live_manager):
    missing = live_manager(FakeDhan(place=FAILURE, statuses=[{"orderStatus": "TRANSIT"}]))
    assert asyncio.run(missing.place_order("OPT", "BUY", quantity=20, price=10.0)) is None

    found = live_manager(FakeDhan(
        place=FAILURE, statuses=[{"orderStatus": "REJECTED"}],
        by_correlation=ok({"orderId": "202", "orderStatus": "REJECTED"}),
    ))
    order = asyncio.run(found.place_order("OPT", "BUY", quantity=20, price=10.0))
    assert order.order_id == "202" and order.status is OrderStatus.REJECTED
    assert order.filled_quantity == 0


@pytest.mark.parametrize("place", [None, FAILURE, ok({})])
def test_empty_or_failed_exit_response_retains_position(live_manager, place):
    manager = live_manager(FakeDhan(place=place, statuses=[{"orderStatus": "TRANSIT"}]))
    position = open_position(manager)

    asyncio.run(manager._exit_position(90.0, "STOP_LOSS"))

    assert manager.current_position is position and position.quantity == 20
    assert position.exit_state is None
    assert manager.daily_stats.total_trades == 0


def test_rejected_exit_retains_position_for_a_later_retry(live_manager):
    fake = FakeDhan(place=ok({"orderId": "301"}),
                    statuses=[{"orderStatus": "REJECTED", "filledQty": 0}])
    manager = live_manager(fake)
    position = open_position(manager)

    asyncio.run(manager._exit_position(90.0, "STOP_LOSS"))

    assert manager.current_position is position and position.quantity == 20
    assert position.exit_state is None and position.exit_order_id is None
    assert manager.daily_stats.total_pnl == 0


def test_pending_exit_reconciles_same_order_and_books_confirmed_fill_pnl(live_manager):
    fake = FakeDhan(place=ok({"orderId": "401"}), statuses=[{"orderStatus": "PENDING"}])
    manager = live_manager(fake)
    position = open_position(manager)

    asyncio.run(manager._exit_position(90.0, "STOP_LOSS"))
    assert manager.current_position is position
    assert position.exit_state == order_manager.PENDING_EXIT
    assert "401" in manager._unresolved_orders

    fake.statuses = [{"orderStatus": "TRADED", "filledQty": 20, "averageTradedPrice": 88.0}]
    # Any later tick (even far above target) only reconciles the pending exit.
    assert asyncio.run(manager.check_exit_conditions(200.0)) is True

    assert len(fake.placed) == 1
    assert manager.current_position is None
    assert manager.daily_stats.total_pnl == pytest.approx((88.0 - 100.0) * 20)
    assert manager.daily_stats.losing_trades == 1
    assert not manager._unresolved_orders


def test_partial_exit_books_only_filled_quantity_and_keeps_remainder(live_manager):
    fake = FakeDhan(
        place=ok({"orderId": "501"}),
        statuses=[{"orderStatus": "CANCELLED", "filledQty": 5, "remainingQuantity": 15}],
        trades={"501": [{"orderId": "501", "tradedQuantity": 5, "tradedPrice": 120.0}]},
    )
    manager = live_manager(fake)
    position = open_position(manager)

    asyncio.run(manager._exit_position(130.0, "TARGET"))

    assert manager.current_position is position and position.quantity == 15
    assert position.realized_pnl == pytest.approx(5 * 20.0)
    assert position.exit_state is None
    assert manager.daily_stats.total_trades == 0


def test_unfilled_entry_is_cancelled_and_opens_no_position(live_manager, monkeypatch):
    fake = FakeDhan(place=ok({"orderId": "601"}), statuses=[{"orderStatus": "PENDING"}])
    manager = live_manager(fake)
    manager.get_option_token = AsyncMock(return_value="OPT")
    manager.get_option_ltp = AsyncMock(return_value=100.0)
    fake.cancel_order = lambda order_id: (
        fake.cancelled.append(order_id),
        fake.statuses.__setitem__(0, {"orderStatus": "CANCELLED", "filledQty": 0}),
        ok({"orderId": order_id, "orderStatus": "CANCELLED"}),
    )[-1]

    position = asyncio.run(manager.execute_signal(Signal.BUY_CE, 84000.0, 84000))

    assert position is None and manager.current_position is None
    assert fake.cancelled == ["601"]
    assert not manager._unresolved_orders


def test_entry_position_uses_confirmed_fill_quantity_and_price(live_manager):
    fake = FakeDhan(
        place=ok({"orderId": "701"}),
        statuses=[{"orderStatus": "TRADED", "filledQty": 20, "averageTradedPrice": 101.5}],
    )
    manager = live_manager(fake)
    manager.get_option_token = AsyncMock(return_value="OPT")
    manager.get_option_ltp = AsyncMock(return_value=100.0)

    position = asyncio.run(manager.execute_signal(Signal.BUY_CE, 84000.0, 84000))

    assert position.quantity == 20 and position.entry_price == 101.5
    assert position.stop_loss == pytest.approx(101.5 - order_manager.STOP_LOSS_POINTS)


def test_unresolved_order_blocks_new_entries(live_manager):
    fake = FakeDhan(place=ok({"orderId": "801"}), statuses=[{"orderStatus": "TRANSIT"}])
    manager = live_manager(fake)
    manager._unresolved_orders.add("stuck")

    assert asyncio.run(manager.place_order("OPT", "BUY", quantity=20, price=10.0)) is None
    assert fake.placed == []


def test_underlying_ticks_never_trigger_option_exits():
    from main import ScalpingBot

    async def run():
        bot = ScalpingBot.__new__(ScalpingBot)
        bot._running = True
        bot.paper_trading = True
        bot.index_security_id = "51"
        bot.tick_queue = asyncio.Queue()
        bot.candle_builder = SimpleNamespace(process_tick=AsyncMock())
        exits = AsyncMock()
        bot.order_manager = SimpleNamespace(
            has_open_position=True,
            current_position=SimpleNamespace(security_id="OPT"),
            check_exit_conditions=exits,
        )
        for security_id, ltp in (("51", 1.0), ("FUT", 2.0), ("OPT", 95.0)):
            await bot.tick_queue.put(SimpleNamespace(security_id=security_id, ltp=ltp))
        worker = asyncio.create_task(bot._tick_processor())
        await asyncio.wait_for(bot.tick_queue.join(), timeout=5)
        bot._running = False
        await asyncio.wait_for(worker, timeout=5)
        exits.assert_awaited_once_with(95.0)
        bot.candle_builder.process_tick.assert_awaited_once()

    asyncio.run(run())


def test_order_rate_is_capped_at_dhan_limit(monkeypatch):
    monkeypatch.setenv("MAX_ORDERS_PER_SECOND", "50")
    try:
        assert importlib.reload(config).MAX_ORDERS_PER_SECOND == 10
    finally:
        monkeypatch.delenv("MAX_ORDERS_PER_SECOND", raising=False)
        importlib.reload(config)
    assert order_manager.OrderManager(paper_trading=True)._order_throttle.max_calls <= 10


@pytest.mark.parametrize(
    ("bid", "expected"), [(111.45, 55.7), (0.1, 0.05), (0.05, None), (0.0, None)]
)
def test_stage_a_price_is_tick_aligned_and_below_bid(bid, expected):
    from live_order_check import stage_a_price

    assert stage_a_price(bid, 0.05) == expected


def test_stage_a_selects_deep_otm_call_with_live_bid():
    from live_order_check import select_deep_otm_call

    chain = {
        "84000.0": {"ce": {"security_id": 1, "top_bid_price": 300}},
        "86000.0": {"ce": {"security_id": 2, "top_bid_price": 0}},
        "86100.0": {"ce": {"security_id": 3, "top_bid_price": 90}},
        "87000.0": {"ce": {"security_id": 4, "top_bid_price": 40}},
    }
    strike, ce = select_deep_otm_call(chain, 83400.0)
    assert strike == 86100.0 and ce["security_id"] == 3


class StageADhan(FakeDhan):
    def __init__(self, positions=()):
        super().__init__(place=ok({"orderId": "901", "orderStatus": "TRANSIT"}),
                         statuses=[{"orderStatus": "PENDING", "filledQty": 0}])
        self.positions = list(positions)

    def get_positions(self):
        return ok(self.positions)

    def get_order_by_correlationID(self, correlation_id):
        return ok({"orderId": "901", "orderStatus": self.statuses[0]["orderStatus"]})

    def cancel_order(self, order_id):
        self.cancelled.append(order_id)
        self.statuses = [{"orderStatus": "CANCELLED", "filledQty": 0}]
        return ok({"orderId": order_id, "orderStatus": "CANCELLED"})


CONTRACT = {"securityId": "825465", "lotSize": 20, "limitPrice": 55.7}


def test_stage_a_places_one_resting_order_cancels_and_confirms_flat():
    from live_order_check import run_stage_a

    fake = StageADhan()
    result = run_stage_a(fake, CONTRACT, sleep=lambda _: None)

    assert len(fake.placed) == 1
    placed = fake.placed[0]
    assert placed["quantity"] == 20 and placed["price"] == 55.7
    assert placed["exchange_segment"] == "BSE_FNO" and placed["order_type"] == "LIMIT"
    assert placed["product_type"] == "INTRADAY" and placed["validity"] == "DAY"
    assert placed["tag"] == result["correlationId"]
    assert fake.cancelled == ["901"]
    assert result["correlation_lookup"]["orderId"] == "901"
    assert result["final_orderStatus"] == "CANCELLED"
    assert result["flat"] is True and result["result"] == "PASS"


def test_stage_a_refuses_when_positions_are_open():
    from live_order_check import run_stage_a

    fake = StageADhan(positions=[{"netQty": 20}])
    result = run_stage_a(fake, CONTRACT, sleep=lambda _: None)

    assert fake.placed == [] and result["result"].startswith("ABORTED")
