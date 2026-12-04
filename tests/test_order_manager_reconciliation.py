import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import order_manager
from models import (
    OptionType,
    OrderResponse,
    OrderStatus,
    Position,
    PositionExitState,
    Signal,
)


def _manager_with_fake_dhan():
    manager = order_manager.OrderManager(paper_trading=True)
    manager.paper_trading = False
    manager.dhan = SimpleNamespace(
        get_order_by_id=Mock(),
        get_order_by_correlationID=Mock(),
        get_trade_book=Mock(),
        cancel_order=Mock(return_value={"status": "success"}),
    )
    return manager


def _order_snapshot(status, filled, remaining, average, order_id=None):
    data = {
        "orderStatus": status,
        "quantity": filled + remaining,
        "filledQty": filled,
        "remainingQuantity": remaining,
        "averageTradedPrice": average,
    }
    if order_id is not None:
        data["orderId"] = order_id
    return {
        "status": "success",
        "data": data,
    }


def _trade_snapshot(quantity):
    trades = (
        [{"tradedQuantity": quantity, "tradedPrice": 123.45}]
        if quantity
        else []
    )
    return {"status": "success", "data": trades}


def _position(quantity=30):
    return Position(
        security_id="option-1",
        symbol="BANKNIFTY 58000 CALL",
        option_type=OptionType.CALL,
        strike=58000,
        quantity=quantity,
        entry_price=100,
        entry_time=order_manager.datetime.now(),
        order_id="entry-1",
        stop_loss=80,
        target=140,
        high_water_mark=100,
    )


def test_ambiguous_submission_keeps_correlation_id_for_reconciliation(monkeypatch):
    clock = Mock(wraps=order_manager.datetime)
    clock.now.return_value = order_manager.datetime(2026, 12, 3, 10, tzinfo=order_manager.IST)
    monkeypatch.setattr(order_manager, "datetime", clock)
    manager = _manager_with_fake_dhan()
    manager.dhan.NSE_FNO = "NSE_FNO"
    manager.dhan.BUY = "BUY"
    manager.dhan.SELL = "SELL"
    manager.dhan.LIMIT = "LIMIT"
    manager.dhan.INTRA = "INTRA"
    manager.dhan.DAY = "DAY"
    manager.dhan.place_order = Mock(side_effect=TimeoutError())

    response = asyncio.run(
        manager.place_order("option-1", "BUY", quantity=30, price=100)
    )

    assert response.status is OrderStatus.PENDING
    assert response.order_id == ""
    assert response.correlation_id
    assert (
        manager.dhan.place_order.call_args.kwargs["tag"]
        == response.correlation_id
    )


def test_live_entry_waits_for_confirmed_fill_price(monkeypatch):
    manager = _manager_with_fake_dhan()
    manager.instrument_master = object()
    manager._get_option_contract = AsyncMock(
        return_value=("option-1", "2026-12-29")
    )
    monkeypatch.setattr(
        order_manager,
        "option_contract_metadata",
        lambda *args, **kwargs: {"lot_size": 30, "tick_size": 0.05},
    )
    manager.place_order = AsyncMock(
        return_value=OrderResponse(
            order_id="",
            status=OrderStatus.PENDING,
            security_id="option-1",
            quantity=30 * order_manager.NUM_LOTS,
            price=105,
            correlation_id="entry-correlation",
        )
    )
    quantity = 30 * order_manager.NUM_LOTS
    manager.dhan.get_order_by_correlationID.return_value = _order_snapshot(
        "TRADED", quantity, 0, 101.25, order_id="entry-1"
    )
    manager.dhan.get_trade_book.return_value = _trade_snapshot(quantity)

    async def run():
        position = await manager.execute_signal(Signal.BUY_CE, 58000, 58000)
        assert position is None
        assert manager.current_position is None
        assert manager.has_open_position
        assert manager.pending_entry_security_id == "option-1"
        await manager.reconcile_pending_orders(force=True)

    asyncio.run(run())
    assert manager.current_position is not None
    assert manager.current_position.quantity == quantity
    assert manager.current_position.entry_price == 101.25
    assert manager.current_position.entry_price != 105
    assert manager.pending_entry_security_id is None


