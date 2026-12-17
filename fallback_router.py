"""Route a small set of finance questions when a model is unavailable."""

import logging
import re

from providers import ServiceError
from query_contract import Query
from resolve_question import MONTH_TOKEN, explicit_periods


LOGGER = logging.getLogger(__name__)
PLATFORM = r"(?P<platform>zomato|swiggy)"
MONTH = rf"(?:(?:{MONTH_TOKEN})(?: 20\d{{2}})?|last month|this month)"
PAYOUT = re.compile(
    rf"how much did {PLATFORM} pay(?: us)?(?: in {MONTH})?"
    r"(?:[,?]? and (?:does it match|how does that compare (?:to|with)) (?:our )?(?:net )?sales)?"
)
PAYOUT_COMPARISON = re.compile(
    rf"compare {PLATFORM} payouts? (?:to|with|vs\.?) (?:our )?(?:net )?sales"
    rf"(?P<outlets> for each outlet| by outlet)?(?: in {MONTH})?"
    r"(?P<biggest>\.? which gap is biggest)?"
)
VENDOR_BALANCES = re.compile(
    r"which (?:vendors|suppliers) (?:haven't we paid|are unpaid)(?:,? and how much do we owe them)?"
    r"|(?:how much do we owe|what do we owe) (?:our )?(?:vendors|suppliers)"
    r"|(?:list|show) (?:me )?(?:unpaid (?:vendors|suppliers)|(?:vendor|supplier) payables)"
)
OVERDUE_VENDORS = re.compile(
    r"which (?:vendors|suppliers) are overdue"
    r"(?P<scenario>,? and what happens to cash if we pay them all this week)?"
)
OUTLET_RANK = re.compile(
    rf"which (?:outlet|branch) (?:did|performed) (?P<rank>best|worst)(?: in)? (?P<month>{MONTH})"
    r"(?: by (?P<metric>net sales|gross sales|orders))?"
)
SALES = re.compile(
    rf"(?:show (?:me )?)?(?P<metric>net sales|gross sales)(?: in {MONTH}| {MONTH}"
    rf"| from {MONTH} (?:to|through) {MONTH})(?P<outlets> by outlet)?"
)
SALES_METRICS = {"net sales": "net_sales", "gross sales": "gross_sales", "orders": "sales_orders"}


def payout_query(text, as_of, month=None):
    comparison = PAYOUT_COMPARISON.fullmatch(text)
    match = comparison or PAYOUT.fullmatch(text)
    if not match:
        return None
    periods = explicit_periods(month or text, as_of)
    if not periods:
        return Query(action="clarify", clarification="period")
    by_outlet = comparison and (comparison["outlets"] or comparison["biggest"])
    return Query(action="compare_payouts", aggregators=[match["platform"].title()], periods=periods,
                 group_by=["outlet"] if by_outlet else [])


def rule_query(question, previous, pending, as_of):
    text = " ".join(question.casefold().replace("’", "'").split()).rstrip("?.!")
    query = payout_query(text, as_of)
    if query:
        return query

    if pending and re.fullmatch(rf"(?:in )?{MONTH}", text):
        pending_text = " ".join(pending.casefold().split()).rstrip("?.!")
        query = payout_query(pending_text, as_of, month=text)
        if query:
            return query

    if previous and previous.action == "compare_payouts":
        switch = re.fullmatch(rf"(?:and|what about) {PLATFORM}", text)
        if switch:
            return Query.model_validate(previous.model_dump() | {"aggregators": [switch["platform"].title()]})
        if text in {"by outlet", "break it down by outlet", "break that down by outlet"}:
            return Query.model_validate(previous.model_dump() | {"group_by": ["outlet"]})

    if VENDOR_BALANCES.fullmatch(text):
        return Query(action="aggregate", metrics=["vendor_outstanding"], group_by=["vendor"])
    overdue = OVERDUE_VENDORS.fullmatch(text)
    if overdue:
        if overdue["scenario"]:
            return Query(action="pay_overdue_scenario")
        return Query(action="aggregate", metrics=["vendor_overdue"], group_by=["vendor"])

    rank = OUTLET_RANK.fullmatch(text)
    if rank:
        if rank["rank"] == "worst" and not rank["metric"]:
            return Query(action="clarify", clarification="metric")
        metric = SALES_METRICS[rank["metric"] or "net sales"]
        return Query(action="aggregate", metrics=[metric], periods=explicit_periods(rank["month"], as_of),
                     group_by=["outlet"], sort_by=metric, ascending=rank["rank"] == "worst", limit=1)

    sales = SALES.fullmatch(text)
    if sales:
        return Query(action="aggregate", metrics=[SALES_METRICS[sales["metric"]]],
                     periods=explicit_periods(text, as_of), group_by=["outlet"] if sales["outlets"] else [])
    return None


class FallbackRouter:
    def __init__(self, primary=None):
        self.primary = primary

    def parse(self, question, previous, pending, as_of):
        if self.primary is not None:
            try:
                return self.primary.parse(question, previous, pending, as_of)
            except ServiceError as error:
                LOGGER.warning("%s; trying local question rules", error)
        return rule_query(question, previous, pending, as_of)
