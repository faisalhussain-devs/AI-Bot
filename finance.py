"""Calculate restaurant finance answers from an imported SQLite snapshot."""

import argparse
from contextlib import closing
from datetime import date
import json
from pathlib import Path
import sqlite3


PAYOUT_COMPARISON = """
WITH sales_by_outlet AS (
    SELECT outlet_code, SUM(net_sales_paise) AS net_sales
    FROM sales
    WHERE channel = :aggregator AND sale_date >= :start AND sale_date < :end
    GROUP BY outlet_code
), payout_by_outlet AS (
    SELECT restaurant_id, COUNT(*) AS settlements,
           SUM(order_value_paise) AS order_value, SUM(deductions_paise) AS deductions,
           SUM(expected_paise) AS expected, SUM(COALESCE(received_paise, 0)) AS received,
           SUM(received_paise IS NULL) AS missing_count,
           SUM(CASE WHEN received_paise IS NULL THEN expected_paise ELSE 0 END) AS missing_amount,
           SUM(CASE WHEN received_paise < expected_paise
                    THEN expected_paise - received_paise ELSE 0 END) AS short_amount,
           SUM(period_start < :start OR period_end >= :end) AS outside_period_count
    FROM payouts
    WHERE aggregator = :aggregator AND payout_date >= :start AND payout_date < :end
    GROUP BY restaurant_id
)
SELECT CASE WHEN :by_outlet THEN o.code END AS outlet_code,
       CASE WHEN :by_outlet THEN o.name END AS outlet,
       COALESCE(SUM(s.net_sales), 0) AS net_sales_paise,
       COALESCE(SUM(p.received), 0) AS received_paise,
       COALESCE(SUM(s.net_sales), 0) - COALESCE(SUM(p.received), 0) AS sales_minus_receipts_paise,
       COALESCE(SUM(p.order_value), 0) AS settlement_order_value_paise,
       COALESCE(SUM(p.deductions), 0) AS settlement_deductions_paise,
       COALESCE(SUM(p.expected), 0) AS expected_paise,
       COALESCE(SUM(p.expected - p.received), 0) AS expected_minus_received_paise,
       COALESCE(SUM(p.settlements), 0) AS settlement_count,
       COALESCE(SUM(p.outside_period_count), 0) AS settlements_with_sales_outside_month,
       COALESCE(SUM(p.missing_count), 0) AS no_receipt_count,
       COALESCE(SUM(p.missing_amount), 0) AS expected_on_missing_receipts_paise,
       COALESCE(SUM(p.short_amount), 0) AS short_on_received_settlements_paise
FROM restaurants r
JOIN outlets o ON o.code = r.outlet_code
LEFT JOIN sales_by_outlet s ON s.outlet_code = o.code
LEFT JOIN payout_by_outlet p ON p.restaurant_id = r.restaurant_id
WHERE r.aggregator = :aggregator
GROUP BY CASE WHEN :by_outlet THEN o.code END
ORDER BY ABS(sales_minus_receipts_paise) DESC, outlet_code
"""


