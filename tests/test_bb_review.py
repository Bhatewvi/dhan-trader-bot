import json

import pytest

from bb_review import COMPONENTS, review


def reports(tmp_path):
    trade = {"trade_id": "NIFTY:breakout:observed", "gross_pnl": 100,
             "modeled_fees": "20", "modeled_slippage_cost": "5"}
    report = {"mode": "BB_PAPER_INDEX_SPOT", "index": "NIFTY", "date": "2026-12-11",
              "run_kind": "PAPER_TRADING", "live_orders_enabled": False, "closed_trades": [trade]}
    path = tmp_path / "bb_paper_20261211.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    path.with_suffix(".jsonl").write_text(json.dumps({
        "event": "BAR_EVALUATED", "index": "NIFTY", "mode": report["mode"], "bar_source": "LIVE_STREAM",
    }) + "\n", encoding="utf-8")
    checks = tmp_path / "checks"
    checks.mkdir()
    (checks / path.name).write_text("invalid check report must not be read", encoding="utf-8")
    return trade, report, path


def test_progress_and_modeled_costs_do_not_claim_broker_confirmation(tmp_path):
    reports(tmp_path)
    result = review(tmp_path)
    assert result["qualifying_sessions"] == 1
    assert result["closed_trades"] == 1
    assert result["sessions_remaining"] == 19
    assert result["trades_remaining"] == 99
    assert result["trades"][0]["modeled_net_pnl"] == "75"
    assert result["trades"][0]["contract_note_fees"] == "UNVERIFIED"
    assert result["broker_confirmed_net_pnl"] is None


@pytest.mark.parametrize("fault", [None, "missing_component", "unknown", "duplicate", "negative", "missing_source"])
def test_fee_reconciliation_is_explicit_complete_and_still_paper(tmp_path, fault):
    trade, _, _ = reports(tmp_path)
    row = {"trade_id": trade["trade_id"], "source_document": "local-note",
           "fees": {key: "1" for key in COMPONENTS}}
    payload = {"trades": [row]}
    if fault == "missing_component":
        row["fees"].pop("stt")
    elif fault == "unknown":
        row["trade_id"] = "unknown"
    elif fault == "duplicate":
        payload["trades"].append(row)
    elif fault == "negative":
        row["fees"]["stt"] = "-1"
    elif fault == "missing_source":
        row.pop("source_document")
    path = tmp_path / "fees.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    if fault is not None:
        with pytest.raises((ValueError, RuntimeError)):
            review(tmp_path, path)
    else:
        result = review(tmp_path, path)
        assert result["reconciled_trades"] == 1
        assert result["trades"][0]["fee_reconciled_paper_net_pnl"] == "94"
        assert result["trades"][0]["broker_confirmed_net_pnl"] is None
