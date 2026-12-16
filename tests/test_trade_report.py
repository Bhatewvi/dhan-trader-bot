import csv
import hashlib
import json
import os
import subprocess
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from openpyxl import load_workbook

from scripts import generate_trade_report as report


def trade(**overrides):
    row = {
        "security_id": "123", "entry_time": "2026-12-04T10:00:00+05:30",
        "exit_time": "2026-12-04T10:10:00+05:30", "side": "CE",
        "strike": 25700, "quantity": 130, "entry_price": 191.75,
        "exit_price": 167.65, "exit_reason": "STOP_LOSS", "gross_pnl": -3133,
        "net_pnl": None, "entry_controls": {"stop_points": 20},
        "entry_quote": {"best_bid": 191.7, "best_ask": 191.75},
    }
    return {**row, **overrides}


def session(root, index, rows, *, filename="paper_live_test.json", metadata=True, namespace=True):
    directory = root / "artifacts"
    if namespace:
        directory /= index
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    payload = {"closed_trades": rows, "open_position": None, "live_orders_enabled": False}
    if metadata:
        payload["index_symbol"] = index
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


@pytest.mark.parametrize(("exchange", "expected"), [
    ("NSE_FNO", {"brokerage": "40.00", "stt": "33", "exchange": "14.71",
                 "sebi": "0.04", "stamp": "1", "gst": "9.86", "total": "98.61"}),
    ("BSE_FNO", {"brokerage": "40.00", "stt": "33", "exchange": "1.37",
                 "sebi": "0.04", "stamp": "1", "gst": "7.45", "total": "82.86"}),
])
def test_exact_requested_2026_fee_components(exchange, expected):
    fees = report.estimate_fees(Decimal("200"), Decimal("220"), 100, exchange)
    assert fees == {key: Decimal(value) for key, value in expected.items()}
    assert Decimal("2000") - fees["total"] == Decimal(
        "1901.39" if exchange == "NSE_FNO" else "1917.14"
    )


def test_half_rupee_taxes_round_half_up_and_gst_uses_displayed_components():
    fees = report.estimate_fees(Decimal("500"), Decimal("10"), 100, "NSE_FNO")
    assert fees == {
        "brokerage": Decimal("40"), "stt": Decimal("2"), "exchange": Decimal("17.87"),
        "sebi": Decimal("0.05"), "stamp": Decimal("2"), "gst": Decimal("10.43"),
        "total": Decimal("72.35"),
    }
    with pytest.raises(ValueError):
        report.estimate_fees(Decimal("100"), Decimal("100"), 0, "NSE_FNO")


def test_setup_breakdown_reports_estimated_net_metrics_and_cost_adjusted_breakeven():
    notes = []
    setup = "RSI+EMA9_VWAP"
    winner = report.normalize_trade(trade(
        entry_setup=setup, entry_price=200, exit_price=201, quantity=100,
        gross_pnl=100, exit_reason="TARGET",
        entry_time="2026-12-04T10:00:00+05:30",
        exit_time="2026-12-04T10:10:00+05:30",
    ), "NIFTY", "winner", notes)
    loser = report.normalize_trade(trade(
        entry_setup=setup, entry_price=200, exit_price=199, quantity=100,
        gross_pnl=-100, exit_reason="STOP_LOSS",
        entry_time="2026-12-04T10:10:00+05:30",
        exit_time="2026-12-04T10:20:00+05:30",
    ), "NIFTY", "loser", notes)

    row = report.setup_breakdowns([winner, loser])[0]
    average_cost = report.money((winner.fees["total"] + loser.fees["total"]) / 2)
    assert row["entry_setup"] == setup
    assert row["trades"] == 2
    assert row["win_rate_percent"] == Decimal("50.00")
    assert row["average_net_win_rupees"] == winner.estimated_net
    assert row["average_net_loss_rupees"] == loser.estimated_net
    assert row["average_round_trip_cost_rupees"] == average_cost
    assert row["net_expectancy_rupees"] == report.money(
        (winner.estimated_net + loser.estimated_net) / 2
    )
    assert row["stop_loss_frequency_percent"] == Decimal("50.00")
    assert row["cost_adjusted_breakeven_win_rate_percent"] == report.money(
        (Decimal("100") + average_cost) / Decimal("200") * 100
    )
    assert winner.ledger()["entry_setup"] == setup


