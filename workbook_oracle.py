"""Independent workbook calculations for offline tests. Uses no application code or SQLite."""

from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
import re

from openpyxl import load_workbook


START, SNAPSHOT = date(2026, 9, 1), date(2026, 11, 30)
TRANSACTION_SHEETS = (
    "Daily sales", "Aggregator payouts", "Purchase invoices", "Catering invoices",
    "Bank statement", "Petty cash", "Cash-UPI variance",
)
SALES = {
    "net_sales": "Net sales", "gross_sales": "Gross sales", "sales_orders": "Orders",
    "sales_discounts": "Discounts", "loyalty_redeemed": "Loyalty redeemed", "sales_gst": "GST @5%",
    "sales_billed": "Total billed", "pos_cash": "Cash", "pos_upi": "UPI", "pos_card": "Card",
    "pos_aggregator_or_credit": "Collected by aggregator / on credit",
}
PAYOUT = {
    "settlement_order_value": "Net order value", "payout_expected": "Payout expected",
    "payout_received": "Amount received", "commission": "Commission", "commission_gst": "GST on commission (18%)",
    "penalties": "Penalties", "ads": "Ads / promotions", "tds": "TDS 194-O",
    "payout_deductions": None, "payout_missing": None, "payout_short": None,
}
PURCHASE = {
    "purchases_total": "Invoice total", "purchases_taxable": "Taxable value", "purchases_gst": None,
    "purchase_invoices": None, "vendor_paid": "Amount paid", "vendor_outstanding": "Balance due",
    "vendor_overdue": None, "open_purchase_invoices": None,
}
CATERING = {
    "catering_net": "Net", "catering_gst": "GST @5%", "catering_billed": "Invoice total",
    "catering_outstanding": "Balance", "catering_received": "Amount received",
}
BANK = {"bank_credits": "Deposit (Cr)", "bank_debits": "Withdrawal (Dr)", "bank_net_flow": None}
PETTY = {"petty_cash": "Amount"}
VARIANCE = {"cash_variance": "Cash difference", "upi_variance": "UPI difference", "net_variance": "Net difference"}
MONEY_FIELDS = (SALES, PAYOUT, PURCHASE, CATERING, BANK, PETTY, VARIANCE)
SOURCE_FOR = {metric: (sheet, fields[metric]) for sheet, fields in zip(TRANSACTION_SHEETS, MONEY_FIELDS)
              for metric in fields}


