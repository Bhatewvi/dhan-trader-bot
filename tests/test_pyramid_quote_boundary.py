"""PAPER scale-ins use deterministic quote fixtures, never a market feed."""

from datetime import datetime, time, timedelta
from unittest.mock import Mock

import pytest

import paper_live


@pytest.mark.parametrize("boundary", ["allowed", "pyramid_cutoff", "midday", "deadline", "weekly"])
def test_scale_in_rechecks_time_after_quote(tmp_path, monkeypatch, boundary):
    day = datetime(2026, 12, 14, tzinfo=paper_live.IST)
    if boundary == "pyramid_cutoff":
        after = day.replace(hour=14, minute=20)
    elif boundary == "midday":
        after = day.replace(hour=11, minute=30)
    elif boundary == "weekly":
        after = day.replace(hour=11, minute=0, second=1)
    else:
        after = day.replace(hour=10, minute=0)
    clock = [after - timedelta(seconds=1)]

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    for key, value in {
        "PAPER_LIVE_PYRAMID_ENABLED": True, "PAPER_LIVE_EXIT_PRIORITY": False,
        "PAPER_LIVE_PYRAMID_MAX_LEGS": 2, "PAPER_LIVE_PYRAMID_CUTOFF_TIME_IST": time(14, 20),
        "PAPER_LIVE_PYRAMID_STEP_QTY": 0, "PAPER_LIVE_PYRAMID_MIN_PROFIT_POINTS": 0,
        "PAPER_LIVE_PYRAMID_MOVE_SL_TO_BREAKEVEN": False, "PAPER_LIVE_PYRAMID_TRAIL_IN_PROFIT": False,
        "MAX_DAILY_LOSS": 100000,
    }.items():
        monkeypatch.setattr(paper_live, key, value)
    monkeypatch.setattr(paper_live, "datetime", FrozenDatetime)
    deadline = after if boundary == "deadline" else day.replace(hour=15)
    bot = paper_live.PaperLive(Mock(), Mock(), "2", tmp_path / "report.json", entry_deadline=deadline)
    bot.weekly_entry_cutoff_blocks_entry = lambda now: boundary == "weekly" and now >= after
    bot.entry_window_open = lambda now: True
    bot.position = {
        "security_id": "123", "lot_size": 10, "quantity": 10, "lots": 1,
        "entry_price": 100.0, "state": "BASE_OPEN", "side": "CE", "strike": 100,
        "tranches": [{"leg_index": 0, "qty": 10, "entry_price": 100.0, "lot_size": 10}],
        "entry_controls": {"stop_points": 20, "target_points": 40}, "stop_loss": 80.0,
    }

    def quote(*args, **kwargs):
        clock[0] = after
        return 150.0, 151.0, after

    bot.quote = Mock(side_effect=quote)
    bot.maybe_pyramid()
    bot.quote.assert_called_once()
    assert len(bot.position["tranches"]) == (2 if boundary == "allowed" else 1)
    assert bot.position["quantity"] == (20 if boundary == "allowed" else 10)
    if boundary == "allowed":
        assert bot.position["pyramid_last_leg_time"] == after.isoformat()
    bot.client.place_order.assert_not_called()