@pytest.fixture
def workspaces(tmp_path):
    return {index: tmp_path / index for index in report.INDICES}


def test_multi_workspace_aggregation_and_read_only_exports(workspaces, tmp_path):
    paths = [
        session(workspaces["BANKNIFTY"], "BANKNIFTY", [trade(
            security_id="bank", entry_time="2026-12-04T09:25:00+05:30",
            exit_time="2026-12-04T09:40:00+05:30", entry_price=200, exit_price=220,
            quantity=100, gross_pnl=2000, exit_reason="TARGET", strike_selection={"itm_steps": 1},
        )]),
        session(workspaces["NIFTY"], "NIFTY", [trade()]),
        session(workspaces["SENSEX"], "SENSEX", [trade(
            security_id="sensex", entry_time="2026-12-04T13:30:00+05:30",
            exit_time="2026-12-04T14:10:00+05:30", entry_price=200, exit_price=200,
            quantity=40, gross_pnl=0, exit_reason="MAX_HOLD",
        )]),
    ]
    before = {path: hashlib.sha256(path.read_bytes()).digest() for path in paths}
    data = report.scan_artifacts(workspaces, date(2026, 12, 4), date(2026, 12, 4))
    summary = report.summarize(data.trades)
    assert (summary["trades"], summary["wins"], summary["losses"], summary["breakeven"]) == (3, 1, 1, 1)
    assert summary["gross_pnl"] == Decimal("-1133")
    assert summary["win_rate_percent"] == Decimal("33.33")
    assert summary["max_drawdown_rupees"] == Decimal("3133")
    assert summary["max_consecutive_losses"] == 1
    nifty = next(value for value in data.trades if value.index == "NIFTY")
    assert nifty.overshoot == Decimal("4.10")
    assert nifty.ledger()["stop_overshoot_rupees"] == Decimal("533.00")
    assert nifty.spread_points == Decimal("0.05")
    assert nifty.observations["broker_net_pnl"] == report.UNVERIFIED
    assert nifty.observations["mfe_points"] is None
    assert nifty.observations["entry_rsi"] is None
    markdown_path, excel_path = report.export_reports(data, tmp_path / "output", "test")
    markdown = markdown_path.read_text(encoding="utf-8")
    assert "533.00" in markdown and "NOT_OBSERVED" in markdown
    assert "ESTIMATED_DHAN_2026_SCHEDULE" in markdown
    assert "Per-setup breakdown" in markdown
    assert "(L + C) / (W + L)" in markdown
    assert "Observed closed-trade midday entries: **0**" in markdown
    assert excel_path.suffix == ".xlsx"
    assert not list(excel_path.parent.glob("*.csv"))
    book = load_workbook(excel_path)
    assert len(book.sheetnames) == 17
    assert len(book["Dashboard"]._charts) == 2
    assert book["Dashboard"]["A6"].value == 3
    for column, key in (("G", "gross_pnl"), ("H", "estimated_charges"), ("I", "estimated_net_pnl")):
        assert Decimal(str(book["Dashboard"][column + "15"].value)) == summary[key]
    assert book["Trade Ledger"].tables
    assert book["Setup Breakdown"].tables
    assert book["Trade Ledger"].freeze_panes == "D7"
    assert book["Trade Ledger"]["A7"].value == datetime(2026, 12, 4, 9, 25)
    assert book["Trade Ledger"]["N7"].value == 1901.39
    assert book["Trade Ledger"]["P8"].value == 533
    assert book["Trade Ledger"]["D7"].data_type == "s"
    columns = list(data.trades[0].ledger())
    ledger = [dict(zip(columns, row)) for row in
              book["Detailed Ledger"].iter_rows(min_row=7, max_row=9, values_only=True)]
    assert ledger[1]["mfe_points"] == report.NOT_OBSERVED
    assert ledger[1]["broker_net_pnl"] == report.UNVERIFIED
    assert ledger[0]["estimated_total"] == 98.61
    assert ledger[0]["quantity"] == 100
    assert all(cell.data_type != "f" for sheet in book for row in sheet for cell in row)
    book.close()
    for path in paths:
        assert hashlib.sha256(path.read_bytes()).digest() == before[path]
        assert json.loads(path.read_text())["live_orders_enabled"] is False


