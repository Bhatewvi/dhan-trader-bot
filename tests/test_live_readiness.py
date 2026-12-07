import os
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pytest

import live_readiness


NOW = datetime(2026, 12, 1, 10, 0, tzinfo=live_readiness.IST)
EXPIRY = "2026-12-29"


def ready_client():
    client = Mock(spec=["get_fund_limits", "get_order_list", "expiry_list",
                        "option_chain", "quote_data", "place_order"])
    client.get_fund_limits.return_value = {"status": "success", "data": {}}
    client.get_order_list.return_value = {"status": "success", "data": []}
    client.expiry_list.return_value = {"status": "success", "data": {"data": [EXPIRY]}}
    client.option_chain.return_value = {"status": "success", "data": {"data": {
        "last_price": 64000,
        "oc": {"64000": {"ce": {"security_id": 12345}, "pe": {"security_id": 12346}}},
    }}}
    option = {
        "last_trade_time": NOW.strftime("%d/%m/%Y %H:%M:%S"),
        "depth": {"buy": [{"price": 100, "quantity": 1000}],
                  "sell": [{"price": 101, "quantity": 1000}]},
    }
    client.quote_data.return_value = {"status": "success", "data": {"data": {
        "IDX_I": {"25": {"last_price": 64000}},
        "BSE_FNO": {
            "58872": {"last_price": 64001, "volume": 100,
                      "last_trade_time": NOW.strftime("%d/%m/%Y %H:%M:%S")},
            "12345": option.copy(), "12346": option.copy(),
        },
    }}}
    return client


def instrument_master():
    rows = [
        {"SEM_EXM_EXCH_ID": "BSE", "SEM_SEGMENT": "I", "SEM_INSTRUMENT_NAME": "INDEX",
         "SEM_TRADING_SYMBOL": "SENSEX", "SEM_SMST_SECURITY_ID": "25"},
        {"SEM_EXM_EXCH_ID": "BSE", "SEM_SEGMENT": "D", "SEM_INSTRUMENT_NAME": "FUTIDX",
         "SEM_TRADING_SYMBOL": "SENSEX-DEC-FUT", "SEM_SMST_SECURITY_ID": "58872",
         "SEM_EXPIRY_DATE": EXPIRY},
    ]
    for side, security_id in (("CE", "12345"), ("PE", "12346")):
        rows.append({
            "SEM_EXM_EXCH_ID": "BSE", "SEM_SEGMENT": "D", "SEM_INSTRUMENT_NAME": "OPTIDX",
            "SEM_TRADING_SYMBOL": f"SENSEX-DEC-64000-{side}",
            "SEM_SMST_SECURITY_ID": security_id, "SEM_EXPIRY_DATE": EXPIRY,
            "SEM_STRIKE_PRICE": "64000", "SEM_OPTION_TYPE": side,
            "SEM_LOT_UNITS": "30", "SEM_TICK_SIZE": "5",
        })
    return pd.DataFrame(rows)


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

    monkeypatch.setattr(paper_live, "load_master", instrument_master)
    monkeypatch.setattr(paper_live, "INDEX_SYMBOL", "SENSEX")
    monkeypatch.setattr(paper_live, "OPTION_EXCHANGE_SEGMENT", "BSE_FNO")
    monkeypatch.setattr(live_readiness.config, "INDEX_SYMBOL", "SENSEX")
    monkeypatch.setattr(live_readiness.config, "INDEX_EXCHANGE_SEGMENT", "IDX_I")
    monkeypatch.setattr(live_readiness.config, "OPTION_EXCHANGE_SEGMENT", "BSE_FNO")
    monkeypatch.setattr(live_readiness.config, "FUTURES_EXCHANGE_SEGMENT", "BSE_FNO")
    monkeypatch.setattr(live_readiness.config, "PAPER_LIVE_ITM_STEPS", 0)
    monkeypatch.setattr(live_readiness.config, "PAPER_LIVE_SKIP_EXPIRY_DAY", False)
    monkeypatch.setattr(live_readiness.config, "NUM_LOTS", 1)
    clock = Mock(wraps=datetime)
    clock.now.return_value = NOW
    clock.strptime = datetime.strptime
    monkeypatch.setattr(live_readiness, "datetime", clock)
    return live_readiness.main()


