"""Exercise the query engine against the imported assignment workbook."""

import os
from pathlib import Path
import unittest

from pydantic import ValidationError

from finance import connect
from query_contract import Query
from query_engine import QueryError, execute_query


class QueryEngineTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(os.environ.get("FINANCE_DB") or Path(__file__).with_name("finance.sqlite3"))
        self.addCleanup(self.db.close)

    def ask(self, **kwargs):
        return execute_query(self.db, Query.model_validate(kwargs))

    def test_unseen_month_comparison(self):
        result = self.ask(action="aggregate", metrics=["net_sales"], outlets=["Whitefield"], periods=[
            {"start": "2026-10-01", "end": "2026-10-31"}, {"start": "2026-11-01", "end": "2026-11-30"}
        ])
        periods = result["result"]["periods"]
        self.assertEqual([p["rows"][0]["net_sales"] for p in periods], [232960100, 211212200])

    def test_purchase_locations(self):
        result = self.ask(action="aggregate", metrics=["purchases_total"], group_by=["location"])
        values = {row["location"]: row["purchases_total"] for row in result["result"]["periods"][0]["rows"]}
        self.assertEqual(sum(values.values()), 1079315330)
        self.assertEqual(values["Central Kitchen"], 368567570)
        self.assertEqual(values["Staff Canteen (CK)"], 159584200)

    def test_bank_overdue_scenario(self):
        result = self.ask(action="pay_overdue_scenario")
        self.assertEqual(result["result"]["projected_balance_paise"], 1730494925)
        self.assertEqual({item["sheet"] for item in result["sources_used"]}, {"Bank statement", "Purchase invoices", "Vendors"})

    def test_source_scoped_payout_anomalies(self):
        result = self.ask(action="compare_payouts", aggregators=["Zomato"], outlets=["Whitefield"],
                          periods=[{"start": "2026-10-01", "end": "2026-10-31"}])
        self.assertEqual(result["result"][0]["totals"]["sales_minus_receipts_paise"], 12847327)
        issues = {note["kind"]: note["count"] for note in result["quality_notes"]}
        self.assertEqual(issues, {"missing_receipt": 1, "receipt_difference": 1})

    def test_catering_and_cash_tables(self):
        catering = self.ask(action="aggregate", metrics=["catering_net", "catering_outstanding"])
        self.assertEqual(catering["result"]["periods"][0]["rows"][0]["catering_outstanding"], 142017260)
        for metric in ("petty_cash", "cash_variance", "bank_debits", "vendor_overdue"):
            result = self.ask(action="aggregate", metrics=[metric])
            self.assertGreater(result["sources_used"][0]["row_count"], 0, metric)

    def test_reject_unsupported_sql_or_filter_or_date(self):
        with self.assertRaises(ValidationError):
            Query.model_validate({"action": "aggregate", "metrics": ["net_sales"], "sql": "SELECT 1"})
        with self.assertRaises(QueryError):
            self.ask(action="aggregate", metrics=["net_sales"], vendors=["V008"])
        with self.assertRaises(QueryError):
            self.ask(action="aggregate", metrics=["net_sales"], periods=[{"start": "2026-12-01", "end": "2026-12-31"}])

    def test_bank_closing_balance(self):
        result = self.ask(action="bank_balance")
        self.assertEqual(result["result"][0]["balance_paise"], 1916503195)


if __name__ == "__main__":
    unittest.main()