def test_duplicate_legacy_and_foreign_workspace_index_attribution(workspaces):
    # A copied NIFTY namespace in SENSEX remains NIFTY, not a SENSEX trade.
    session(workspaces["NIFTY"], "NIFTY", [trade()])
    session(workspaces["SENSEX"], "NIFTY", [trade()], metadata=False)
    for root in (workspaces["BANKNIFTY"], workspaces["SENSEX"]):
        session(root, "BANKNIFTY", [trade(security_id="unidentified")],
                filename="paper_live_legacy.json", metadata=False, namespace=False)
    # Identical numeric IDs/fills in a different index are not duplicate contracts.
    session(workspaces["BANKNIFTY"], "BANKNIFTY", [trade()])
    data = report.scan_artifacts(workspaces)
    assert sorted(value.index for value in data.trades) == ["BANKNIFTY", "NIFTY"]
    assert data.duplicates == 2 and data.unknown_index == 1
    assert any("INDEX=NOT_OBSERVED" in note for note in data.notes)
    assert len(report.scan_artifacts(workspaces, index="NIFTY").trades) == 1


def test_csv_legacy_optional_fields_and_unsafe_aggregate_exclusion(workspaces):
    directory = workspaces["BANKNIFTY"] / "artifacts" / "BANKNIFTY"
    directory.mkdir(parents=True)
    with (directory / "trade_legacy.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=[
            "entry_timestamp", "exit_timestamp", "buy_price", "sell_price", "qty", "option_side", "exit_reason",
        ])
        writer.writeheader()
        writer.writerow({
            "entry_timestamp": "2026-12-04T05:30:00Z", "exit_timestamp": "2026-12-04T05:45:00Z",
            "buy_price": 100, "sell_price": 110, "qty": 10, "option_side": "PE", "exit_reason": "SESSION_END",
        })
    research = directory.parent / "research"
    research.mkdir()
    (research / "trades_aggregate.csv").write_text("trades,net_rs\n100,12345\n")
    data = report.scan_artifacts(workspaces)
    assert len(data.trades) == 1
    value = data.trades[0]
    assert value.entry_time.hour == 11 and value.entry_time.minute == 0
    assert value.gross_pnl == Decimal("100")
    assert value.observations["gross_basis"] == "DERIVED_FROM_RECORDED_FILLS"
    assert value.exit_reason == "EOD_SQUARE_OFF" and value.nominal_stop is None
    assert value.spread_bps is None and value.itm_steps is None


