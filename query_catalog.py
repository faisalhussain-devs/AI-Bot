"""Approved SQL expressions, source tables and accounting definitions."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Family:
    sheet: str
    source: str
    date_sql: str
    date_basis: str
    dimensions: dict
    metrics: dict
    uses_snapshot: bool = False


OUTLET = {"outlet": ("o.code", "o.name")}
LOCATION = {"location": ("l.code", "l.name")}
CATEGORY = {"category": ("f.category", "f.category")}
AGGREGATOR = {"aggregator": ("f.aggregator", "f.aggregator")}
VENDOR = {"vendor": ("v.id", "v.name")}
CHANNEL = {"channel": ("f.channel", "f.channel")}
CLIENT = {"client": ("f.client", "f.client")}

FAMILIES = (
    Family("Daily sales", "sales f JOIN outlets o ON o.code = f.outlet_code",
           "f.sale_date", "POS sale date", OUTLET | CHANNEL, {
        "net_sales": "f.net_sales_paise", "gross_sales": "f.gross_paise", "sales_orders": "f.orders",
        "sales_discounts": "f.discounts_paise", "loyalty_redeemed": "f.loyalty_paise",
        "sales_gst": "f.gst_paise", "sales_billed": "f.billed_paise", "pos_cash": "f.cash_paise",
        "pos_upi": "f.upi_paise", "pos_card": "f.card_paise",
        "pos_aggregator_or_credit": "f.aggregator_or_credit_paise",
    }),
    Family("Aggregator payouts", """
        payouts f JOIN restaurants r ON r.aggregator = f.aggregator AND r.restaurant_id = f.restaurant_id
        JOIN outlets o ON o.code = r.outlet_code
    """, "f.payout_date", "settlement payout date", OUTLET | AGGREGATOR, {
        "settlement_order_value": "f.order_value_paise", "payout_expected": "f.expected_paise",
        "payout_received": "f.received_paise", "payout_deductions": "f.deductions_paise",
        "commission": "f.commission_paise", "commission_gst": "f.commission_gst_paise",
        "penalties": "f.penalties_paise", "ads": "f.ads_paise", "tds": "f.tds_paise",
        "payout_missing": "CASE WHEN f.received_paise IS NULL THEN f.expected_paise ELSE 0 END",
        "payout_short": "CASE WHEN f.received_paise < f.expected_paise THEN f.expected_paise - f.received_paise ELSE 0 END",
    }),
    Family("Purchase invoices", """
        invoices f JOIN vendors v ON v.id = f.vendor_id JOIN locations l ON l.code = f.location_code
    """, "f.invoice_date", "purchase invoice date; payment and balance fields reflect the snapshot",
           VENDOR | LOCATION | CATEGORY, {
        "purchases_total": "f.total_paise", "purchases_taxable": "f.taxable_paise",
        "purchases_gst": "f.gst_paise", "purchase_invoices": "1", "vendor_paid": "f.paid_paise",
        "vendor_outstanding": "f.outstanding_paise",
        "vendor_overdue": "CASE WHEN f.due_date < :as_of THEN f.outstanding_paise ELSE 0 END",
        "open_purchase_invoices": "f.outstanding_paise > 0",
    }, uses_snapshot=True),
    Family("Catering invoices", "catering f JOIN outlets o ON o.code = f.outlet_code",
           "f.invoice_date", "catering invoice date; receivables reflect the snapshot", OUTLET | CLIENT, {
        "catering_net": "f.net_paise", "catering_gst": "f.gst_paise", "catering_billed": "f.total_paise",
        "catering_outstanding": "f.outstanding_paise",
    }, uses_snapshot=True),
    Family("Catering invoices", "catering f JOIN outlets o ON o.code = f.outlet_code",
           "f.received_date", "recorded catering receipt date", OUTLET | CLIENT, {
        "catering_received": "f.received_paise",
    }),
    Family("Bank statement", "bank f LEFT JOIN outlets o ON o.code = f.outlet_code",
           "f.txn_date", "bank transaction date for the main operating account", OUTLET | CATEGORY, {
        "bank_credits": "f.credit_paise", "bank_debits": "f.debit_paise",
        "bank_net_flow": "f.credit_paise - f.debit_paise",
    }),
    Family("Petty cash", "petty_cash f JOIN outlets o ON o.code = f.outlet_code",
           "f.expense_date", "petty cash expense date", OUTLET, {"petty_cash": "f.amount_paise"}),
    Family("Cash-UPI variance", "variances f JOIN outlets o ON o.code = f.outlet_code",
           "f.variance_date", "date of POS close and cash count", OUTLET, {
        "cash_variance": "f.cash_change_paise", "upi_variance": "f.upi_change_paise",
        "net_variance": "f.net_change_paise",
    }),
)

CATALOG = {metric: family for family in FAMILIES for metric in family.metrics}
COUNT_METRICS = {"sales_orders", "purchase_invoices", "open_purchase_invoices"}
