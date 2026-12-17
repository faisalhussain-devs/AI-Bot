"""Resolve dates and workbook entities explicitly named in a question."""

from calendar import month_abbr, month_name, monthrange
from datetime import date, timedelta
import re

from query_catalog import CATALOG
from query_contract import FILTERS, Period, Query


MONTHS = {name.lower(): number for number in range(1, 13) for name in (month_abbr[number], month_name[number])}
MONTHS["sept"] = 9
MONTH_TOKEN = r"(?:" + "|".join(sorted(MONTHS, key=len, reverse=True)) + r")"
MONTH_PATTERN = re.compile(rf"\b(?P<month>{MONTH_TOKEN})\b(?:\s+(?P<year>20\d{{2}})\b)?", re.I)
ISO_PATTERN = re.compile(r"\b20\d{2}-\d{2}-\d{2}\b")


def calendar_month(year, month):
    return Period(start=date(year, month, 1), end=date(year, month, monthrange(year, month)[1]))


def explicit_periods(question, as_of):
    question = question.casefold()
    snapshot = date.fromisoformat(as_of)
    reporting = snapshot + timedelta(days=1)
    if re.search(r"\blast month\b", question):
        previous = reporting.replace(day=1) - timedelta(days=1)
        return [calendar_month(previous.year, previous.month)]
    if re.search(r"\bthis month\b", question):
        return [calendar_month(reporting.year, reporting.month)]
    try:
        iso = [date.fromisoformat(value) for value in ISO_PATTERN.findall(question)]
        if len(iso) == 1:
            return [Period(start=iso[0], end=iso[0])]
        if len(iso) == 2 and iso[0] <= iso[1]:
            return [Period(start=iso[0], end=iso[1])]
        date_phrase = re.split(r"\b(?:excluding|exclude|except|without)\b", question, maxsplit=1)[0]
        named_range = re.search(
            rf"\b({MONTH_TOKEN})\s+(\d{{1,2}})\s+(?:to|through)\s+({MONTH_TOKEN})\s+(\d{{1,2}})\b",
            date_phrase,
        )
        if named_range:
            first_month, first_day, last_month, last_day = named_range.groups()
            return [Period(start=date(snapshot.year, MONTHS[first_month], int(first_day)),
                           end=date(snapshot.year, MONTHS[last_month], int(last_day)))]
        matches = list(MONTH_PATTERN.finditer(date_phrase))
        if not 1 <= len(matches) <= 2:
            return []
        year = next((int(match["year"]) for match in reversed(matches) if match["year"]), snapshot.year)
        if len(matches) == 1:
            match = matches[0]
            month = MONTHS[match["month"].lower()]
            day_range = re.match(r"\s+(\d{1,2})\s*(?:through|to|[-–])\s*(\d{1,2})\b", question[match.end():])
            day_number = re.match(r"\s+(\d{1,2})(?!\d)", question[match.end():])
            if day_range:
                first, last = (int(value) for value in day_range.groups())
                return [Period(start=date(year, month, first), end=date(year, month, last))]
            if day_number:
                day = date(year, month, int(day_number[1]))
                return [Period(start=day, end=day)]
        return [calendar_month(int(match["year"]) if match["year"] else year, MONTHS[match["month"].lower()])
                for match in matches]
    except ValueError:
        return []


def named_values(db, source, columns, question):
    code, label = columns
    names = {}
    for identity, name in db.execute(f"SELECT DISTINCT {code}, {label} FROM {source} WHERE {code} IS NOT NULL"):
        hits = [re.search(r"(?<!\w)" + re.escape(str(value)) + r"(?!\w)", question, re.I)
                for value in (identity, name) if value]
        positions = [hit.start() for hit in hits if hit]
        if positions:
            names[str(identity)] = min(positions)
    return sorted(names, key=lambda value: (names[value], value))


