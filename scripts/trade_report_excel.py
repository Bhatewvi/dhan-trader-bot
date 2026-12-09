"""Presentation-only Excel export of the reporter's normalized ledger and Markdown."""

import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.cell.cell import Cell
from openpyxl.chart import BarChart, LineChart, Reference
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo
from openpyxl.worksheet.worksheet import Worksheet

IST = ZoneInfo("Asia/Kolkata")
NAVY, TEAL, RED = "16324F", "087E8B", "B42318"
MONEY = '"\u20b9" #,##0.00;[Red]("\u20b9" #,##0.00);"\u20b9" 0.00'
SHEETS = (
    "Dashboard", "Read Me", "Performance", "Fees", "Diagnosis", "Re-entries",
    "Stop Quality", "Optimization Plan", "Exit Reasons", "Strike Analysis",
    "Time Windows", "Hold Durations", "Data Quality", "Trade Ledger",
    "Detailed Ledger", "Equity Curve", "Setup Breakdown",
)
TEXT_FIELDS = {
    "index", "security_id", "expiry", "side", "exit_reason", "fee_basis", "gross_basis",
    "broker_net_status", "broker_fee_status", "entry_ltt_age_basis", "exit_ltt_age_basis",
    "source", "session_window", "hold_bucket", "entry_setup",
}
COMPACT_FIELDS = (
    "entry_time_ist", "exit_time_ist", "index", "security_id", "strike", "side",
    "quantity", "hold_minutes", "entry_price", "exit_price", "exit_reason", "gross_pnl",
    "estimated_charges", "estimated_net_pnl", "stop_overshoot_points",
    "stop_overshoot_rupees", "broker_net_status", "entry_setup",
)


def clean(value: str) -> str:
    return value.replace("**", "").replace("`", "").replace("\\|", "|").strip()


def friendly(value: str) -> str:
    words = clean(value).replace("_", " ")
    for old, new in (("rupees", "(INR)"), ("pnl", "P&L"), ("percent", "(%)"),
                     ("itm", "ITM"), ("ltt", "LTT"), ("mfe", "MFE"), ("mae", "MAE"),
                     ("ema", "EMA"), ("rsi", "RSI")):
        words = re.sub(r"\b" + old + r"\b", new, words, flags=re.IGNORECASE)
    return words[:1].upper() + words[1:]


def number_format(label: str) -> str:
    label = label.lower()
    if "%" in label or "percent" in label:
        return "0.00%"
    if "age_seconds" in label or "age s" in label:
        return "0.000000"
    if re.search(r"inr|rupees|pnl|charges|brokerage|stt|exchange|sebi|stamp|gst|"
                 r"expectancy|largest_win|largest_loss|average_fee", label):
        return MONEY
    return "#,##0.00#;[Red](#,##0.00#);0"


def native(value: object, label: str = "") -> str | int | float | datetime:
    if isinstance(value, bool):
        return value
    text = str(value) if value is not None else "NOT_OBSERVED"
    if label.endswith("_time_ist") and text not in {"NOT_OBSERVED", "UNVERIFIED"}:
        return datetime.fromisoformat(text).astimezone(IST).replace(tzinfo=None)
    if label not in TEXT_FIELDS and (
        isinstance(value, (int, float, Decimal)) or re.fullmatch(r"[+-]?\d+(?:\.\d+)?", text)
    ):
        result = Decimal(text)
        if "%" in label or "percent" in label:
            result /= 100
        return int(result) if result == result.to_integral_value() else float(result)
    return text


def put(cell: Cell, value: object, label: str = "") -> None:
    cell.value = native(value, label)
    cell.font = Font(name="Aptos", size=10, color=NAVY)
    cell.alignment = Alignment(vertical="center", wrap_text=isinstance(cell.value, str))
    if isinstance(cell.value, str):
        # Source text is never an Excel formula, even when it begins with "=".
        cell.data_type = "s"
        if cell.value == "UNVERIFIED":
            cell.fill = PatternFill("solid", fgColor="FFF1CC")
        elif cell.value == "NOT_OBSERVED":
            cell.fill = PatternFill("solid", fgColor="F2F4F7")
    elif isinstance(cell.value, datetime):
        cell.number_format = "dd-mmm-yyyy hh:mm:ss"
    else:
        cell.number_format = number_format(label)