def test_incomplete_rejection_record_does_not_hide_later_events_or_duplicate_copies(workspaces):
    source = session(workspaces["NIFTY"], "NIFTY", [trade()])
    payload = {
        "reason": "SPREAD_LIMIT", "security_id": "123",
        "local_time_ist": "2026-12-04T10:00:00+05:30",
        "suppressed_repeats": 0,
    }
    content = "WARNING PAPER_QUOTE_REJECTED " + json.dumps(payload) + "\n"
    content += 'WARNING PAPER_QUOTE_REJECTED {"reason":\n'
    payload.update(local_time_ist="2026-12-04T10:02:00+05:30", suppressed_repeats=2)
    content += "WARNING PAPER_QUOTE_REJECTED " + json.dumps(payload) + "\n"
    log = source.parent / "paper_runner_test.log"
    log.write_text(content, encoding="utf-16")
    copied = workspaces["SENSEX"] / "artifacts" / "NIFTY" / log.name
    copied.parent.mkdir(parents=True)
    copied.write_bytes(log.read_bytes())
    before = log.read_bytes()
    data = report.scan_artifacts(workspaces, date(2026, 12, 4), date(2026, 12, 4))
    assert data.rejections == {("NIFTY", "SPREAD_LIMIT"): 4}
    assert len(data.trades) == 1
    assert any("incomplete rejection record" in note and report.UNVERIFIED in note for note in data.notes)
    assert log.read_bytes() == before


@pytest.mark.parametrize("with_rejections", [False, True])
def test_rejection_coverage_is_disclosed_in_markdown_and_workbook(tmp_path, with_rejections):
    data = report.ReportData()
    if with_rejections:
        data.rejections[("NIFTY", "LTT_FUTURE")] = 22

    markdown_path, excel_path = report.export_reports(data, tmp_path, "test")
    warning = r"workspace logs\trading.log and other logs are not scanned"
    assert warning in markdown_path.read_text(encoding="utf-8")
    book = load_workbook(excel_path)
    assert any(
        warning in str(cell.value)
        for row in book["Data Quality"].iter_rows()
        for cell in row
    )
    book.close()


@pytest.mark.parametrize(("clock", "expected"), [
    ("09:24:59", "OUTSIDE_WINDOWS"), ("09:25:00", "09:25-11:30"),
    ("11:30:00", "11:30-13:30"), ("13:30:00", "13:30-14:20"),
    ("14:20:00", "14:20-15:30"), ("15:30:00", "OUTSIDE_WINDOWS"),
])
def test_ist_window_boundaries(clock, expected):
    assert report.session_bucket(datetime.fromisoformat("2026-12-04T" + clock + "+05:30")) == expected


def test_hold_boundaries_and_exit_chronology_drawdown():
    assert [report.hold_bucket(Decimal(value)) for value in ("899", "900", "1800", "2700", "3600", "3601")] == [
        "<15m", "15-30m", "30-45m", "45-60m", "45-60m", ">60m",
    ]
    rows = [
        trade(entry_time="2026-12-04T09:30:00+05:30", exit_time="2026-12-04T11:00:00+05:30",
              entry_price=10, exit_price=5, quantity=10, gross_pnl=-50),
        trade(entry_time="2026-12-04T09:40:00+05:30", exit_time="2026-12-04T10:00:00+05:30",
              entry_price=10, exit_price=20, quantity=10, gross_pnl=100),
        trade(entry_time="2026-12-04T10:30:00+05:30", exit_time="2026-12-04T11:30:00+05:30",
              entry_price=10, exit_price=8, quantity=10, gross_pnl=-20),
    ]
    values = [report.normalize_trade(row, "NIFTY", "mock", []) for row in rows]
    summary = report.summarize(values)
    assert summary["max_drawdown_rupees"] == Decimal("70")
    assert summary["max_consecutive_losses"] == 2
    assert summary["profit_factor"] == Decimal("1.43")
    assert summary["gross_expectancy"] == Decimal("10")
    assert summary["average_loss_points"] == Decimal("-3.50")