def apply_explicit_scope(query, question, pending, as_of, db, previous=None):
    words = question.casefold()
    context = " ".join(part for part in (pending, question) if part)
    periods = explicit_periods(question, as_of) or (explicit_periods(pending, as_of) if pending else [])
    platforms = named_values(db, "restaurants", ("aggregator", "aggregator"), question)
    if platforms and re.search(r"\b(?:stuck|held up)\b", words):
        if not periods:
            start = db.execute("SELECT first_sale_date FROM snapshot").fetchone()[0]
            periods = [Period(start=start, end=as_of)]
        query = Query(action="aggregate", metrics=["payout_missing", "payout_short"],
                      periods=periods, aggregators=platforms,
                      group_by=["aggregator"] if len(platforms) > 1 else [])
    elif "rent" in words and re.search(r"\bsalar(?:y|ies)\b", words):
        query = Query(action="aggregate", metrics=["bank_debits"], categories=["rent", "salary"],
                      periods=periods, group_by=["category", "month"] if "by month" in words else ["category"])
    elif "cashier" in words and re.search(r"\b(?:mismatch|lose cash|shortage)\b", words):
        query = Query(action="aggregate", metrics=["cash_variance", "upi_variance"], periods=periods,
                      group_by=["outlet", "day"])
    elif "catering" in words and re.search(r"\bwho\b.*\bowes us\b", words):
        query = Query(action="aggregate", metrics=["catering_outstanding"], periods=periods, group_by=["client"])
    elif re.search(r"\b(?:outlet|branch)\b.*\bworst\b", context, re.I):
        if not re.search(r"\b(?:net sales|sales|gross sales|orders|revenue)\b", context, re.I):
            return Query(action="clarify", clarification="metric")
        if not periods:
            return Query(action="clarify", clarification="period")
        metric = "sales_orders" if re.search(r"\borders\b", context, re.I) else (
            "gross_sales" if "gross sales" in context.casefold() else "net_sales"
        )
        query = Query(action="aggregate", metrics=[metric], periods=periods, group_by=["outlet"],
                      sort_by=metric, ascending=True, limit=1)
    elif "petty cash" in words and "missing bills" in words and "total" in words:
        query = Query(action="aggregate", metrics=["petty_cash"], periods=periods, outlets=query.outlets)
    elif re.search(r"\b(?:staff canteen|central kitchen)\b", words) and re.search(
        r"\b(?:taxable value|invoiced to|purchase spend)\b", words
    ):
        metrics = ["purchases_taxable" if "taxable value" in words else "purchases_total"]
        if "taxable value" in words and "gst" in words:
            metrics.append("purchases_gst")
        query = Query(action="aggregate", metrics=metrics)
    elif "catering" in words and re.search(r"\b(?:sales|orders)\b", words) and not re.search(r"\binvoices?\b", words):
        metrics = [metric for token, metric in (("sales", "net_sales"), ("orders", "sales_orders")) if token in words]
        query = Query(action="aggregate", metrics=metrics, channels=["Catering"], periods=query.periods)
    elif "catering" in words and re.search(r"\b(?:invoice|invoiced|billed)\b", words) and periods and not re.search(
        r"\b(?:net|pre-tax|excluding|received|outstanding|balance)\b", words
    ):
        metrics = query.metrics if "catering_billed" in query.metrics else ["catering_billed"]
        query = Query(action="aggregate", metrics=metrics, periods=periods, outlets=query.outlets,
                      clients=query.clients, group_by=query.group_by)
    if "bank statement" in words and re.search(r"\bby month\b", words):
        if "catering" in words and re.search(r"\breceipts?\b", words):
            query = Query(action="aggregate", metrics=["bank_credits"], categories=["catering receipt"])
        if query.action == "aggregate" and CATALOG[query.metrics[0]].sheet == "Bank statement":
            query = Query.model_validate(query.model_dump() | {"group_by": ["month"], "periods": periods})
    if query.action == "clarify":
        return query
    updates = {}
    if query.action == "compare_payouts" and not periods:
        if previous and previous.action == "compare_payouts" and previous.periods:
            periods = previous.periods
        else:
            return Query(action="clarify", clarification="period")
    if periods:
        updates["periods"] = periods
    elif query.action == "aggregate" and "vendor_overdue" in query.metrics and re.search(r"\bend of the workbook\b", words):
        updates["periods"] = []
    if query.limit and not re.search(r"\b(?:top|bottom|biggest|best|worst|highest|lowest|most|least|fewest|first|limit)\b"
                                     r"|\b(?:show|list|give)(?: me)? \d+\b", context, re.I):
        updates["limit"] = None
    family = CATALOG[query.metrics[0]] if query.action == "aggregate" else (
        CATALOG["payout_received"] if query.action == "compare_payouts" else None
    )
    if family:
        for field, dimension in FILTERS.items():
            if dimension not in family.dimensions:
                continue
            values = named_values(db, family.source, family.dimensions[dimension], question)
            if not values and pending:
                values = named_values(db, family.source, family.dimensions[dimension], context)
            if dimension == "location" and "staff canteen" in context.casefold() and "CANTEEN" not in values:
                values.append("CANTEEN")
            if dimension == "category" and "rent" in words and re.search(r"\bsalar(?:y|ies)\b", words):
                values = ["rent", "salary"]
            if values:
                updates[field] = values
        if family.sheet == "Daily sales" and query.aggregators:
            channels = updates.get("channels", query.channels)
            if channels and {x.casefold() for x in query.aggregators} <= {x.casefold() for x in channels}:
                updates["aggregators"] = []
    return Query.model_validate(query.model_dump() | updates)