def test_partial_entry_cancels_remainder_before_enabling_position_exits():
    manager = _manager_with_fake_dhan()
    manager._pending_entry = order_manager._PendingEntry(
        security_id="option-1",
        option_type=OptionType.CALL,
        strike=58000,
        expiry="2026-12-29",
        quantity=30,
        order_id="entry-1",
        tick_size=0.05,
    )
    manager.dhan.get_order_by_id.side_effect = [
        _order_snapshot("PART_TRADED", 10, 20, 100),
        _order_snapshot("CANCELLED", 10, 20, 100),
    ]
    manager.dhan.get_trade_book.return_value = _trade_snapshot(10)

    async def run():
        await manager.reconcile_pending_orders(force=True)
        assert manager.current_position is not None
        assert manager.current_position.quantity == 10
        assert manager._pending_entry is not None
        assert not await manager.check_exit_conditions(70)
        await manager.reconcile_pending_orders(force=True)

    asyncio.run(run())
    assert manager.dhan.cancel_order.call_count == 1
    assert manager.current_position is not None
    assert manager.current_position.quantity == 10
    assert manager._pending_entry is None


def test_live_exit_waits_for_broker_fill_and_uses_actual_average_price():
    manager = _manager_with_fake_dhan()
    position = _position()
    quantity = position.quantity
    manager._current_position = position
    manager._positions[position.order_id] = position
    manager.place_order = AsyncMock(
        return_value=OrderResponse(
            order_id="exit-1",
            status=OrderStatus.PENDING,
            security_id=position.security_id,
            quantity=position.quantity,
            price=105,
        )
    )
    manager.dhan.get_order_by_id.return_value = _order_snapshot(
        "TRADED", position.quantity, 0, 118.25
    )
    manager.dhan.get_trade_book.return_value = _trade_snapshot(position.quantity)

    async def run():
        await manager._exit_position(110, "TARGET")
        assert manager.current_position is position
        assert position.exit_state is PositionExitState.PENDING_EXIT
        assert manager.daily_stats.total_trades == 0
        await manager.reconcile_pending_orders(force=True)

    asyncio.run(run())
    assert manager.current_position is None
    assert position.order_id not in manager._positions
    assert manager.daily_stats.total_trades == 1
    assert manager.daily_stats.total_pnl == (118.25 - 100) * quantity


def test_partial_exit_reconciles_then_restores_open_state_when_cancelled():
    manager = _manager_with_fake_dhan()
    position = _position()
    manager._current_position = position
    manager._positions[position.order_id] = position
    manager.place_order = AsyncMock(
        return_value=OrderResponse(
            order_id="exit-1",
            status=OrderStatus.PENDING,
            security_id=position.security_id,
            quantity=position.quantity,
            price=105,
        )
    )
    manager.dhan.get_order_by_id.side_effect = [
        _order_snapshot("PART_TRADED", 10, 20, 110),
        _order_snapshot("CANCELLED", 10, 20, 110),
    ]
    manager.dhan.get_trade_book.return_value = _trade_snapshot(10)

    async def run():
        await manager._exit_position(110, "STOP_LOSS")
        await manager.reconcile_pending_orders(force=True)
        assert manager.current_position is position
        assert position.quantity == 20
        assert position.exit_state is PositionExitState.PENDING_EXIT
        await manager.reconcile_pending_orders(force=True)

    asyncio.run(run())
    assert manager.current_position is position
    assert position.quantity == 20
    assert position.realized_pnl == 100
    assert position.exit_state is PositionExitState.OPEN
    assert position.exit_order_id is None
    assert manager.daily_stats.total_trades == 0


def test_unconfirmed_exit_state_retains_open_position():
    manager = _manager_with_fake_dhan()
    position = _position()
    manager._current_position = position
    manager._positions[position.order_id] = position
    manager.place_order = AsyncMock(
        return_value=OrderResponse(
            order_id="exit-1",
            status=OrderStatus.PENDING,
            security_id=position.security_id,
            quantity=position.quantity,
            price=105,
        )
    )
    manager.dhan.get_order_by_id.return_value = {"status": "success", "data": {}}
    manager.dhan.get_trade_book.return_value = _trade_snapshot(0)

    async def run():
        await manager._exit_position(110, "TARGET")
        await manager.reconcile_pending_orders(force=True)

    asyncio.run(run())
    assert manager.current_position is position
    assert position.exit_state is PositionExitState.PENDING_EXIT
    assert manager.daily_stats.total_trades == 0
    assert manager.daily_stats.total_pnl == 0

