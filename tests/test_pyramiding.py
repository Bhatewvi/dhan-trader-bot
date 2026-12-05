from decimal import Decimal
from unittest.mock import Mock

import pytest

import config
import paper_live
from paper_live import blended_tranche_average, pyramid_profit_eligible, PaperLive


def test_pyramid_defaults_are_fail_closed():
    assert config.PAPER_LIVE_PYRAMID_ENABLED is False
    assert config.PAPER_LIVE_PYRAMID_MAX_LEGS == 2


def test_blended_average_and_profit_gate():
    tranches = [
        {"qty": 60, "entry_price": 100},
        {"qty": 60, "entry_price": 120},
    ]
    assert blended_tranche_average(tranches) == Decimal("110")
    eligible, gain, cushion = pyramid_profit_eligible(tranches, 150, 0)
    assert eligible
    assert gain == Decimal("40")
    assert cushion > 0
    losing, losing_gain, _ = pyramid_profit_eligible(tranches, 100, 0)
    assert not losing
    assert losing_gain == Decimal("-10")


def test_exit_pending_preempts_scale_in(tmp_path, monkeypatch):
    monkeypatch.setattr(paper_live, "PAPER_LIVE_PYRAMID_ENABLED", True)
    bot = PaperLive(Mock(), Mock(), "2", tmp_path / "report.json")
    bot.position = {
        "security_id": "123",
        "lot_size": 30,
        "quantity": 30,
        "entry_price": 100,
        "state": "EXIT_PENDING",
        "tranches": [{"leg_index": 0, "qty": 30, "entry_price": 100, "lot_size": 30}],
        "_pyramid_lock": False,
    }
    bot.quote = Mock()
    bot.maybe_pyramid()
    bot.quote.assert_not_called()
    assert bot.report["live_orders_enabled"] is False
