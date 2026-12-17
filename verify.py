"""Check the SQLite answers against the original workbook's independent totals."""

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime

from openpyxl import load_workbook

from finance import compare_payouts, connect, rank_outlets, vendor_balances
from import_workbook import date_text, paise, records


def check(label, actual, expected):
    if actual != expected:
        raise ValueError(f"{label}: expected {expected!r}, got {actual!r}")


def sales_summary(workbook, heading):
    rows = iter(workbook["Summary"].values)
    for row in rows:
        if row and row[0] == heading:
            break
    else:
        raise ValueError(f"Missing Summary section {heading}")
    headers = next(rows)
    month_columns = {datetime.strptime(cell, "%b-%Y").strftime("%Y-%m"): i
                     for i, cell in enumerate(headers) if cell not in (None, "Outlet", "Channel", "Total")}
    summary = {month: {} for month in month_columns}
    for row in rows:
        if not row or row[0] in (None, "Total"):
            break
        for month, index in month_columns.items():
            summary[month][row[0]] = paise(row[index])
    return summary


def check_sales(workbook, db):
    for month, expected in sales_summary(workbook, "Net sales by outlet").items():
        actual = {row["outlet"]: row["net_sales_paise"] for row in rank_outlets(db, month)["outlets"]}
        check(f"Outlet totals for {month}", actual, expected)
    for month, channel_sales in sales_summary(workbook, "Net sales by channel").items():
        for channel, expected in channel_sales.items():
            result = rank_outlets(db, month, channel)
            check(f"{channel} sales for {month}", sum(row["net_sales_paise"] for row in result["outlets"]), expected)


def check_vendors(workbook, db):
    expected = {}
    for row in workbook["Vendor payables"].iter_rows(min_row=4, max_col=13, values_only=True):
        if row[0] and str(row[0]).startswith("V") and paise(row[7]) > 0:
            expected[row[0]] = (paise(row[7]), sum(paise(value) for value in row[9:13]))
    result = vendor_balances(db)
    actual = {row["vendor_id"]: (row["outstanding_paise"], row["overdue_paise"])
              for row in result["vendors"]}
    check("Outstanding and overdue balance by vendor", actual, expected)


def check_october_zomato(workbook, db):
    credits = Counter()
    for _, row in records(workbook, "Bank statement"):
        narration = str(row["Narration"] or "").upper()
        day = date_text(row["Txn date"])
        if "ZOMATO" in narration and day.startswith("2026-10"):
            credits[(day, narration, paise(row["Deposit (Cr)"]))] += 1
    expected = Counter()
    for _, row in records(workbook, "Aggregator payouts"):
        day = date_text(row["Payout date"])
        received = paise(row["Amount received"], blank=None)
        if row["Aggregator"] == "Zomato" and day.startswith("2026-10") and received is not None:
            utr = row["UTR"].upper()
            matches = [key for key in credits if key[0] == day and key[2] == received and utr in key[1]]
            check(f"Bank matches for {utr}", len(matches), 1)
            expected[matches[0]] += 1
    check("Zomato October bank receipts", credits, expected)

    result = compare_payouts(db, "2026-10", "Zomato", by_outlet=True)
    totals = result["totals"]
    check("October Zomato receipt total", totals["received_paise"],
          sum(amount * count for (_, _, amount), count in credits.items()))
    check("Missing receipts versus partial short payment", (totals["no_receipt_count"],
          totals["expected_on_missing_receipts_paise"], totals["short_on_received_settlements_paise"]),
          (2, 11892612, 120000))
    for field, expected_total in totals.items():
        check(f"October Zomato outlet rollup: {field}", sum(row[field] for row in result["outlets"]), expected_total)


def check_expanded(workbook, db):
    summary = {row[0]: row[1:] for row in workbook["Summary"].iter_rows(max_col=6, values_only=True)
               if row[0] is not None}
    purchase_controls = {row[0]: row[1:] for row in workbook["Summary"].iter_rows(
        min_row=26, max_row=35, max_col=5, values_only=True)}
    purchases = db.execute("""
        SELECT l.name, COUNT(*), SUM(total_paise), SUM(paid_paise), SUM(outstanding_paise)
        FROM invoices i JOIN locations l ON l.code = i.location_code GROUP BY l.code
    """)
    for name, count, total, paid, balance in purchases:
        control_name = "Central Kitchen - Bommasandra" if name == "Central Kitchen" else name
        expected = purchase_controls[control_name]
        check(f"Purchase totals for {name}", (count, total, paid, balance),
              (int(expected[0]), *(paise(value) for value in expected[1:])))
    check("Purchase locations", db.execute("SELECT COUNT(DISTINCT location_code) FROM invoices").fetchone()[0], 10)
    check("Catering receivables", db.execute("SELECT SUM(outstanding_paise) FROM catering").fetchone()[0],
          paise(summary["Catering receivable"][0]))
    check("Catering net sales", db.execute("SELECT SUM(net_paise) FROM catering").fetchone()[0],
          db.execute("SELECT SUM(net_sales_paise) FROM sales WHERE channel = 'Catering'").fetchone()[0])
    check("Bank closing balance", db.execute("SELECT balance_paise FROM bank ORDER BY source_row DESC LIMIT 1").fetchone()[0],
          paise(summary["Bank closing balance"][0]))
    bank_mismatches = db.execute("""
        WITH sequenced AS (
            SELECT *, lag(balance_paise) OVER (ORDER BY source_row) AS prior FROM bank
        )
        SELECT COUNT(*) FROM sequenced WHERE balance_paise != prior + credit_paise - debit_paise
    """).fetchone()[0]
    check("Bank running balance mismatches", bank_mismatches, 0)
    for sheet, table, column, amount in (
        ("Petty cash", "petty_cash", "amount_paise", "Amount"),
        ("Cash-UPI variance", "variances", "net_change_paise", "Net difference"),
    ):
        expected = [(number, paise(row[amount])) for number, row in records(workbook, sheet)]
        actual = [tuple(row) for row in db.execute(f"SELECT source_row, {column} FROM {table} ORDER BY source_row")]
        check(f"{sheet} row-level amounts", actual, expected)
    for name, condition, expression in (
        ("Aggregator payouts not yet received", "received_paise IS NULL", "expected_paise"),
        ("Aggregator short receipts", "received_paise < expected_paise", "expected_paise - received_paise"),
    ):
        value = db.execute(f"SELECT SUM({expression}) FROM payouts WHERE {condition}").fetchone()[0]
        check(name, value, paise(summary[name][0]))
    check("SQLite integrity", db.execute("PRAGMA quick_check").fetchone()[0], "ok")
    check("Foreign key integrity", db.execute("PRAGMA foreign_key_check").fetchall(), [])
    check("Source rows for blank payout receipts", db.execute("""
        SELECT source_row FROM data_quality_log
        WHERE source_sheet = 'Aggregator payouts' AND issue_type = 'missing_receipt' ORDER BY source_row
    """).fetchall(), db.execute("""
        SELECT source_row FROM payouts WHERE received_paise IS NULL ORDER BY source_row
    """).fetchall())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook")
    parser.add_argument("--db", default="finance.sqlite3")
    args = parser.parse_args()
    with closing(load_workbook(args.workbook, read_only=True, data_only=True)) as workbook:
        with closing(connect(args.db)) as db:
            check_sales(workbook, db)
            check_vendors(workbook, db)
            check_october_zomato(workbook, db)
            check_expanded(workbook, db)
    print("Verified sales, settlements, purchases, vendor aging, catering, bank, petty cash, variance and data-quality links.")
