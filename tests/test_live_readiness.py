import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pytest

import live_readiness


def ready_client():
    client = Mock(spec=["get_fund_limits", "get_order_list", "quote_data", "place_order"])
    client.get_fund_limits.return_value = {"status": "success", "data": {}}
    client.get_order_list.return_value = {"status": "success", "data": []}
    client.quote_data.return_value = {"status": "success", "data": {}}
    return client


def run_main(monkeypatch, client, profile_id="client"):
    context = Mock()
    context.get_client_id.return_value = "client"
    context.get_access_token.return_value = "token"
    monkeypatch.setattr(live_readiness, "get_dhan_context", lambda: context)
    monkeypatch.setattr(
        live_readiness, "verify_profile", lambda cid, token: {"dhanClientId": profile_id}
    )
    import dhanhq

    monkeypatch.setattr(dhanhq, "dhanhq", lambda ctx: client)
    import paper_live

    monkeypatch.setattr(paper_live, "load_master", lambda: pd.DataFrame())
    monkeypatch.setattr(paper_live, "select_future", lambda master, today: "58872")
    return live_readiness.main()


def test_readiness_passes_read_only_checks_without_placing_orders(monkeypatch, capsys):
    client = ready_client()
    assert run_main(monkeypatch, client) == 0
    client.place_order.assert_not_called()
    output = capsys.readouterr().out
    assert "[BLOCKED]" in output  # fail-closed guards are off by default
    assert "UNVERIFIED" in output
    assert "no orders are placed" in output.lower()


def test_readiness_fails_when_profile_mismatches(monkeypatch, capsys):
    client = ready_client()
    assert run_main(monkeypatch, client, profile_id="other") == 1
    assert "NOT READY" in capsys.readouterr().out


def test_readiness_fails_on_api_error_without_crashing(monkeypatch, capsys):
    client = ready_client()
    client.get_fund_limits.return_value = {"status": "failure"}
    assert run_main(monkeypatch, client) == 1
    output = capsys.readouterr().out
    assert "[FAIL] Funds API" in output
    client.place_order.assert_not_called()


def test_guard_states_reflect_fail_closed_defaults():
    states = dict(live_readiness.guard_states())
    assert states["ALLOW_LIVE_ORDERS"] is False
    assert states["LIVE_TRADING_MODE"] is False


@pytest.mark.skipif(os.name != "nt", reason="Windows batch launcher")
def test_batch_option_eight_runs_readiness_check(tmp_path):
    shutil.copyfile(
        Path(__file__).parents[1] / "run_trader.bat", tmp_path / "run_trader.bat"
    )
    shutil.copyfile(
        Path(__file__).parents[1] / "run_trader_NIFTY.bat", tmp_path / "run_trader_NIFTY.bat"
    )
    (tmp_path / "py.cmd").write_text(
        "@echo off\r\necho ARGS: %*\r\nexit /b 0\r\n", encoding="ascii"
    )
    env = os.environ.copy()
    env["PATH"] = str(tmp_path) + os.pathsep + env["PATH"]
    result = subprocess.run(
        [os.environ["COMSPEC"], "/d", "/c", "run_trader.bat"],
        cwd=tmp_path, env=env, input="8\n\n", capture_output=True,
        text=True, timeout=20,
    )
    assert f'ARGS: -3.13 -u "{tmp_path}\\live_readiness.py"' in result.stdout
    assert "No orders are placed" in result.stdout
    assert result.returncode == 0