def money(value):
    if value is None or value == "-":
        return 0
    return int((Decimal(str(value).replace(",", "")) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def day(value):
    if isinstance(value, datetime):
        return value.date()
    if value is None or isinstance(value, date):
        return value
    for fmt in ("%d/%m/%y", "%d-%m-%Y", "%d %b %Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    return date.fromisoformat(value)


def read_rows(workbook, sheet):
    it = iter(workbook[sheet].values)
    headings = next(it)
    return {i: dict(zip(headings, row)) for i, row in enumerate(it, 2) if row and row[0] is not None}


def bank_category(row, invoice_refs):
    """Check categories using the workbook's reference prefixes and invoice numbers."""
    prefix = str(row["Ref no"] or "")[:3]
    straightforward = {
        "UPS": "upi settlement", "CRD": "card settlement", "CSH": "cash deposit", "SAL": "salary",
        "GST": "gst", "CHG": "bank charges", "BP0": "power", "BP1": "power", "SI0": "rent", "SI1": "rent",
    }
    if prefix in straightforward:
        return straightforward[prefix]
    if not prefix and row["Narration"] == "OPENING BALANCE":
        return "opening"
    if row["Withdrawal (Dr)"] and row["Ref no"] in invoice_refs:
        return "vendor payment"
    narration = row["Narration"]
    if "NEFT CR-ZOMATO " in narration:
        return "zomato"
    if "NEFT CR-SWIGGY " in narration:
        return "swiggy"
    return "catering receipt" if row["Deposit (Cr)"] and "/CAT/" in narration else "uncategorized"


class WorkbookOracle:
    def __init__(self, path):
        workbook = load_workbook(path, read_only=True, data_only=True)
        try:
            self.sheets = {name: read_rows(workbook, name) for name in
                           (*TRANSACTION_SHEETS, "Outlets", "Vendors")}
        finally:
            workbook.close()
        outlets = list(self.sheets["Outlets"].values())
        self.outlet_names = {r["Outlet code"]: r["Outlet"] for r in outlets}
        self.ambiguous_outlet_labels = {"Kormangala": "Koramangala", "Malleswaram": "Malleshwaram",
                                        "Indira Nagar": "Indiranagar", "Central Kitchen - Bommasandra": "Central Kitchen"}
        self.vendors = {r["Vendor ID"]: r["Vendor name"] for r in self.sheets["Vendors"].values()}
        self.restaurants = {(name, r[f"{name} restaurant ID"]): r["Outlet"] for r in outlets
                            for name in ("Zomato", "Swiggy") if r[f"{name} restaurant ID"]}
        self.mids = {r[column]: r["Outlet"] for r in outlets for column in ("UPI MID", "Card MID") if r[column]}
        self.invoice_refs = {r["Payment ref"] for r in self.sheets["Purchase invoices"].values() if r["Payment ref"]}

    def dates(self, sheet, metrics=()):
        columns = {
            "Daily sales": "Date", "Aggregator payouts": "Payout date", "Purchase invoices": "Invoice date",
            "Catering invoices": "Received on" if metrics == ("catering_received",) else "Invoice date",
            "Bank statement": "Txn date", "Petty cash": "Date", "Cash-UPI variance": "Date",
        }
        return columns[sheet]

    def dimensions(self, sheet, row, when=None):
        if sheet == "Daily sales":
            values = {"outlet": self.outlet_names[row["Outlet code"]], "channel": row["Channel"]}
        elif sheet == "Aggregator payouts":
            values = {"outlet": self.restaurants[(row["Aggregator"], row["Restaurant ID"])],
                      "aggregator": row["Aggregator"]}
        elif sheet == "Purchase invoices":
            values = {"vendor": self.vendors[row["Vendor ID"]], "category": row["Category"],
                      "location": self.ambiguous_outlet_labels.get(row["Bill to"], row["Bill to"])}
        elif sheet == "Catering invoices":
            values = {"client": row["Client"], "outlet": row["Billed by outlet"]}
        elif sheet == "Bank statement":
            tokens = re.findall("[A-Z0-9]+", row["Narration"].upper())
            matches = set((self.mids | self.outlet_names)[token] for token in tokens
                          if token in self.mids or token in self.outlet_names)
            values = {"category": bank_category(row, self.invoice_refs),
                      "outlet": next(iter(matches)) if len(matches) == 1 else "Unknown"}
        else:
            outlet = row["Outlet"]
            values = {"outlet": self.ambiguous_outlet_labels.get(outlet, self.outlet_names.get(outlet, outlet))}
        if when:
            values |= {"day": str(when), "month": when.strftime("%Y-%m")}
        return values

    def value(self, metric, row):
        _, field = SOURCE_FOR[metric]
        if metric == "sales_orders":
            return int(row[field])
        if field:
            return money(row[field])
        if metric == "payout_deductions":
            return money(row["Net order value"]) - money(row["Payout expected"])
        if metric == "payout_missing":
            return money(row["Payout expected"]) if row["Amount received"] is None else 0
        if metric == "payout_short":
            return max(0, money(row["Payout expected"]) - money(row["Amount received"])) if row["Amount received"] is not None else 0
        if metric == "purchases_gst":
            return money(row["Invoice total"]) - money(row["Taxable value"])
        if metric == "purchase_invoices":
            return 1
        if metric == "open_purchase_invoices":
            return int(money(row["Balance due"]) > 0)
        if metric == "vendor_overdue":
            return money(row["Balance due"]) if day(row["Due date"]) < SNAPSHOT else 0
        if metric == "bank_net_flow":
            return money(row["Deposit (Cr)"]) - money(row["Withdrawal (Dr)"])
        raise KeyError(metric)

    def filter_matches(self, dimensions, filters):
        for field, accepted in filters.items():
            names = [self.ambiguous_outlet_labels.get(value, self.outlet_names.get(value, self.vendors.get(value, value)))
                     for value in accepted]
            if str(dimensions[field]).casefold() not in {name.casefold() for name in names}:
                return False
        return True

    def bounds(self, query, sheet, date_column):
        if query.get("periods"):
            return [(date.fromisoformat(p["start"]), date.fromisoformat(p["end"])) for p in query["periods"]]
        dates = [day(row[date_column]) for row in self.sheets[sheet].values() if row[date_column] is not None]
        return [(START, max([SNAPSHOT, *dates]))]

    def aggregate(self, query, filters):
        metrics = tuple(query["metrics"])
        sheet = SOURCE_FOR[metrics[0]][0]
        date_column = self.dates(sheet, metrics)
        group_by = query.get("group_by", [])
        metric_set = set(metrics)
        used = set()
        blocks = []
        for start, end in self.bounds(query, sheet, date_column):
            subtotals = defaultdict(lambda: dict.fromkeys(metrics, 0))
            for index, row in self.sheets[sheet].items():
                when = day(row[date_column])
                if when is None or not start <= when <= end:
                    continue
                dimensions = self.dimensions(sheet, row, when)
                if not self.filter_matches(dimensions, filters):
                    continue
                if metric_set == {"catering_outstanding"} and "client" in group_by and money(row["Balance"]) <= 0:
                    continue
                if metric_set <= {"vendor_outstanding", "vendor_overdue", "open_purchase_invoices"}:
                    if money(row["Balance due"]) <= 0:
                        continue
                    if metric_set == {"vendor_overdue"} and day(row["Due date"]) >= SNAPSHOT:
                        continue
                key = tuple(dimensions[field] for field in group_by)
                used.add(index)
                for metric in metrics:
                    subtotals[key][metric] += self.value(metric, row)
            sort_by = query.get("sort_by") or metrics[0]
            direction = 1 if query.get("ascending") else -1
            items = sorted(subtotals.items(), key=lambda item: (direction * item[1][sort_by], item[0]))
            rows = [dict(zip(group_by, key)) | sums for key, sums in items[:query.get("limit")]]
            block = {"start": str(start), "end": str(end), "rows": rows}
            if group_by and query.get("limit") is None and rows:
                block["total"] = {metric: sum(row[metric] for row in rows) for metric in metrics}
            blocks.append(block)
        return blocks, {sheet: used}

    def closing_balances(self, query):
        rows = []
        for _, end in self.bounds(query, "Bank statement", "Txn date"):
            matches = [(day(record["Txn date"]), number, money(record["Balance"]))
                       for number, record in self.sheets["Bank statement"].items() if day(record["Txn date"]) <= end]
            txn_date, number, amount = max(matches)
            rows.append({"source_row": number, "txn_date": str(txn_date), "balance_paise": amount})
        return rows, {"Bank statement": {row["source_row"] for row in rows}}

    def overdue_scenario(self, query):
        banks, sources = self.closing_balances(query)
        invoices = {n: r for n, r in self.sheets["Purchase invoices"].items()
                    if day(r["Due date"]) < SNAPSHOT and day(r["Invoice date"]) <= SNAPSHOT and money(r["Balance due"]) > 0}
        sources["Purchase invoices"] = set(invoices)
        total = sum(money(r["Balance due"]) for r in invoices.values())
        closing = banks[0]["balance_paise"]
        return {"as_of": str(SNAPSHOT), "closing_balance_paise": closing, "overdue_paise": total,
                "projected_balance_paise": closing - total, "vendors": len({r["Vendor ID"] for r in invoices.values()}),
                "invoices": len(invoices)}, sources

    def payout_comparison(self, query, filters):
        sources = {"Daily sales": set(), "Aggregator payouts": set()}
        result = []
        selected_outlets = set(filters.get("outlet", []))
        for start, end in self.bounds(query, "Daily sales", "Date"):
            for agg in filters.get("aggregator", ("Zomato", "Swiggy")):
                outlet_rows = []
                for outlet in self.outlet_names.values():
                    if outlet == "Central Kitchen" or (selected_outlets and outlet not in selected_outlets):
                        continue
                    sales = {n: r for n, r in self.sheets["Daily sales"].items()
                             if r["Channel"] == agg and r["Outlet"] == outlet and start <= day(r["Date"]) <= end}
                    payouts = {n: r for n, r in self.sheets["Aggregator payouts"].items()
                               if r["Aggregator"] == agg and self.restaurants[(agg, r["Restaurant ID"])] == outlet
                               and start <= day(r["Payout date"]) <= end}
                    sources["Daily sales"].update(sales)
                    sources["Aggregator payouts"].update(payouts)
                    net = sum(money(row["Net sales"]) for row in sales.values())
                    received = sum(money(row["Amount received"]) for row in payouts.values())
                    expected = sum(money(row["Payout expected"]) for row in payouts.values())
                    orders = sum(money(row["Net order value"]) for row in payouts.values())
                    outlet_rows.append({
                        "outlet": outlet, "net_sales_paise": net, "received_paise": received,
                        "sales_minus_receipts_paise": net - received, "settlement_order_value_paise": orders,
                        "settlement_deductions_paise": orders - expected, "expected_paise": expected,
                        "expected_minus_received_paise": expected - received, "settlement_count": len(payouts),
                        "settlements_with_sales_outside_month": sum(day(row["Period from"]) < start or day(row["Period to"]) > end
                                                                    for row in payouts.values()),
                        "no_receipt_count": sum(row["Amount received"] is None for row in payouts.values()),
                        "expected_on_missing_receipts_paise": sum(self.value("payout_missing", row) for row in payouts.values()),
                        "short_on_received_settlements_paise": sum(self.value("payout_short", row) for row in payouts.values()),
                    })
                totals = {field: sum(row[field] for row in outlet_rows) for field in outlet_rows[0] if field != "outlet"}
                data = {"month": start.strftime("%Y-%m"), "aggregator": agg, "totals": totals}
                if query.get("group_by") or selected_outlets:
                    order = {name: code for code, name in self.outlet_names.items()}
                    data["outlets"] = sorted(outlet_rows, key=lambda row: (-abs(row["sales_minus_receipts_paise"]), order[row["outlet"]]))
                result.append(data)
        return result, sources

    def quality(self, sources):
        expected = defaultdict(set)
        for sheet, identities in sources.items():
            for number in identities:
                row = self.sheets[sheet][number]
                if sheet == "Aggregator payouts":
                    if row["Amount received"] is None:
                        expected[(sheet, "missing_receipt")].add(number)
                    elif money(row["Amount received"]) != money(row["Payout expected"]):
                        expected[(sheet, "receipt_difference")].add(number)
                if sheet == "Purchase invoices":
                    if isinstance(row["Invoice date"], str):
                        expected[(sheet, "date_normalized")].add(number)
                    if row["Vendor name (as on bill)"].strip() != self.vendors[row["Vendor ID"]]:
                        expected[(sheet, "vendor_name_alias")].add(number)
                    if row["Amount paid"] and not row["Payment ref"]:
                        expected[(sheet, "missing_payment_reference")].add(number)
                    if row["Bill to"] == "Central Kitchen - Bommasandra":
                        expected[(sheet, "location_alias")].add(number)
                if sheet == "Catering invoices" and day(row["Invoice date"]) > SNAPSHOT:
                    expected[(sheet, "invoice_after_snapshot")].add(number)
                if sheet == "Petty cash" and row["Bill available"] == "No":
                    expected[(sheet, "missing_bill")].add(number)
                if sheet == "Cash-UPI variance":
                    if row["Outlet"] in self.ambiguous_outlet_labels:
                        expected[(sheet, "location_alias")].add(number)
                    if not row["Cashier remarks"]:
                        expected[(sheet, "missing_variance_reason")].add(number)
                if sheet == "Bank statement":
                    dimensions = self.dimensions(sheet, row)
                    if dimensions["category"] == "uncategorized":
                        expected[(sheet, "uncategorized_narration")].add(number)
                    if dimensions["outlet"] == "Unknown" and dimensions["category"] in (
                        "cash deposit", "upi settlement", "card settlement"
                    ):
                        expected[(sheet, "unknown_outlet")].add(number)
        return expected
