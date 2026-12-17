"""Load the workbook detail tabs into an SQLite snapshot."""

import argparse
from contextlib import closing
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory

from openpyxl import load_workbook


DEDUCTIONS = ("Commission", "GST on commission (18%)", "Penalties", "Ads / promotions", "TDS 194-O")
SALE_AMOUNTS = ("Gross sales", "Discounts", "Loyalty redeemed", "GST @5%", "Total billed",
                "Cash", "UPI", "Card", "Collected by aggregator / on credit")
VARIANCE_AMOUNTS = ("Cash as per POS", "UPI as per POS", "Cash counted at closing",
                    "UPI as per payment app report", "Cash difference", "UPI difference", "Net difference")
BANK_PREFIXES = (
    ("OPENING BALANCE", "opening"), ("UPI SETTLEMENT", "upi settlement"),
    ("MERCHANT SETTL", "card settlement"), ("CASH DEP", "cash deposit"),
    ("NEFT CR-ZOMATO", "zomato"), ("NEFT CR-SWIGGY", "swiggy"),
    ("SI-RENT-", "rent"), ("BULK SALARY", "salary"),
    ("BILLPAY-BESCOM", "power"), ("GST CHALLAN", "gst"), ("CHGS-", "bank charges"),
)


def date_text(value):
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    for pattern in ("%Y-%m-%d", "%d-%b-%Y", "%d %b %Y", "%d-%m-%Y", "%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(str(value).strip(), pattern).date().isoformat()
        except ValueError:
            continue
    raise ValueError(f"Unrecognized workbook date {value!r}")


def paise(value, *, blank=0):
    if value is None or str(value).strip() in ("", "-", "–", "—"):
        return blank
    amount = Decimal(str(value).strip().replace(",", ""))
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def required_money(value):
    amount = paise(value, blank=None)
    if amount is None:
        raise ValueError("Missing required amount")
    return amount


def records(workbook, sheet):
    rows = iter(workbook[sheet].values)
    headers = next(rows)
    for row_number, cells in enumerate(rows, start=2):
        if any(value is not None for value in cells):
            yield row_number, dict(zip(headers, cells))


def insert(db, table, values):
    placeholders = ", ".join("?" for _ in values)
    db.execute(f"INSERT INTO {table} VALUES ({placeholders})", values)


def log_issue(db, sheet, row, entity, kind, detail):
    insert(db, "data_quality_log", (sheet, row, entity, kind, detail))


def load_rows(db, workbook, sheet, table, transform):
    for number, row in records(workbook, sheet):
        try:
            insert(db, table, (*transform(row, number), number))
        except (KeyError, ValueError, ArithmeticError, sqlite3.IntegrityError) as error:
            raise ValueError(f"{sheet}, row {number}: {error}") from error


def load_details(db, workbook, as_of):
    names = {}
    mids = {}
    for _, row in records(workbook, "Outlets"):
        code, name = row["Outlet code"], row["Outlet"]
        insert(db, "outlets", (code, name, row["UPI MID"], row["Card MID"]))
        insert(db, "locations", (code, name))
        names.update({code.upper(): code, name.upper(): code})
        mids.update({str(row[column]): code for column in ("UPI MID", "Card MID") if row[column]})
        for aggregator in ("Zomato", "Swiggy"):
            if restaurant := row[f"{aggregator} restaurant ID"]:
                insert(db, "restaurants", (aggregator, restaurant, code))
    insert(db, "locations", ("CANTEEN", "Staff Canteen (CK)"))
    aliases = {"KORMANGALA": "BLR01", "MALLESWARAM": "BLR07", "INDIRA NAGAR": "BLR02",
               "CENTRAL KITCHEN - BOMMASANDRA": "CK", "STAFF CANTEEN (CK)": "CANTEEN"}
    vendor_names = {}
    for _, row in records(workbook, "Vendors"):
        vendor, name = row["Vendor ID"], row["Vendor name"]
        vendor_names[vendor] = name
        insert(db, "vendors", (vendor, name, row["Category"]))

    def location(value, sheet, number):
        key = str(value).strip().upper()
        if key in aliases:
            code = aliases[key]
            if key != "STAFF CANTEEN (CK)":
                log_issue(db, sheet, number, code, "location_alias", f"Mapped {value!r} to {code}.")
            return code
        return names[key]

    def sale(row, _):
        orders = int(row["Orders"])
        if orders != row["Orders"]:
            raise ValueError("Expected whole-number order count")
        return (date_text(row["Date"]), row["Outlet code"], row["Channel"], required_money(row["Net sales"]),
                orders, *(paise(row[column]) for column in SALE_AMOUNTS))

    def payout(row, number):
        order_value = required_money(row["Net order value"])
        fees = tuple(paise(row[column]) for column in DEDUCTIONS)
        expected = required_money(row["Payout expected"])
        received = paise(row["Amount received"], blank=None)
        if order_value - sum(fees) != expected:
            raise ValueError("Net order value less deductions differs from expected payout")
        if received is None:
            log_issue(db, "Aggregator payouts", number, row["Settlement ID"], "missing_receipt",
                      row["Status"])
        elif received != expected:
            log_issue(db, "Aggregator payouts", number, row["Settlement ID"], "receipt_difference",
                      "Recorded receipt differs from the expected payout.")
        return (row["Settlement ID"], row["Aggregator"], row["Restaurant ID"],
                date_text(row["Period from"]), date_text(row["Period to"]), date_text(row["Payout date"]),
                order_value, sum(fees), expected, received, *fees, row["UTR"], row["Status"])

    def invoice(row, number):
        sheet = "Purchase invoices"
        vendor = row["Vendor ID"]
        invoice_no = row["Vendor invoice no"]
        paid, outstanding = paise(row["Amount paid"]), paise(row["Balance due"])
        total = required_money(row["Invoice total"])
        taxable = required_money(row["Taxable value"])
        gst = sum(paise(row[key]) for key in ("CGST", "SGST", "IGST"))
        if (total - paid, total - taxable) != (outstanding, gst):
            raise ValueError("Purchase invoice amounts do not reconcile")
        when = date_text(row["Invoice date"])
        if isinstance(row["Invoice date"], str):
            log_issue(db, sheet, number, invoice_no, "date_normalized", f"Invoice date normalized to {when}.")
        if (row["Vendor name (as on bill)"] or "").strip() != vendor_names[vendor]:
            log_issue(db, sheet, number, invoice_no, "vendor_name_alias", f"Matched the vendor using ID {vendor}.")
        if paid and not row["Payment ref"]:
            log_issue(db, sheet, number, invoice_no, "missing_payment_reference",
                      "Payment recorded on the invoice without a bank reference.")
        return (vendor, invoice_no, when, date_text(row["Due date"]), outstanding, paid, total, taxable, gst,
                location(row["Bill to"], sheet, number), row["Category"], row["Payment ref"])

    def catering(row, number):
        net, gst, total, paid, balance = (paise(row[column]) for column in
                                         ("Net", "GST @5%", "Invoice total", "Amount received", "Balance"))
        if (net + gst, total - paid) != (total, balance):
            raise ValueError("Catering invoice amounts do not reconcile")
        date_received = date_text(row["Received on"]) if row["Received on"] else None
        if paid and date_received is None:
            log_issue(db, "Catering invoices", number, row["Invoice no"], "missing_receipt_date",
                      "Receipt amount is recorded without a receipt date.")
        invoice_date = date_text(row["Invoice date"])
        if invoice_date > as_of:
            log_issue(db, "Catering invoices", number, row["Invoice no"], "invoice_after_snapshot",
                      "Invoice is dated after the snapshot but is included in the workbook receivable total.")
        return (row["Invoice no"], invoice_date, date_text(row["Event date"]),
                date_text(row["Due date"]), date_received, row["Client"],
                location(row["Billed by outlet"], "Catering invoices", number), net, gst, total, paid, balance)

    load_rows(db, workbook, "Daily sales", "sales", sale)
    load_rows(db, workbook, "Aggregator payouts", "payouts", payout)
    load_rows(db, workbook, "Purchase invoices", "invoices", invoice)
    load_rows(db, workbook, "Catering invoices", "catering", catering)
    for number, row in records(workbook, "Petty cash"):
        sheet = "Petty cash"
        code = location(row["Outlet"], sheet, number)
        if str(row["Bill available"]).strip().lower() != "yes":
            log_issue(db, sheet, number, code, "missing_bill", "The row does not record a bill as available.")
        insert(db, "petty_cash", (number, date_text(row["Date"]), code, row["Item"],
                                  required_money(row["Amount"]), row["Bill available"]))
    for number, row in records(workbook, "Cash-UPI variance"):
        sheet = "Cash-UPI variance"
        code = location(row["Outlet"], sheet, number)
        amounts = tuple(paise(row[column]) for column in VARIANCE_AMOUNTS)
        if amounts[4] + amounts[5] != amounts[6]:
            raise ValueError(f"{sheet}, row {number}: cash and UPI differences do not sum to net difference")
        if not row["Cashier remarks"]:
            log_issue(db, sheet, number, code, "missing_variance_reason", "No reason was recorded.")
        insert(db, "variances", (number, date_text(row["Date"]), code, *amounts, row["Cashier remarks"]))
    for _, row in records(workbook, "Bank accounts"):
        insert(db, "bank_accounts", (row["Account"], row["Bank"], row["Used for"],
                                     paise(row["Opening balance 1 Sep 2026"])))
    load_bank(db, workbook, mids)


def load_bank(db, workbook, mids):
    refs = {row[0] for row in db.execute("SELECT payment_ref FROM invoices WHERE payment_ref IS NOT NULL")}
    for number, row in records(workbook, "Bank statement"):
        narration = row["Narration"] or ""
        upper = narration.upper()
        ref = row["Ref no"]
        credit, debit = paise(row["Deposit (Cr)"]), paise(row["Withdrawal (Dr)"])
        category = next((name for prefix, name in BANK_PREFIXES if upper.startswith(prefix)), None)
        if category is None and debit and ref in refs:
            category = "vendor payment"
        if category is None and credit and "NO/CAT/" in upper:
            category = "catering receipt"
        if category is None:
            category = "uncategorized"
            log_issue(db, "Bank statement", number, ref or str(number), "uncategorized_narration",
                      "No supported classification matched the bank reference or narration.")
        known_codes = {mids[token] for token in re.findall(r"[A-Z0-9]+", upper) if token in mids}
        known_codes.update(re.findall(r"\bBLR0[1-8]\b", upper))
        outlet = next(iter(known_codes)) if len(known_codes) == 1 else None
        if outlet is None and category in {"cash deposit", "upi settlement", "card settlement"}:
            log_issue(db, "Bank statement", number, ref or str(number), "unknown_outlet",
                      "The bank narration does not identify a unique outlet.")
        insert(db, "bank", (number, date_text(row["Txn date"]), date_text(row["Value date"]),
                            ref, narration, category, outlet, debit, credit, required_money(row["Balance"])))


def import_workbook(workbook_path, db_path):
    source, target = Path(workbook_path).resolve(), Path(db_path).resolve()
    if target == source:
        raise ValueError("Choose a database path different from the workbook path")
    with closing(load_workbook(source, read_only=True, data_only=True)) as workbook:
        label, as_of = next(workbook["Vendor payables"].values)[:2]
        if label != "As of":
            raise ValueError("Expected snapshot date in Vendor payables!B1")
        with TemporaryDirectory(dir=target.parent) as directory:
            staged = Path(directory) / "snapshot.sqlite3"
            with closing(sqlite3.connect(staged)) as db, db:
                db.execute("PRAGMA foreign_keys = ON")
                db.executescript(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))
                load_details(db, workbook, date_text(as_of))
                db.execute("INSERT INTO snapshot SELECT ?, MIN(sale_date), MAX(sale_date) FROM sales",
                           (date_text(as_of),))
            staged.replace(target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook", type=Path)
    parser.add_argument("--db", type=Path, default=Path("finance.sqlite3"))
    args = parser.parse_args()
    try:
        import_workbook(args.workbook, args.db)
    except (OSError, KeyError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"Import failed: {error}\n")
    print(f"Imported workbook into {args.db}")
