import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from dhanhq import MarketFeed

from market_feed import MarketFeedHandler


NOW = datetime(2026, 11, 27, 4, 0, tzinfo=timezone.utc)
INDEX_TEST_ID = "999"


def _handler():
    queue = asyncio.Queue()
    handler = MarketFeedHandler(queue, clock_fn=lambda: NOW)
    handler.add_index(INDEX_TEST_ID)
    return handler, queue


@pytest.mark.parametrize(
    "ltt",
    [NOW.isoformat(), int(NOW.timestamp()), int(NOW.timestamp() * 1000),
     str(int(NOW.timestamp()))],
)
def test_observed_exchange_timestamp_is_preserved(ltt):
    handler, queue = _handler()
    asyncio.run(
        handler._process_message(
            {
                "security_id": int(INDEX_TEST_ID),
                "exchange_segment": MarketFeed.IDX,
                "LTP": "100.25",
                "LTT": ltt,
                "volume": 50,
            }
        )
    )
    tick = queue.get_nowait()
    assert tick.timestamp == NOW
    assert tick.ltp == 100.25
    assert tick.volume == 50
    assert tick.volume_kind == "unverified"


@pytest.mark.parametrize(
    "overrides",
    [
        {"LTT": "04:00:00"},
        {"LTT": "2026-11-27T04:00:00"},
        {"LTT": (NOW + timedelta(seconds=1)).isoformat()},
        {"LTT": (NOW - timedelta(seconds=4)).isoformat()},
        {"LTP": "nan"},
        {"security_id": 25},
        {"exchange_segment": MarketFeed.NSE_FNO},
    ],
)
def test_invalid_or_unsubscribed_packets_are_rejected(overrides):
    handler, queue = _handler()
    packet = {
        "security_id": int(INDEX_TEST_ID),
        "exchange_segment": MarketFeed.IDX,
        "LTP": "100.25",
        "LTT": NOW.isoformat(),
    }
    packet.update(overrides)
    asyncio.run(handler._process_message(packet))
    assert queue.empty()


def test_missing_ltt_is_rejected():
    handler, queue = _handler()
    asyncio.run(
        handler._process_message(
            {
                "security_id": int(INDEX_TEST_ID),
                "exchange_segment": MarketFeed.IDX,
                "LTP": "100",
            }
        )
    )
    assert queue.empty()


def test_sensex_option_subscription_uses_bse_fno():
    handler, _ = _handler()
    handler.add_option("12345")
    assert handler.instruments[-1] == (
        MarketFeed.BSE_FNO, "12345", MarketFeed.Full
    )
