"""Read-only Bollinger PAPER sample progress and operator fee reconciliation."""

import argparse
import json
from decimal import Decimal, InvalidOperation
from pathlib import Path

from bb_risk import INDICES, amount

COMPONENTS = {"brokerage", "stt", "exchange", "sebi", "stamp_duty", "gst"}


def review(directory, reconciliation=None):
    directory = Path(directory)
    if not directory.is_dir():
        raise ValueError("Bollinger report directory is missing")
    trades, live_days, closed_days = {}, set(), set()
    index = None
    for path in sorted(directory.glob("bb_paper_*.json")):
        report = json.loads(path.read_text(encoding="utf-8"))
        if (
            report["mode"] != "BB_PAPER_INDEX_SPOT" or report["index"] not in INDICES
            or report["live_orders_enabled"] is not False
            or report.get("run_kind") == "READ_ONLY_CHECK"
        ):
            raise ValueError("Not a trading Bollinger PAPER report")
        if index is not None and index != report["index"]:
            raise ValueError("Mixed-index report directory")
        index = report["index"]
        events = path.with_suffix(".jsonl")
        if events.exists():
            with events.open(encoding="utf-8") as handle:
                for line in handle:
                    event = json.loads(line)
                    if event["index"] != index or event["mode"] != report["mode"]:
                        raise ValueError("Event/report identity mismatch")
                    if event["event"] == "BAR_EVALUATED" and event.get("bar_source") == "LIVE_STREAM":
                        live_days.add(report["date"])
        for trade in report["closed_trades"]:
            identity = trade.get("trade_id")
            if not isinstance(identity, str) or not identity or identity in trades:
                raise ValueError("Missing or duplicate trade_id; reconciliation required")
            gross = Decimal(str(trade["gross_pnl"]))
            if not gross.is_finite():
                raise ValueError("Invalid PAPER gross PnL")
            modeled = trade.get("modeled_fees")
            slippage = trade.get("modeled_slippage_cost")
            estimated = amount(modeled, "MODELED_FEES") if modeled is not None else None
            modeled_slippage = amount(slippage, "MODELED_SLIPPAGE") if slippage is not None else None
            trades[identity] = {
                "trade_id": identity, "gross_pnl": str(gross),
                "modeled_fees": str(estimated) if estimated is not None else "UNVERIFIED",
                "modeled_slippage_cost": str(modeled_slippage) if modeled_slippage is not None else "NOT_OBSERVED",
                "modeled_net_pnl": str(gross - estimated - modeled_slippage)
                if estimated is not None and modeled_slippage is not None else None,
                "contract_note_fees": "UNVERIFIED", "fee_reconciled_paper_net_pnl": None,
                "broker_confirmed_net_pnl": None, "broker_confirmed_fill": "NOT_OBSERVED",
            }
            closed_days.add(report["date"])
    reconciled = set()
    if reconciliation is not None:
        payload = json.loads(Path(reconciliation).read_text(encoding="utf-8"))
        for row in payload["trades"]:
            identity = row["trade_id"]
            if identity not in trades or identity in reconciled:
                raise ValueError("Unknown or duplicate reconciliation trade_id")
            if not isinstance(row.get("source_document"), str) or not row["source_document"].strip():
                raise ValueError("Reconciliation requires a source_document reference")
            if set(row["fees"]) != COMPONENTS:
                raise ValueError("Reconciliation requires all six fee components")
            fees = {key: amount(row["fees"][key], key.upper()) for key in sorted(COMPONENTS)}
            total = sum(fees.values(), Decimal(0))
            trades[identity].update(
                contract_note_fees={key: str(value) for key, value in fees.items()},
                contract_note_total=str(total),
                reconciliation_status="OPERATOR_SUPPLIED_NOT_INDEPENDENTLY_VERIFIED",
                fee_reconciled_paper_net_pnl=str(Decimal(trades[identity]["gross_pnl"]) - total),
                source_document=row["source_document"],
            )
            reconciled.add(identity)
    return {
        "index": index or "NOT_OBSERVED", "live_orders_enabled": False,
        "live_evaluation_sessions": len(live_days), "closed_trade_sessions": len(closed_days),
        "qualifying_sessions": len(live_days | closed_days), "session_target": 20,
        "closed_trades": len(trades), "trade_target": 100,
        "sessions_remaining": max(0, 20 - len(live_days | closed_days)),
        "trades_remaining": max(0, 100 - len(trades)), "reconciled_trades": len(reconciled),
        "broker_confirmed_net_pnl": None, "trades": list(trades.values()),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="One index's bb_paper directory (not checks)")
    parser.add_argument("--reconciliation", type=Path, help="Local operator-supplied fee JSON")
    args = parser.parse_args()
    print(json.dumps(review(args.directory, args.reconciliation), indent=2, allow_nan=False))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, KeyError, TypeError, OSError, InvalidOperation) as error:
        print(json.dumps({"event": "BB_REVIEW_FAILED", "reason": type(error).__name__}))
        raise SystemExit(1) from None