def connect(db_path):
    uri = Path(db_path).resolve().as_uri()
    db = sqlite3.connect(f"{uri}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def month_window(db, month):
    try:
        start = date.fromisoformat(f"{month}-01")
        if start.month == 12:
            end = date(start.year + 1, 1, 1)
        else:
            end = date(start.year, start.month + 1, 1)
    except ValueError as error:
        raise ValueError("Use a month in YYYY-MM format") from error
    start, end = start.isoformat(), end.isoformat()
    snapshot = db.execute("SELECT * FROM snapshot").fetchone()
    first, last = snapshot["first_sale_date"], snapshot["last_sale_date"]
    if end <= first or start > last:
        raise ValueError(f"No workbook sales coverage for {month}. Available dates: {first} to {last}.")
    return {"start": start, "end": end}


def compare_payouts(db, month, aggregator, *, by_outlet=False):
    """Compare sales by sale date with receipts by payout date for one month."""
    window = month_window(db, month)
    aggregator = aggregator.strip().title()
    if not db.execute("SELECT 1 FROM restaurants WHERE aggregator = ?", (aggregator,)).fetchone():
        raise ValueError(f"Unknown aggregator {aggregator!r}. Try Zomato or Swiggy.")
    parameters = {**window, "aggregator": aggregator, "by_outlet": False}
    totals = dict(db.execute(PAYOUT_COMPARISON, parameters).fetchone())
    del totals["outlet_code"], totals["outlet"]
    result = {"aggregator": aggregator, "month": month, "totals": totals,
              "sales_date_field": "Daily sales.Date", "payout_date_field": "Aggregator payouts.Payout date",
              "sources": ["Daily sales", "Aggregator payouts", "Outlets"]}
    if by_outlet:
        parameters["by_outlet"] = True
        result["outlets"] = [dict(row) for row in db.execute(PAYOUT_COMPARISON, parameters)]
    return result


def vendor_balances(db, vendor=None, *, overdue_only=False):
    """Group positive unpaid invoice balances by vendor as of the workbook snapshot."""
    as_of = db.execute("SELECT as_of FROM snapshot").fetchone()["as_of"]
    rows = db.execute("""
        SELECT v.id AS vendor_id, v.name AS vendor, COUNT(*) AS open_invoice_count,
               SUM(i.outstanding_paise) AS outstanding_paise,
               SUM(CASE WHEN i.due_date < :as_of THEN i.outstanding_paise ELSE 0 END) AS overdue_paise,
               SUM(i.paid_paise = 0) AS wholly_unpaid_invoice_count
        FROM invoices i JOIN vendors v ON v.id = i.vendor_id
        WHERE i.outstanding_paise > 0 AND i.invoice_date <= :as_of
          AND (NOT :overdue_only OR i.due_date < :as_of)
          AND (:vendor IS NULL OR v.id = :vendor COLLATE NOCASE
               OR instr(lower(v.name), lower(:vendor)) > 0)
        GROUP BY v.id
        ORDER BY outstanding_paise DESC, v.id
    """, {"as_of": as_of, "vendor": vendor.strip() if vendor else None, "overdue_only": overdue_only})
    vendors = [dict(row) for row in rows]
    return {"as_of": as_of, "overdue_only": overdue_only, "vendor_count": len(vendors),
            "open_invoice_count": sum(row["open_invoice_count"] for row in vendors),
            "outstanding_paise": sum(row["outstanding_paise"] for row in vendors),
            "overdue_paise": sum(row["overdue_paise"] for row in vendors),
            "vendors": vendors, "sources": ["Purchase invoices", "Vendors"]}


def rank_outlets(db, month, channel=None):
    """Rank outlets by POS net sales. Use all sales channels by default."""
    window = month_window(db, month)
    if channel is not None:
        match = db.execute("SELECT channel FROM sales WHERE channel = ? COLLATE NOCASE LIMIT 1",
                           (channel.strip(),)).fetchone()
        if match is None:
            raise ValueError(f"Unknown sales channel {channel!r}")
        channel = match["channel"]
    rows = db.execute("""
        SELECT o.code AS outlet_code, o.name AS outlet, SUM(s.net_sales_paise) AS net_sales_paise
        FROM sales s JOIN outlets o ON o.code = s.outlet_code
        WHERE s.sale_date >= :start AND s.sale_date < :end AND (:channel IS NULL OR s.channel = :channel)
        GROUP BY o.code
        ORDER BY net_sales_paise DESC, o.code
    """, {**window, "channel": channel})
    return {"month": month, "channel": channel, "metric": "Net sales",
            "outlets": [dict(row) for row in rows], "sources": ["Daily sales", "Outlets"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="finance.sqlite3")
    commands = parser.add_subparsers(dest="command", required=True)
    payouts = commands.add_parser("payouts")
    payouts.add_argument("aggregator")
    payouts.add_argument("month")
    payouts.add_argument("--by-outlet", action="store_true")
    vendors = commands.add_parser("vendors")
    vendors.add_argument("--vendor")
    vendors.add_argument("--overdue-only", action="store_true")
    outlets = commands.add_parser("outlets")
    outlets.add_argument("month")
    outlets.add_argument("--channel")
    args = parser.parse_args()
    try:
        with closing(connect(args.db)) as db:
            if args.command == "payouts":
                result = compare_payouts(db, args.month, args.aggregator, by_outlet=args.by_outlet)
            elif args.command == "vendors":
                result = vendor_balances(db, args.vendor, overdue_only=args.overdue_only)
            else:
                result = rank_outlets(db, args.month, args.channel)
    except (ValueError, sqlite3.Error) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