def test_readiness_passes_read_only_checks_without_placing_orders(monkeypatch, capsys):
    client = ready_client()
    assert run_main(monkeypatch, client) == 0
    client.place_order.assert_not_called()
    output = capsys.readouterr().out
    assert "[BLOCKED]" in output  # fail-closed guards are off by default
    assert "UNVERIFIED" in output
    assert "no orders are placed" in output.lower()
    assert "index=SENSEX spot_segment=IDX_I derivative_segment=BSE_FNO" in output
    client.expiry_list.assert_called_once_with(25, "IDX_I")
    client.option_chain.assert_called_once_with(25, "IDX_I", EXPIRY)
    client.quote_data.assert_called_once_with({"IDX_I": [25], "BSE_FNO": [58872, 12345, 12346]})


def test_readiness_rejects_empty_successful_quote(monkeypatch, capsys):
    client = ready_client()
    client.quote_data.return_value = {"status": "success", "data": {}}
    assert run_main(monkeypatch, client) == 1
    assert "quote price or futures volume missing or invalid" in capsys.readouterr().out
    client.place_order.assert_not_called()


def test_readiness_rejects_stale_futures_quote(monkeypatch, capsys):
    client = ready_client()
    future = client.quote_data.return_value["data"]["data"]["BSE_FNO"]["58872"]
    future["last_trade_time"] = (NOW - timedelta(seconds=31)).strftime("%d/%m/%Y %H:%M:%S")
    assert run_main(monkeypatch, client) == 1
    assert "Futures last-trade timestamp stale" in capsys.readouterr().out


def test_readiness_rejects_invalid_chain_without_disclosing_vendor_error(monkeypatch, capsys):
    client = ready_client()
    client.option_chain.side_effect = RuntimeError("sensitive-placeholder")
    assert run_main(monkeypatch, client) == 1
    assert "sensitive-placeholder" not in capsys.readouterr().out
    client.place_order.assert_not_called()


def test_readiness_rejects_malformed_option_chain(monkeypatch, capsys):
    client = ready_client()
    client.option_chain.return_value = {"status": "success", "data": {"data": {}}}
    assert run_main(monkeypatch, client) == 1
    assert "Option chain missing or malformed" in capsys.readouterr().out
    client.quote_data.assert_not_called()


def test_readiness_rejects_mismatched_contract_master(monkeypatch, capsys):
    client = ready_client()
    master = instrument_master()
    master.loc[master["SEM_SMST_SECURITY_ID"] == "12345", "SEM_OPTION_TYPE"] = "PE"
    monkeypatch.setitem(run_main.__globals__, "instrument_master", lambda: master)
    assert run_main(monkeypatch, client) == 1
    assert "[FAIL] Market data" in capsys.readouterr().out
    client.quote_data.assert_not_called()


def test_readiness_rate_limit_fails_closed(monkeypatch, capsys):
    client = ready_client()
    client.quote_data.return_value = {"status": "failure", "remarks": {"error_code": "RL001"}}
    assert run_main(monkeypatch, client) == 1
    assert "DhanRateLimitError" in capsys.readouterr().out
    client.place_order.assert_not_called()


def test_readiness_rejects_stale_option_quote(monkeypatch, capsys):
    client = ready_client()
    quote = client.quote_data.return_value["data"]["data"]["BSE_FNO"]["12345"]
    quote["last_trade_time"] = (NOW - timedelta(seconds=31)).strftime("%d/%m/%Y %H:%M:%S")
    assert run_main(monkeypatch, client) == 1
    assert "CE option quote rejected: LTT_STALE" in capsys.readouterr().out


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
        Path(__file__).parents[1] / "run_trader_SENSEX.bat", tmp_path / "run_trader.bat"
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


@pytest.mark.skipif(os.name != "nt", reason="Windows batch launcher")
@pytest.mark.parametrize("exit_code", [0, 7])
def test_batch_option_nine_runs_multi_index_validation(tmp_path, exit_code):
    shutil.copyfile(
        Path(__file__).parents[1] / "run_trader_SENSEX.bat", tmp_path / "run_trader.bat"
    )
    (tmp_path / "py.cmd").write_text(
        f"@echo off\r\necho ARGS: %*\r\nexit /b {exit_code}\r\n", encoding="ascii"
    )
    env = os.environ.copy()
    env["PATH"] = str(tmp_path) + os.pathsep + env["PATH"]
    result = subprocess.run(
        [os.environ["COMSPEC"], "/d", "/c", "run_trader.bat"],
        cwd=tmp_path, env=env, input="9\n\n", capture_output=True,
        text=True, timeout=20,
    )
    assert 'ARGS: -3.13 -u "F:\\Playwright\\Finance\\Working\\dhan-trader-bot\\scripts\\validate_token.py"' in result.stdout
    assert "No orders are placed" in result.stdout
    assert result.returncode == exit_code
