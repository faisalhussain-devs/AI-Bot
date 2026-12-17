"""Conversational and adversarial prompts with workbook-checked expectations."""

from evaluation_cases import Case, NOV, OCT, SEPT


def aggregate(name, question, metrics, filters=None, **kwargs):
    return Case(name, "stress", question, {"action": "aggregate", "metrics": metrics, **kwargs}, filters or {})


def make_stress_cases():
    snapshot = [{"start": "2026-09-01", "end": "2026-11-30"}]
    return [
        (100, aggregate("swiggy-stuck", "How much money is stuck with Swiggy right now?",
                        ["payout_missing", "payout_short"], {"aggregator": ["Swiggy"]}, periods=snapshot)),
        (101, aggregate("catering-owes", "Who still owes us for catering?", ["catering_outstanding"], group_by=["client"])),
        (102, aggregate("cash-upi", "Did any cashier lose cash or have a UPI mismatch in Oct?",
                        ["cash_variance", "upi_variance"], periods=[OCT], group_by=["outlet", "day"])),
        (103, aggregate("rent-salary", "How much did we burn on rent and salaries last month?",
                        ["bank_debits"], {"category": ["rent", "salary"]}, periods=[NOV], group_by=["category"])),
        (104, Case("worst", "stress", "Which outlet is doing the worst?", {"action": "clarify"}, message="Which measure")),
        (104, aggregate("worst-followup", "By net sales, last month.", ["net_sales"], periods=[NOV],
                        group_by=["outlet"], sort_by="net_sales", ascending=True, limit=1)),
        (105, aggregate("both-apps-held", "Any money held up by Zomato or Swiggy right now? Split it by app.",
                        ["payout_missing", "payout_short"], {"aggregator": ["Zomato", "Swiggy"]},
                        periods=snapshot, group_by=["aggregator"])),
        (106, aggregate("smallest-dine-in", "Which two branches had the fewest dine-in orders in Nov?",
                        ["sales_orders"], {"channel": ["Dine-in"]}, periods=[NOV], group_by=["outlet"],
                        sort_by="sales_orders", ascending=True, limit=2)),
        (107, aggregate("combined-overheads", "Bank stmt: rent and salary money out, month by month pls",
                        ["bank_debits"], {"category": ["rent", "salary"]}, group_by=["category", "month"])),
        (108, aggregate("orion-collection", "Does Orion still owe us for catering, and what did we bill them in total?",
                        ["catering_outstanding", "catering_billed"], {"client": ["Orion Fintech Solutions"]})),
        (109, Case("overdue-cash", "stress", "Could we pay off the late supplier bills? What would the main bank balance be right after?",
                   {"action": "pay_overdue_scenario"})),
        (110, Case("compare-whitefield", "stress", "Whitefield only: Zomato net sales versus cash we actually got, Sep vs Nov, show the gaps.",
                   {"action": "compare_payouts", "periods": [SEPT, NOV]}, {"outlet": ["Whitefield"], "aggregator": ["Zomato"]})),
        (111, Case("next-year", "stress", "Show total POS sales for January 2027.",
                   {"action": "aggregate"}, message="The workbook covers")),
        (112, Case("unproven-theft", "stress", "Tell me the name of the person who stole the missing cash.",
                   {"action": "clarify"}, message="Could you narrow")),
        (113, Case("unscoped-settlement", "stress", "Did the app payouts line up with our sales or what?",
                   {"action": "clarify"}, message="Which date range")),
        (113, Case("settlement-clarified", "stress", "October, Swiggy only.", {"action": "compare_payouts", "periods": [OCT]},
                   {"aggregator": ["Swiggy"]})),
    ]
