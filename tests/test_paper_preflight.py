import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import paper_preflight as preflight


@pytest.fixture
def scenario(monkeypatch, tmp_path):
    monkeypatch.setenv("DHAN_SHARED_LOCK_DIR", str(tmp_path))
    monkeypatch.setenv("PAPER_TRADING", "true")
    config = SimpleNamespace(
        TRADING_MODE="PAPER", PAPER_TRADING=True, LIVE_TRADING_MODE=False,
        ALLOW_LIVE_ORDERS=False, LIVE_FEED_VALIDATED=False,
        LIVE_ORDER_GUARD_VALIDATED=False, INDEX_SYMBOL="BANKNIFTY",
        INDEX_EXCHANGE_SEGMENT="IDX_I", PAPER_LIVE_ITM_STEPS=0,
    )
    auth = SimpleNamespace(get_client_id=Mock(return_value="private-client"),
                           get_access_token=Mock(return_value="private-token"))
    chain = {"last_price": 64000, "oc": {"64000": {
        "ce": {"security_id": 101}, "pe": {"security_id": 102},
    }}}
    responses = [
        {"dhanClientId": "private-client"},
        {"dhanClientId": "private-client", "availabelBalance": 1},
        {"data": ["2026-12-29"]}, {"data": chain},
    ]
    calls = []

    class FakeSession:
        def __init__(self):
            self.closed = False

        def request(self, method, url, **kwargs):
            calls.append((method, url, kwargs))
            payload = responses[len(calls) - 1]
            return SimpleNamespace(status_code=200, json=lambda: payload)

        def close(self):
            self.closed = True

    sessions = []

    class PacedSession(FakeSession):
        def __init__(self):
            super().__init__()
            sessions.append(self)

    limiter = SimpleNamespace(PacedSession=PacedSession)
    paper = SimpleNamespace(
        load_master=Mock(return_value=object()), select_index=Mock(return_value="25"),
        select_future=Mock(return_value="888"),
        select_banknifty_monthly_expiry=Mock(return_value="2026-12-29"),
        select_active_expiry=Mock(return_value="2026-12-29"),
        select_option_strike=Mock(return_value="64000"),
        option_contract_metadata=Mock(return_value={"lot_size": 30}),
    )
    return config, auth, paper, limiter, calls, sessions


def test_preflight_validates_profile_funds_contracts_without_order_or_login(scenario, capsys):
    config, auth, paper, limiter, calls, sessions = scenario
    result = preflight.run_checks("BANKNIFTY", config, auth, paper, limiter, date(2026, 12, 4))
    assert result["ok"] and result["expiry"] == "2026-12-29"
    assert result["lots"] == {"CE": 30, "PE": 30}
    assert [call[:2] for call in calls] == [
        ("GET", preflight.BASE_URL + "/profile"),
        ("GET", preflight.BASE_URL + "/fundlimit"),
        ("POST", preflight.BASE_URL + "/optionchain/expirylist"),
        ("POST", preflight.BASE_URL + "/optionchain"),
    ]
    assert all(call[2]["allow_redirects"] is False for call in calls)
    assert calls[-1][2]["json"]["UnderlyingSeg"] == "IDX_I"
    assert paper.option_contract_metadata.call_count == 2
    assert sessions[0].closed
    assert "private" not in repr(result)
    assert "private" not in capsys.readouterr().out
    auth.get_client_id.assert_called_once()
    auth.get_access_token.assert_called_once()


@pytest.mark.parametrize("flag", [
    "LIVE_TRADING_MODE", "ALLOW_LIVE_ORDERS", "LIVE_FEED_VALIDATED", "LIVE_ORDER_GUARD_VALIDATED",
])
def test_unsafe_guards_block_before_credentials_or_network(scenario, flag):
    config, auth, paper, limiter, calls, sessions = scenario
    setattr(config, flag, True)
    with pytest.raises(preflight.PreflightError, match="LIVE guard"):
        preflight.run_checks("BANKNIFTY", config, auth, paper, limiter, date(2026, 12, 4))
    auth.get_access_token.assert_not_called()
    assert not calls and not sessions


def test_http_rejection_does_not_retry_or_expose_response(scenario):
    config, auth, paper, limiter, calls, sessions = scenario

    def rejected(self, method, url, **kwargs):
        calls.append((method, url, kwargs))
        return SimpleNamespace(status_code=400, json=lambda: {"secret": "private-token"})

    limiter.PacedSession.request = rejected
    with pytest.raises(preflight.PreflightError) as error:
        preflight.run_checks("BANKNIFTY", config, auth, paper, limiter, date(2026, 12, 4))
    assert "HTTP 400" in str(error.value)
    assert "private" not in str(error.value)
    assert len(calls) == 1 and sessions[0].closed
    paper.load_master.assert_not_called()