def test_missing_nominal_stop_is_not_inferred_from_mutable_stop_and_broker_status_is_explicit():
    notes = []
    value = report.normalize_trade(trade(
        entry_controls={}, initial_stop_loss=None, stop_loss=185,
        net_pnl=-3200, fees={"total": 67},
    ), "NIFTY", "mock", notes)
    assert value.nominal_stop is None and value.overshoot is None
    assert value.observations["reported_net_pnl"] == Decimal("-3200")
    assert value.observations["broker_net_pnl"] == report.UNVERIFIED
    confirmed = report.normalize_trade(trade(
        broker_confirmed=True, net_pnl=-3200, fees={"total": 67},
    ), "NIFTY", "mock", [])
    assert confirmed.observations["broker_net_pnl"] == Decimal("-3200")
    assert confirmed.observations["broker_fees"] == Decimal("67")
    assert confirmed.estimated_net != Decimal("-3200")
    assert "1/1" in report.executive_summary(report.ReportData(trades=[confirmed]))


def test_invalid_rows_and_old_fee_schedule_are_explicit_not_silent(workspaces):
    path = session(workspaces["NIFTY"], "NIFTY", [
        trade(entry_price=float("nan")), trade(quantity=-1),
        trade(entry_time="2026-12-04T10:00:00"),
        trade(entry_time="2026-03-31T10:00:00+05:30", exit_time="2026-03-31T10:01:00+05:30"),
        trade(entry_quote={"spread_bps": "invalid"}, gross_pnl=-3100),
    ])
    before = path.read_bytes()
    data = report.scan_artifacts(workspaces)
    assert data.excluded == 3 and len(data.trades) == 2
    assert data.trades[0].fees is None
    assert report.summarize(data.trades)["estimated_net_pnl"] == report.UNVERIFIED
    assert any("predates" in note for note in data.notes)
    assert any("invalid optional spread bps" in note for note in data.notes)
    assert any("differs from fill arithmetic" in note for note in data.notes)
    assert path.read_bytes() == before
    old_win = report.normalize_trade(trade(
        entry_time="2026-03-31T10:00:00+05:30", exit_time="2026-03-31T10:10:00+05:30",
        entry_price=100, exit_price=101, quantity=10, gross_pnl=10, exit_reason="TARGET",
    ), "NIFTY", "old", [])
    assert report.loss_diagnosis([old_win])["gross_winners_consumed_by_fees"] == report.UNVERIFIED


