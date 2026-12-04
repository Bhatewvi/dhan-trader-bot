from datetime import date, datetime
import asyncio
from unittest.mock import AsyncMock, Mock

import pandas as pd
import pytest

from config import MAX_ORDERS_PER_SECOND
from instrument_master import option_contract_metadata, resolve_index_security_id
from models import OptionType, Position
from order_manager import OrderManager
from utils import Throttle, get_monthly_expiry, select_banknifty_monthly_expiry


@pytest.fixture
def banknifty_master():
    return pd.DataFrame([
        {
            "SEM_EXM_EXCH_ID": "NSE",
            "SEM_SEGMENT": "I",
            "SEM_INSTRUMENT_NAME": "INDEX",
            "SEM_TRADING_SYMBOL": "BANKNIFTY",
            "SEM_CUSTOM_SYMBOL": "BANKNIFTY",
            "SEM_SMST_SECURITY_ID": "25",
        },
        {
            "SEM_EXM_EXCH_ID": "NSE",
            "SEM_SEGMENT": "D",
            "SEM_INSTRUMENT_NAME": "OPTIDX",
            "SEM_TRADING_SYMBOL": "BANKNIFTY-29-DEC-2026-64000-CE",
            "SEM_SMST_SECURITY_ID": "12345",
            "SEM_LOT_UNITS": "30",
            "SEM_TICK_SIZE": "0.05",
            "SEM_EXPIRY_DATE": "2026-12-29",
            "SEM_STRIKE_PRICE": "64000",
            "SEM_OPTION_TYPE": "CE",
        },
    ])


def test_index_security_id_is_resolved_from_idx_i_master(banknifty_master):
    assert resolve_index_security_id(banknifty_master, "BANKNIFTY") == "25"


def test_option_contract_metadata_is_dynamic_and_matches_chain(
    banknifty_master,
):
    contract = option_contract_metadata(
        banknifty_master,
        "12345",
        "BANKNIFTY",
        expiry="2026-12-29",
        strike=64000,
        option_type="CE",
    )
    assert contract == {
        "security_id": "12345",
        "lot_size": 30,
        "tick_size": 0.05,
        "expiry": "2026-12-29",
        "strike": 64000.0,
        "option_type": "CE",
    }


def test_option_metadata_disagreement_fails_closed(banknifty_master):
    with pytest.raises(RuntimeError, match="disagree"):
        option_contract_metadata(
            banknifty_master,
            "12345",
            "BANKNIFTY",
            expiry="2026-12-22",
            strike=64000,
            option_type="CE",
        )


def test_banknifty_monthly_expiry_selects_last_tuesday_from_broker_list():
    expiries = ["2026-12-08", "2026-12-29", "2027-01-26"]
    assert select_banknifty_monthly_expiry(expiries, date(2026, 12, 1)) == "2026-12-29"
    assert select_banknifty_monthly_expiry(expiries, date(2026, 12, 30)) == "2027-01-26"
    assert get_monthly_expiry(datetime(2026, 12, 1)).date() == date(2026, 12, 29)


def test_order_manager_retries_explicit_rl001_with_backoff(monkeypatch):
    import order_manager
    from models import TradeStats

    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2026, 12, 3, 10, tzinfo=order_manager.IST)
    monkeypatch.setattr(order_manager, "datetime", clock)
    manager = OrderManager.__new__(OrderManager)
    manager.paper_trading = False
    manager._order_throttle = Throttle(MAX_ORDERS_PER_SECOND, 1.0)
    manager._lock = asyncio.Lock()
    manager._positions = {}
    manager._daily_stats = TradeStats(date=date(2026, 12, 3))
    manager.dhan = type(
        "DhanClient",
        (),
        {
            "place_order": staticmethod(Mock(side_effect=[
                {"status": "failure", "remarks": {"error_code": "RL001"}},
                {"orderId": "paper-safe-test"},
            ])),
            "NSE_FNO": "NSE_FNO",
            "BUY": "BUY",
            "SELL": "SELL",
            "LIMIT": "LIMIT",
            "INTRA": "INTRA",
            "DAY": "DAY",
        },
    )()
    sleep = AsyncMock()
    monkeypatch.setattr(order_manager.asyncio, "sleep", sleep)
    monkeypatch.setattr(
        order_manager,
        "trading_deadline",
        lambda now, end: now.replace(hour=23, minute=59),
    )

    response = asyncio.run(
        manager.place_order("12345", "BUY", quantity=30, price=100)
    )

    assert response.order_id == "paper-safe-test"
    assert manager.dhan.place_order.call_count == 2
    sleep.assert_awaited_once_with(2)
    assert MAX_ORDERS_PER_SECOND <= 10


def test_order_manager_option_stop_triggers_and_ratchets_only_after_25_points(
    monkeypatch,
):
    import order_manager

    monkeypatch.setattr(order_manager, "TRAILING_STOP_ENABLED", True)
    manager = OrderManager.__new__(OrderManager)
    position = Position(
        security_id="12345",
        symbol="BANKNIFTY 64000 CE",
        option_type=OptionType.CALL,
        strike=64000,
        quantity=30,
        entry_price=100,
        entry_time=datetime(2026, 12, 1, 10),
        order_id="paper-entry",
        stop_loss=80,
        target=140,
    )
    manager._current_position = position

    async def verify():
        await manager.update_trailing_sl(124.9)
        assert position.stop_loss == 80
        assert position.trailing_active is False
        await manager.update_trailing_sl(125)
        assert position.stop_loss == 120
        assert position.trailing_active is True
        await manager.update_trailing_sl(130)
        assert position.stop_loss == 125
        await manager.update_trailing_sl(127)
        assert position.stop_loss == 125
        assert position.high_water_mark == 130

    asyncio.run(verify())


def test_order_manager_keeps_40_point_target_after_trail_activation(monkeypatch):
    import order_manager

    monkeypatch.setattr(order_manager, "TRAILING_STOP_ENABLED", True)
    manager = OrderManager.__new__(OrderManager)
    position = Position(
        security_id="12345",
        symbol="BANKNIFTY 64000 CE",
        option_type=OptionType.CALL,
        strike=64000,
        quantity=30,
        entry_price=100,
        entry_time=datetime(2026, 12, 1, 10),
        order_id="paper-entry",
        stop_loss=80,
        target=140,
    )
    manager._current_position = position
    manager._pending_entry = None
    manager._exit_position = AsyncMock()

    asyncio.run(manager.check_exit_conditions(140))

    manager._exit_position.assert_awaited_once_with(140, "TARGET")
    assert position.stop_loss == 135
