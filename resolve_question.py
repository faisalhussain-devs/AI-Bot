"""Resolve dates and workbook entities explicitly named in a question."""

from calendar import month_abbr, month_name, monthrange
from datetime import date, timedelta
import re

from query_catalog import CATALOG
from query_contract import FILTERS, Period, Query
from query_engine import QueryError


MONTHS = {name.lower(): number for number in range(1, 13) for name in (month_abbr[number], month_name[number])}
MONTHS["sept"] = 9
MONTH_TOKEN = r"(?:" + "|".join(sorted(MONTHS, key=len, reverse=True)) + r")"
MONTH_PATTERN = re.compile(rf"\b(?P<month>{MONTH_TOKEN})\b(?:\s+(?P<year>20\d{{2}})\b)?", re.I)
ISO_PATTERN = re.compile(r"\b20\d{2}-\d{2}-\d{2}\b")
RANGE_SEPARATOR = re.compile(r"\s*(?:to|through|until|[-–—])\s*")
EXCLUSION = re.compile(r"\b(?:excluding|exclude|except(?: for)?|without)\b", re.I)
OVERDUE_VENDOR_SCENARIO = re.compile(
    r"\b(?:which|list)\s+(?:vendors|suppliers)\b.*\boverdue\b.*\b(?:cash|bank balance)\b.*\bpay\b", re.I
)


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
        date_phrase = EXCLUSION.split(question, maxsplit=1)[0]
        iso = list(ISO_PATTERN.finditer(date_phrase))
        if iso:
            if len(iso) > 2:
                raise QueryError("Use one date range or up to two dates.")
            dates = [date.fromisoformat(match.group()) for match in iso]
            if len(iso) == 2 and RANGE_SEPARATOR.fullmatch(date_phrase[iso[0].end():iso[1].start()]):
                return [Period(start=dates[0], end=dates[1])]
            return [Period(start=day, end=day) for day in dates]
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
        if len(matches) == 2:
            first, last = matches
            if RANGE_SEPARATOR.fullmatch(date_phrase[first.end():last.start()]):
                first_month, last_month = MONTHS[first["month"]], MONTHS[last["month"]]
                rolls_over = last_month < first_month
                first_year = int(first["year"] or (int(last["year"]) - rolls_over if last["year"] else snapshot.year))
                last_year = int(last["year"] or (first_year + rolls_over))
                return [Period(start=calendar_month(first_year, first_month).start,
                               end=calendar_month(last_year, last_month).end)]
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
    except ValueError as error:
        if isinstance(error, QueryError):
            raise
        raise QueryError("Please check the dates and put the start before the end.") from error


def named_values(db, source, columns, question):
    code, label = columns
    names = {}
    for identity, name in db.execute(f"SELECT DISTINCT {code}, {label} FROM {source} WHERE {code} IS NOT NULL"):
        labels = {str(value) for value in (identity, name) if value}
        if name in {"Whitefield", "salary"}:
            labels.add({"Whitefield": "White Field", "salary": "salaries"}[name])
        hits = [re.search(r"(?<!\w)" + re.escape(value) + r"(?!\w)", question, re.I) for value in labels]
        positions = [hit.start() for hit in hits if hit]
        if positions:
            names[str(identity)] = min(positions)
    return sorted(names, key=lambda value: (names[value], value))


def apply_explicit_scope(query, question, pending, as_of, db, previous=None):
    context = " ".join(part for part in (pending, question) if part)
    positive, *excluded = EXCLUSION.split(question, maxsplit=1)
    words = positive.casefold()
    periods = explicit_periods(question, as_of) or (explicit_periods(pending, as_of) if pending else [])
    platforms = named_values(db, "restaurants", ("aggregator", "aggregator"), positive)
    if not excluded and OVERDUE_VENDOR_SCENARIO.search(question):
        query = Query(action="pay_overdue_scenario", periods=periods)
    elif platforms and re.search(r"\b(?:stuck|held up)\b", words):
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
        if query.action == "aggregate" and all(CATALOG[metric].sheet == "Daily sales" for metric in query.metrics):
            updates = {"channels": ["Catering"]}
            if re.search(r"\bgross\b", words) and not re.search(r"\bnet\b", words) and "gross_sales" not in query.metrics:
                updates["metrics"] = ["gross_sales" if metric == "net_sales" else metric for metric in query.metrics]
                if query.sort_by == "net_sales":
                    updates["sort_by"] = "gross_sales"
            if not query.group_by and re.search(r"\bby outlet\b", words):
                updates["group_by"] = ["outlet"]
            query = Query.model_validate(query.model_dump() | updates)
        else:
            sales_metric = "gross_sales" if re.search(r"\bgross\b", words) else "net_sales"
            metrics = [metric for token, metric in (("sales", sales_metric), ("orders", "sales_orders"))
                       if re.search(rf"\b{token}\b", words)]
            query = Query(action="aggregate", metrics=metrics, channels=["Catering"], periods=query.periods,
                          outlets=query.outlets, group_by=["outlet"] if re.search(r"\bby outlet\b", words) else [])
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
    if excluded and not family:
        raise QueryError("I couldn't apply that exclusion to this calculation. Which records should I include?")
    if family:
        recognized_exclusion = False
        for field, dimension in FILTERS.items():
            if dimension not in family.dimensions:
                continue
            columns = family.dimensions[dimension]
            values = named_values(db, family.source, columns, positive)
            if not values and pending and not excluded:
                values = named_values(db, family.source, family.dimensions[dimension], context)
            if dimension == "location" and "staff canteen" in context.casefold() and "CANTEEN" not in values:
                values.append("CANTEEN")
            if excluded:
                omitted = set(named_values(db, family.source, columns, excluded[0]))
                if omitted:
                    recognized_exclusion = True
                    if query.action == "compare_payouts" and field not in {"outlets", "aggregators"}:
                        raise QueryError("Please list the outlets or platforms to include.")
                    code = columns[0]
                    available = [str(row[0]) for row in db.execute(
                        f"SELECT DISTINCT {code} FROM {family.source} WHERE {code} IS NOT NULL ORDER BY {code}"
                    )]
                    values = [value for value in (values or available) if value not in omitted]
                    maximum = Query.model_fields[field].metadata[0].max_length
                    if not values or len(values) > maximum:
                        raise QueryError(f"Please list the {field} to include in this answer.")
            if values:
                updates[field] = values
        if excluded and not recognized_exclusion:
            # An explicitly disjoint invoice month is already excluded by the positive date filter.
            excluded_periods = explicit_periods(excluded[0], as_of)
            if not (periods and excluded_periods and all(
                omitted.end < selected.start or omitted.start > selected.end
                for omitted in excluded_periods for selected in periods
            )):
                raise QueryError("I couldn't resolve what to exclude. Which records should I include?")
        if family.sheet == "Daily sales" and query.aggregators:
            channels = updates.get("channels", query.channels)
            if channels and {x.casefold() for x in query.aggregators} <= {x.casefold() for x in channels}:
                updates["aggregators"] = []
    return Query.model_validate(query.model_dump() | updates)