def test_cli_is_credential_free_offline_and_filters_dates(workspaces, tmp_path):
    root = workspaces["NIFTY"]
    path = session(root, "NIFTY", [
        trade(), trade(entry_time="2026-12-03T10:00:00+05:30", exit_time="2026-12-03T10:10:00+05:30"),
    ])
    before = path.read_bytes()
    script = Path(report.__file__).resolve()
    program = r"""
import runpy, sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).parent))
def guard(event, args):
    if event == 'open' and isinstance(args[0], (str, bytes)):
        if Path(args[0]).name in {'.env', '.dhan_token.json'}:
            raise RuntimeError('credential access forbidden')
    if event == 'socket.connect':
        raise RuntimeError('network access forbidden')
    if event == 'import' and args[0] in {'auth', 'config', 'dhanhq', 'requests', 'dotenv'}:
        raise RuntimeError('trading imports forbidden')
sys.addaudithook(guard)
module = runpy.run_path(sys.argv[1])
main = module['main']
main.__globals__['WORKSPACES'] = {'NIFTY': Path(sys.argv[2])}
raise SystemExit(main(['--date','2026-12-04','--index','NIFTY','--output-dir',sys.argv[3]]))
"""
    output = tmp_path / "reports"
    result = subprocess.run(
        [sys.executable, "-c", program, str(script), str(root), str(output)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "STOP_LOSS overshoot" in result.stdout
    assert len(list(output.glob("*.md"))) == len(list(output.glob("*.xlsx"))) == 1
    assert not list(output.glob("*.csv"))
    assert "Excel:" in result.stdout and "CSV:" not in result.stdout
    book = load_workbook(next(output.glob("*.xlsx")))
    assert book["Trade Ledger"].max_row == 7
    book.close()
    assert path.read_bytes() == before


def test_excel_empty_selection_and_unknown_fee_equity_do_not_invent_values(workspaces, tmp_path):
    _, empty_path = report.export_reports(report.ReportData(), tmp_path, "empty")
    empty = load_workbook(empty_path)
    assert len(empty.sheetnames) == 17
    assert empty["Dashboard"]["A6"].value == empty["Dashboard"]["J6"].value == 0
    assert empty["Trade Ledger"].max_row == empty["Equity Curve"].max_row == 6
    assert not empty["Trade Ledger"].tables
    empty.close()
    session(workspaces["NIFTY"], "NIFTY", [
        trade(security_id="old", entry_time="2026-03-31T10:00:00+05:30",
              exit_time="2026-03-31T10:10:00+05:30"),
        trade(entry_price="1E+2"),
    ])
    data = report.scan_artifacts(workspaces)
    data.trades[0].sources = ["=1+1"]
    _, path = report.export_reports(data, tmp_path, "mixed known/unknown fees")
    book = load_workbook(path)
    assert len(book.sheetnames) == 17 and len(book["Dashboard"]._charts) == 2
    assert book["Dashboard"]["J6"].value == report.UNVERIFIED
    source_column = list(data.trades[0].ledger()).index("source") + 1
    assert book["Detailed Ledger"].cell(7, source_column).value == "=1+1"
    assert book["Detailed Ledger"].cell(7, source_column).data_type == "s"
    assert book["Trade Ledger"]["M7"].value == book["Trade Ledger"]["N7"].value == report.UNVERIFIED
    assert isinstance(book["Trade Ledger"]["N8"].value, (int, float))
    assert book["Trade Ledger"]["I8"].value == 100
    assert book["Trade Ledger"]["I8"].data_type == "n"
    for row in (8, 9):
        assert book["Equity Curve"][f"H{row}"].value == report.UNVERIFIED
        assert book["Equity Curve"][f"J{row}"].value == report.UNVERIFIED
        assert isinstance(book["Equity Curve"][f"G{row}"].value, (int, float))
    assert book["Dashboard"]._charts[1].series[1].val.numRef.f.endswith("!$H$7")
    book.close()


def test_cli_reports_missing_excel_dependency_without_csv_fallback(monkeypatch, tmp_path, capsys):
    import builtins

    original_import = builtins.__import__

    def missing_excel(name, *args, **kwargs):
        if name.endswith("trade_report_excel"):
            raise ModuleNotFoundError("openpyxl unavailable", name="openpyxl")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", missing_excel)
    monkeypatch.setattr(report, "scan_artifacts", lambda **kwargs: report.ReportData())
    assert report.main(["--output-dir", str(tmp_path)]) == 1
    assert 'pip install "openpyxl>=3.1.5"' in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows reporting launcher")
def test_batch_sets_location_generates_excel_and_preserves_cli_failure(tmp_path):
    launcher = Path(report.__file__).resolve().parents[1] / "run_trade_report.bat"
    output = tmp_path / "reports with spaces"
    command = f'"{os.environ["COMSPEC"]}" /d /s /c ""{launcher}" --date 1900-01-01 --output-dir "{output}""'
    completed = subprocess.run(command, cwd=tmp_path, input="\n", capture_output=True,
                               text=True, timeout=60, check=False)
    assert completed.returncode == 0, completed.stderr
    assert "Excel:" in completed.stdout and "index=ALL" in next(output.glob("*.md")).read_text()
    assert len(list(output.glob("*.xlsx"))) == 1 and not list(output.glob("*.csv"))
    book = load_workbook(next(output.glob("*.xlsx")))
    assert len(book.sheetnames) == 17 and book["Dashboard"]["A6"].value == 0
    book.close()
    failed = subprocess.run(
        f'"{os.environ["COMSPEC"]}" /d /s /c ""{launcher}" --unknown-option"',
        cwd=tmp_path, input="\n", capture_output=True, text=True, timeout=30, check=False,
    )
    assert failed.returncode == 2


def test_cli_rejects_conflicting_or_reversed_date_filters():
    for arguments in (
        ["--date", "2026-12-04", "--start-date", "2026-12-01"],
        ["--start-date", "2026-12-04", "--end-date", "2026-12-01"],
    ):
        with pytest.raises(SystemExit) as failure:
            report.main(arguments)
        assert failure.value.code == 2


def test_loss_diagnosis_distinguishes_fee_drag_overshoot_and_cross_strike_reentry():
    stopped = report.normalize_trade(trade(
        security_id="old", entry_time="2026-12-04T09:30:00+05:30",
        exit_time="2026-12-04T09:40:00+05:30",
        entry_price=100, exit_price=90, quantity=1, gross_pnl=-10,
        entry_controls={"stop_points": 5},
    ), "NIFTY", "first", [])
    small_win = report.normalize_trade(trade(
        security_id="new", strike=25750, entry_time="2026-12-04T09:50:00+05:30",
        exit_time="2026-12-04T09:55:00+05:30",
        entry_price=100, exit_price=105, quantity=1, gross_pnl=5, exit_reason="TARGET",
        entry_indicators={"ema_9": 100, "rsi": 65, "close": 110, "vwap": 105},
        exit_last_trade_time="2026-12-04T09:54:58.750000+05:30",
    ), "NIFTY", "second", [])
    other_index = report.normalize_trade(trade(
        entry_time="2026-12-04T09:45:00+05:30",
        exit_time="2026-12-04T09:49:00+05:30",
    ), "BANKNIFTY", "other-index", [])
    diagnosis = report.loss_diagnosis([stopped, small_win])
    assert diagnosis["known_stop_overshoot_rupees"] == Decimal("5")
    assert diagnosis["gross_winners_consumed_by_fees"] == 1
    assert diagnosis["reentries_after_loss"] == diagnosis["reentries_within_15m"] == 1
    assert diagnosis["gross_breakeven_win_rate_percent"] == Decimal("66.67")
    pairs = report.reentries_after_loss([other_index, small_win, stopped])
    assert pairs == [(stopped, small_win, Decimal("10"))]
    assert small_win.observations["entry_ema"] == Decimal("100")
    assert small_win.observations["exit_ltt_age_seconds"] == Decimal("1.25")
    assert small_win.observations["exit_ltt_age_basis"] == "DERIVED_FROM_RECORDED_TIMESTAMPS"
    text = report.report_markdown(report.ReportData(trades=[stopped, small_win]), "test")
    assert "Loss Root-Cause & Optimization Diagnosis" in text
    assert "ALREADY INCLUDED" in text and "not causal" in text
    assert "Tick-level slippage/depth-update timing: NOT_OBSERVED" in text
    assert "request-to-stop timeline: UNVERIFIED" in text
    assert "hard PAPER entry windows" in text
    assert "against the unchanged default" not in text


def test_entry_spread_points_are_read_from_recorded_quote():
    recorded = report.normalize_trade(trade(
        entry_quote={"spread_points": 1.25},
    ), "NIFTY", "recorded", [])
    assert recorded.spread_points == Decimal("1.25")


def test_overshoot_correlations_require_paired_nonconstant_samples():
    trades = [
        report.normalize_trade(trade(
            security_id=str(value), entry_price=100, exit_price=95-value,
            quantity=1, gross_pnl=-5-value, entry_controls={"stop_points": 5},
            exit_quote={"ltt_age_seconds": value},
        ), "NIFTY", str(value), []) for value in (1, 2, 3)
    ]
    assert report.overshoot_correlation(trades, "exit_ltt_age_seconds") == (3, Decimal("1"))
    assert report.overshoot_correlation(trades, "entry_spread_bps") == (3, report.UNVERIFIED)
    assert report.overshoot_correlation(trades[:2], "exit_ltt_age_seconds") == (2, report.UNVERIFIED)