class ReportBook:
    def __init__(self, title: str):
        self.wb = Workbook()
        self.wb.remove(self.wb.active)
        self.wb.properties.title = title
        self.wb.properties.subject = "Read-only multi-index PAPER trade analytics"
        self.wb.properties.creator = "Trade Analytics"
        self.title = title
        self.rows: dict[str, int] = {}
        self.table_count = 0
        self.summary: tuple[list[str], list[list[str]]] | None = None
        for name in SHEETS:
            self.sheet(name)

    def sheet(self, name: str) -> Worksheet:
        if name in self.wb.sheetnames:
            return self.wb[name]
        ws = self.wb.create_sheet(name)
        ws.sheet_view.showGridLines = False
        ws.sheet_view.zoomScale = 85
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.sheet_properties.tabColor = TEAL
        ws.freeze_panes = "B7"
        ws.merge_cells("A1:L1")
        put(ws["A1"], self.title if name == "Dashboard" else name)
        ws["A1"].font = Font(name="Aptos Display", size=22, bold=True, color="FFFFFF")
        for row in ws["A1:L1"]:
            for cell in row:
                cell.fill = PatternFill("solid", fgColor=NAVY)
        ws.row_dimensions[1].height = 38
        ws.merge_cells("A2:L2")
        ws["A2"] = "PAPER fills | IST | INR | Estimated fees, not broker-confirmed net"
        ws["A2"].font = Font(name="Aptos", size=11, color="667085")
        ws.row_dimensions[2].height = 24
        ws["A3"] = "Dashboard"
        ws["A3"].hyperlink = "#'Dashboard'!A1"
        ws["A3"].font = Font(name="Aptos", color=TEAL, underline="single")
        for col in range(1, 13):
            ws.column_dimensions[get_column_letter(col)].width = 16
        ws.column_dimensions["A"].width = 28
        ws.page_setup.orientation = "landscape"
        ws.page_setup.paperSize = ws.PAPERSIZE_A3
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 0
        ws.print_title_rows = "1:6"
        ws.oddFooter.center.text = "PAPER / ESTIMATED | Page &P of &N"
        self.rows[name] = 6
        return ws

    def paragraph(self, name: str, text: str, *, heading: bool = False) -> None:
        ws = self.sheet(name)
        row = self.rows[name]
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=12)
        put(ws.cell(row, 1), clean(text))
        if heading:
            ws.cell(row, 1).font = Font(name="Aptos", size=13, bold=True, color=TEAL)
        ws.row_dimensions[row].height = max(30, 16 * ((len(text) // 150) + 1))
        self.rows[name] += 2

    def table(self, name: str, headers: Sequence[str], rows: Sequence[Sequence[object]],
              *, keys: Sequence[str] | None = None, start: int | None = None) -> None:
        ws = self.sheet(name)
        start = self.rows[name] if start is None else start
        for col, header in enumerate(headers, 1):
            cell = ws.cell(start, col, friendly(header))
            cell.fill = PatternFill("solid", fgColor=NAVY)
            cell.font = Font(name="Aptos", bold=True, color="FFFFFF", size=10)
            cell.alignment = Alignment(wrap_text=True, vertical="center")
            ws.column_dimensions[get_column_letter(col)].width = (
                27 if "time" in header.lower() else min(34, max(14, len(friendly(header)) + 2))
            )
        ws.row_dimensions[start].height = 42
        for row_number, values in enumerate(rows, start + 1):
            for col, value in enumerate(values, 1):
                label = (keys or headers)[col - 1]
                if headers[0].lower() in {"metric", "diagnostic"}:
                    if col > 1:
                        label = str(values[0])
                    else:
                        value = friendly(str(value))
                        ws.column_dimensions["A"].width = 45
                put(ws.cell(row_number, col), value, label)
            ws.row_dimensions[row_number].height = 24
            if values and values[0] == "TOTAL":
                for cell in ws[row_number][:len(headers)]:
                    cell.font = Font(name="Aptos", bold=True, color=NAVY, size=11)
                    cell.fill = PatternFill("solid", fgColor="DCEEF0")
        end = start + len(rows)
        if rows:
            self.table_count += 1
            table = Table(displayName=f"ReportTable{self.table_count}",
                          ref=f"A{start}:{get_column_letter(len(headers))}{end}")
            table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True)
            ws.add_table(table)
            for col, header in enumerate(keys or headers, 1):
                if re.search(r"net|gross|overshoot", header, re.IGNORECASE):
                    area = f"{get_column_letter(col)}{start+1}:{get_column_letter(col)}{end}"
                    ws.conditional_formatting.add(area, CellIsRule(
                        operator="lessThan", formula=["0"],
                        fill=PatternFill("solid", fgColor="FDE9E7")))
        else:
            ws.auto_filter.ref = f"A{start}:{get_column_letter(len(headers))}{start}"
        self.rows[name] = end + 3

    def markdown(self, text: str) -> None:
        current = "Read Me"
        routes = {
            "Basis and limitations": "Read Me",
            "Portfolio and per-index summary": "Dashboard",
            "Detailed performance metrics": "Performance",
            "Per-setup breakdown": "Setup Breakdown",
            "Estimated statutory and brokerage breakdown (INR)": "Fees",
            "Loss Root-Cause & Optimization Diagnosis": "Diagnosis",
            "Next observed same-index entry after a loss (same IST day)": "Re-entries",
            "Quote observations at stop exits": "Stop Quality",
            "Prioritized PAPER-only experiments (not deployed settings)": "Optimization Plan",
            "Execution quality and stop-loss overshoot": "Stop Quality",
            "Individual stop-loss diagnostics": "Stop Quality",
            "Exit reasons": "Exit Reasons",
            "Exit reason performance": "Exit Reasons",
            "ITM vs ATM": "Strike Analysis",
            "IST entry windows": "Time Windows",
            "Hold durations": "Hold Durations",
            "Trade-by-trade ledger (entry chronology, IST)": "SKIP",
            "Observation coverage": "Data Quality",
            "Recorded quote rejections": "Data Quality",
            "Data quality and exclusions": "Data Quality",
        }
        lines, index = text.splitlines(), 0
        while index < len(lines):
            line = lines[index].strip()
            if line.startswith("#"):
                heading = line.lstrip("#").strip()
                if heading in routes:
                    current = routes[heading]
                    if current not in {"Dashboard", "SKIP"}:
                        self.paragraph(current, heading, heading=True)
                index += 1
            elif line.startswith("|"):
                table_lines = []
                while index < len(lines) and lines[index].strip().startswith("|"):
                    table_lines.append([
                        clean(cell) for cell in re.split(r"(?<!\\)\|", lines[index].strip()[1:-1])
                    ])
                    index += 1
                rows = [row for row in table_lines[1:]
                        if not all(re.fullmatch(r":?-+:?", cell) for cell in row)]
                if current == "Dashboard":
                    self.summary = (table_lines[0], rows)
                elif current != "SKIP":
                    self.table(current, table_lines[0], rows)
            else:
                if line.startswith("Generated "):
                    self.paragraph("Read Me", line)
                elif line and current not in {"Dashboard", "SKIP"}:
                    target = "Time Windows" if "Observed closed-trade midday entries" in line else current
                    self.paragraph(target, line)
                index += 1

    def ledger(self, records: Sequence[Mapping[str, object]]) -> None:
        self.table("Trade Ledger", COMPACT_FIELDS,
                   [[row[key] for key in COMPACT_FIELDS] for row in records], keys=COMPACT_FIELDS)
        keys = list(records[0]) if records else [*COMPACT_FIELDS, "source"]
        self.table("Detailed Ledger", keys, [[row[key] for key in keys] for row in records], keys=keys)
        for name in ("Trade Ledger", "Detailed Ledger"):
            self.wb[name].freeze_panes = "D7"
        self.wb["Detailed Ledger"].column_dimensions[get_column_letter(keys.index("source") + 1)].width = 80
        equity: list[list[object]] = []
        gross = gross_peak = net_peak = Decimal("0")
        net: Decimal | None = Decimal("0")
        if records:
            equity.append([0, min(str(row["entry_time_ist"]) for row in records),
                           "START", 0, 0, 0, 0, 0, 0, 0])
        for sequence, row in enumerate(sorted(records, key=lambda row: str(row["exit_time_ist"])), 1):
            gross += Decimal(str(row["gross_pnl"]))
            gross_peak = max(gross_peak, gross)
            if net is not None and row["estimated_net_pnl"] != "UNVERIFIED":
                net += Decimal(str(row["estimated_net_pnl"]))
                net_peak = max(net_peak, net)
            else:
                # Once a close has unknown costs, cumulative net stays unknown.
                net = None
            equity.append([
                sequence, row["exit_time_ist"], row["index"], row["gross_pnl"],
                row["estimated_charges"], row["estimated_net_pnl"], gross,
                net if net is not None else "UNVERIFIED", gross_peak - gross,
                net_peak - net if net is not None else "UNVERIFIED",
            ])
        self.table("Equity Curve", [
            "Close #", "Exit time (IST)", "Index", "Gross INR", "Est charges INR", "Est net INR",
            "Cum gross INR", "Cum est net INR", "Gross drawdown INR", "Est net drawdown INR",
        ], equity, keys=["sequence", "exit_time_ist", "index", "gross_pnl", "estimated_charges",
                        "estimated_net_pnl", "cum_gross_pnl", "cum_est_net_pnl",
                        "gross_drawdown_rupees", "estimated_net_drawdown_rupees"])

    def dashboard(self) -> None:
        if self.summary is None:
            raise ValueError("Excel presentation requires the portfolio summary")
        headers, rows = self.summary
        ws = self.wb["Dashboard"]
        total = next(row for row in rows if row[0] == "TOTAL")
        for start, label, value, fmt in (
            (1, "Closed PAPER trades", total[1], "0"),
            (4, "Gross P&L", total[6], MONEY),
            (7, "Estimated charges", total[7], MONEY),
            (10, "Estimated net P&L", total[8], MONEY),
        ):
            ws.merge_cells(start_row=5, start_column=start, end_row=5, end_column=start + 2)
            ws.merge_cells(start_row=6, start_column=start, end_row=7, end_column=start + 2)
            title = ws.cell(5, start, label)
            title.fill = PatternFill("solid", fgColor=TEAL)
            title.font = Font(name="Aptos", size=11, bold=True, color="FFFFFF")
            title.alignment = Alignment(horizontal="center")
            cell = ws.cell(6, start)
            put(cell, value)
            cell.number_format = fmt
            cell.font = Font(name="Aptos Display", size=22, bold=True, color=(
                RED if isinstance(cell.value, (int, float)) and cell.value < 0 else NAVY
            ))
            cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.row_dimensions[6].height = 26
        ws.row_dimensions[7].height = 20
        ws.merge_cells("A9:L9")
        ws["A9"] = "ESTIMATED_DHAN_2026_SCHEDULE | See ledger for broker confirmation | Not a profit guarantee"
        ws["A9"].font = Font(name="Aptos", size=11, color="925900", bold=True)
        ws.row_dimensions[9].height = 30
        self.table("Dashboard", headers, rows, start=11)
        bars = BarChart()
        bars.title = "Gross vs Estimated Net by Index"
        bars.y_axis.title = "INR"
        bars.y_axis.numFmt = MONEY
        last_index_row = 11 + len(rows) - 1
        for column in (7, 9):
            bars.add_data(Reference(ws, min_col=column, min_row=11, max_row=last_index_row),
                          titles_from_data=True)
        bars.set_categories(Reference(ws, min_col=1, min_row=12, max_row=last_index_row))
        bars.height, bars.width, bars.style = 9, 15, 10
        ws.add_chart(bars, "A19")
        curve = self.wb["Equity Curve"]
        if curve.max_row > 6:
            line = LineChart()
            line.title = "Realized Equity: Gross vs Estimated Net"
            line.y_axis.title = "INR"
            line.x_axis.title = "Chronological closes (zero starting balance)"
            line.y_axis.numFmt = MONEY
            line.add_data(Reference(curve, min_col=7, min_row=6, max_row=curve.max_row),
                          titles_from_data=True)
            known_net_end = next(
                (row - 1 for row in range(7, curve.max_row + 1)
                 if curve.cell(row, 8).value == "UNVERIFIED"), curve.max_row,
            )
            line.add_data(Reference(curve, min_col=8, min_row=6, max_row=known_net_end),
                          titles_from_data=True)
            line.set_categories(Reference(curve, min_col=1, min_row=7, max_row=curve.max_row))
            line.height, line.width, line.style = 9, 15, 10
            ws.add_chart(line, "G19")
        ws.merge_cells("A38:L39")
        ws["A38"] = (
            "Use the tabs for fees, diagnostics, time/strike/hold breakdowns and PAPER-only experiments. "
            "Equity uses exit chronology. Missing observations: NOT_OBSERVED. Unknown cumulative net: "
            "UNVERIFIED, never zero-filled. Source artifacts remain unchanged."
        )
        ws["A38"].alignment = Alignment(wrap_text=True, vertical="center")
        ws.freeze_panes = "B12"
        ws.print_area = "A1:L40"


def build_workbook(markdown: str, records: Sequence[Mapping[str, object]], period: str) -> Workbook:
    book = ReportBook("Multi-Index Forensic Trade Report | " + period)
    book.markdown(markdown)
    book.ledger(records)
    book.dashboard()
    book.paragraph("Read Me", "Generated directly from this run's normalized artifact ledger; "
                   "no CSV intermediates, credentials, API calls or trading workers.")
    book.paragraph("Read Me", "All Excel timestamps are native IST dates without timezone metadata. "
                   "Source text is stored literally, never as spreadsheet formulas. Cumulative estimated "
                   "net and its drawdown remain UNVERIFIED after any trade with unknown fees.")
    if not records:
        book.paragraph("Data Quality", "No attributable closed trades matched the requested period/index. "
                       "Empty ledger tabs contain headers only; no synthetic fills were added.")
    book.wb.active = 0
    for ws in book.wb:
        if ws.title != "Dashboard":
            ws.print_area = ws.calculate_dimension()
    return book.wb