def test_profile_mismatch_fails_before_fund_or_contract_calls(scenario):
    config, auth, paper, limiter, calls, sessions = scenario
    auth.get_client_id.return_value = "wrong-private-client"
    with pytest.raises(preflight.PreflightError, match="Profile identity"):
        preflight.run_checks("BANKNIFTY", config, auth, paper, limiter, date(2026, 12, 4))
    assert len(calls) == 1 and sessions[0].closed
    paper.load_master.assert_not_called()


def test_invalid_fund_balance_fails_before_contract_calls(scenario):
    config, auth, paper, limiter, calls, sessions = scenario
    request = limiter.PacedSession.request

    def malformed(self, method, url, **kwargs):
        response = request(self, method, url, **kwargs)
        if url.endswith("/fundlimit"):
            return SimpleNamespace(status_code=200, json=lambda: {"availabelBalance": None})
        return response

    limiter.PacedSession.request = malformed
    with pytest.raises(preflight.PreflightError, match="valid available balance"):
        preflight.run_checks("BANKNIFTY", config, auth, paper, limiter, date(2026, 12, 4))
    assert len(calls) == 2 and sessions[0].closed
    paper.load_master.assert_not_called()


def test_sensex_expiry_day_uses_next_contract(scenario):
    config, auth, paper, limiter, calls, sessions = scenario
    config.INDEX_SYMBOL = "SENSEX"
    config.PAPER_LIVE_EXPIRY_DAY_MODE = "next_expiry"
    paper.resolve_index_security_id = Mock(return_value="51")
    paper.select_active_expiry = Mock(side_effect=["2026-12-04", "2026-12-10"])
    paper.resolve_option_metadata = Mock(return_value={"lot_size": 20})
    result = preflight.run_checks("SENSEX", config, auth, paper, limiter, date(2026, 12, 4))
    assert result["expiry"] == "2026-12-10"
    assert paper.select_active_expiry.call_args_list[1].args[1] == date(2026, 12, 5)
    assert calls[-1][2]["json"]["Expiry"] == "2026-12-10"
    assert paper.resolve_option_metadata.call_count == 2
    paper.option_contract_metadata.assert_not_called()


def test_banknifty_skipped_nearer_expiry_is_not_ready(scenario):
    config, auth, paper, limiter, calls, sessions = scenario
    paper.select_active_expiry.return_value = "2026-12-28"
    with pytest.raises(preflight.PreflightError, match="earlier BANKNIFTY expiry"):
        preflight.run_checks("BANKNIFTY", config, auth, paper, limiter, date(2026, 12, 4))
    assert len(calls) == 3 and sessions[0].closed


def test_sensex_expiry_skip_blocks_option_chain(scenario):
    config, auth, paper, limiter, calls, sessions = scenario
    config.INDEX_SYMBOL = "SENSEX"
    config.PAPER_LIVE_EXPIRY_DAY_MODE = "skip"
    paper.resolve_index_security_id = Mock(return_value="51")
    paper.select_active_expiry = Mock(return_value="2026-12-04")
    with pytest.raises(preflight.PreflightError, match="blocks new entries"):
        preflight.run_checks("SENSEX", config, auth, paper, limiter, date(2026, 12, 4))
    assert len(calls) == 3 and sessions[0].closed


def test_preflight_rejects_order_endpoint_without_network():
    session = Mock()
    with pytest.raises(preflight.PreflightError, match="Unsupported"):
        preflight.api_json(session, "POST", "/orders", {})
    session.request.assert_not_called()


def test_parent_fails_closed_on_missing_workspace_without_printing_stderr(monkeypatch, capsys):
    def run(*args, **kwargs):
        raise OSError("private-token")

    monkeypatch.setattr(preflight.subprocess, "run", run)
    assert preflight.main([]) == 1
    output = capsys.readouterr().out
    assert "NOT READY" in output and "private-token" not in output


def test_parent_blocks_different_lock_directories(monkeypatch, capsys):
    def run(*args, **kwargs):
        name = args[0][-1]
        payload = {"ok": True, "directory": name, "expiry": "2026-12-29",
                   "lots": {"CE": 1, "PE": 1}}
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload))

    monkeypatch.setattr(preflight.subprocess, "run", run)
    assert preflight.main([]) == 1
    assert "Shared lock parity" in capsys.readouterr().out
