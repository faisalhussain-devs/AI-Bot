"""Execute requests using validated filters, approved SQL and shared provenance."""

from calendar import monthrange
from datetime import date

from finance import compare_payouts, vendor_balances
from query_catalog import CATALOG, COUNT_METRICS
from query_contract import FILTERS, Period


class QueryError(ValueError):
    """The request requires clarification or exceeds the dataset's scope."""


def workbook_coverage(db):
    return db.execute("SELECT * FROM snapshot").fetchone()


def periods_for(db, query, *, source_end=None):
    snapshot = workbook_coverage(db)
    first = date.fromisoformat(snapshot["first_sale_date"])
    last = max(date.fromisoformat(snapshot["as_of"]), source_end or date.min)
    for period in query.periods:
        if period.start < first or period.end > last:
            raise QueryError(f"The workbook covers {first} to {last}. Please use dates in that range.")
    return query.periods or [Period(start=first, end=last)]


def validate_options(query, *, filters=(), groupings=(), allow_sort=False):
    for field in FILTERS:
        if field not in filters and getattr(query, field):
            raise QueryError(f"This calculation does not support the {field} filter.")
    if not set(query.group_by).issubset(groupings):
        raise QueryError("That grouping is unavailable for the requested calculation.")
    if not allow_sort and (query.sort_by or query.ascending or query.limit):
        raise QueryError("This calculation has a fixed sort order.")


def resolve_values(db, family, dimension, values):
    code, name = family.dimensions[dimension]
    master = {"outlet": "SELECT code, name FROM outlets", "location": "SELECT code, name FROM locations",
              "vendor": "SELECT id, name FROM vendors"}
    sql = master.get(dimension, f"SELECT DISTINCT {code}, {name} FROM {family.source} WHERE {code} IS NOT NULL")
    rows = db.execute(sql).fetchall()
    resolved = []
    for value in values:
        token = value.strip().casefold()
        if dimension in {"location", "outlet"}:
            token = {"central kitchen - bommasandra": "ck", "staff canteen": "canteen",
                     "kormangala": "blr01", "malleswaram": "blr07", "indira nagar": "blr02"}.get(token, token)
        exact = [row for row in rows if token in (str(row[0]).casefold(), str(row[1]).casefold())]
        hits = exact or [row for row in rows if token in str(row[1]).casefold()]
        if len(hits) != 1:
            choices = ", ".join(str(row[1]) for row in hits[:4])
            message = f"{value!r} is ambiguous. Did you mean {choices}?" if hits else f"No {dimension} matches {value!r}."
            raise QueryError(message)
        resolved.append(hits[0][0])
    return tuple(dict.fromkeys(resolved))


def provenance(db, sources):
    references, issues = [], {}
    for sheet, row_numbers in sources.items():
        if row_numbers is None:
            references.append({"sheet": sheet})
            continue
        numbers = sorted(row_numbers)
        reference = {"sheet": sheet, "row_count": len(numbers)}
        if numbers:
            reference["row_span"] = [numbers[0], numbers[-1]]
        references.append(reference)
        if not numbers:
            continue
        rows = db.execute("""
            SELECT source_row, issue_type, detail, entity FROM data_quality_log
            WHERE source_sheet = ? ORDER BY source_row, issue_type
        """, (sheet,))
        for row in rows:
            if row["source_row"] in row_numbers:
                key = (sheet, row["issue_type"])
                issue = issues.setdefault(key, {"sheet": sheet, "kind": row["issue_type"], "count": 0, "examples": []})
                issue["count"] += 1
                if len(issue["examples"]) < 3:
                    issue["examples"].append({"row": row["source_row"], "entity": row["entity"], "detail": row["detail"]})
    return references, list(issues.values())


def pack(db, action, result, sources):
    references, issues = provenance(db, sources)
    return {"action": action, "result": result, "sources_used": references, "quality_notes": issues}


def aggregate(db, query):
    family = CATALOG[query.metrics[0]]
    if any(CATALOG[metric] is not family for metric in query.metrics):
        raise QueryError("Those metrics use different source tables or date bases. Please ask for one group of metrics at a time.")
    grouping = set(family.dimensions) | {"day", "month"}
    validate_options(query, filters={name for name, dim in FILTERS.items() if dim in family.dimensions},
                     groupings=grouping, allow_sort=True)
    source_end = db.execute(f"SELECT MAX({family.date_sql}) FROM {family.source}").fetchone()[0]
    allowed_periods = periods_for(db, query, source_end=date.fromisoformat(source_end) if source_end else None)
    snapshot = workbook_coverage(db)["as_of"]
    params = {"as_of": snapshot}
    conditions = [f"{family.date_sql} BETWEEN :start AND :end"]
    for name, dimension in FILTERS.items():
        values = getattr(query, name)
        if values:
            codes = resolve_values(db, family, dimension, values)
            bindings = {f"{dimension}_{index}": code for index, code in enumerate(codes)}
            params.update(bindings)
            conditions.append(f"{family.dimensions[dimension][0]} IN ({', '.join(':' + key for key in bindings)})")
    if set(query.metrics) == {"vendor_overdue"}:
        conditions += ["f.outstanding_paise > 0", "f.due_date < :as_of"]
    elif set(query.metrics) <= {"vendor_outstanding", "vendor_overdue", "open_purchase_invoices"}:
        conditions.append("f.outstanding_paise > 0")
    if set(query.metrics) == {"catering_outstanding"} and "client" in query.group_by:
        conditions.append("f.outstanding_paise > 0")
    dimensions = dict(family.dimensions)
    dimensions["day"] = (family.date_sql, family.date_sql)
    month = f"substr({family.date_sql}, 1, 7)"
    dimensions["month"] = (month, month)
    select = [f"COALESCE({dimensions[group][1]}, 'Unknown') AS {group}" for group in query.group_by]
    select += [f"COALESCE(SUM({family.metrics[metric]}), 0) AS {metric}" for metric in query.metrics]
    where = " AND ".join(conditions)
    source = f"FROM {family.source} WHERE {where}"
    grouped = f" GROUP BY {', '.join(dimensions[group][0] for group in query.group_by)}" if query.group_by else ""
    direction = "ASC" if query.ascending else "DESC"
    sort = f"{query.sort_by or query.metrics[0]} {direction}"
    if query.group_by:
        sort += ", " + ", ".join(query.group_by)
    limit = " LIMIT :limit" if query.limit else ""
    params["limit"] = query.limit
    periods = []
    used = set()
    for period in allowed_periods:
        params.update(start=period.start.isoformat(), end=period.end.isoformat())
        matched = {row[0] for row in db.execute(f"SELECT f.source_row {source}", params)}
        used.update(matched)
        rows = []
        if matched:
            rows = [dict(row) for row in db.execute(
                f"SELECT {', '.join(select)} {source}{grouped} ORDER BY {sort}{limit}", params
            )]
        block = {"start": params["start"], "end": params["end"], "rows": rows}
        if query.group_by and query.limit is None and rows:
            block["total"] = {metric: sum(row[metric] for row in rows) for metric in query.metrics}
        periods.append(block)
    sources = {family.sheet: used}
    if "JOIN outlets" in family.source or "JOIN restaurants" in family.source:
        sources["Outlets"] = None
    if "JOIN vendors" in family.source:
        sources["Vendors"] = None
    return pack(db, "aggregate", {"metrics": query.metrics, "group_by": query.group_by, "periods": periods,
                                 "date_basis": family.date_basis, "as_of": snapshot if family.uses_snapshot else None,
                                 "count_metrics": [metric for metric in query.metrics if metric in COUNT_METRICS]}, sources)


def payout_comparison(db, query):
    validate_options(query, filters={"aggregators", "outlets"}, groupings={"outlet"})
    if not query.periods:
        raise QueryError("Which calendar month should I compare?")
    settlement_family = CATALOG["payout_received"]
    aggregators = resolve_values(db, settlement_family, "aggregator", query.aggregators or ["Zomato", "Swiggy"])
    outlet_codes = resolve_values(db, settlement_family, "outlet", query.outlets) if query.outlets else ()
    sources = {"Daily sales": set(), "Aggregator payouts": set(), "Outlets": None}
    comparisons = []
    for period in periods_for(db, query):
        month = period.start.strftime("%Y-%m")
        if period.start.day != 1 or period.end != date(period.start.year, period.start.month,
                                                       monthrange(period.start.year, period.start.month)[1]):
            raise QueryError("Use a full calendar month for the sales-versus-payout comparison.")
        for aggregator in aggregators:
            by_outlet = bool(query.group_by or outlet_codes)
            result = compare_payouts(db, month, aggregator, by_outlet=by_outlet)
            if outlet_codes:
                result["outlets"] = [row for row in result["outlets"] if row["outlet_code"] in outlet_codes]
                result["totals"] = {key: sum(row[key] for row in result["outlets"]) for key in result["totals"]}
            comparisons.append(result)
            dates = (aggregator, period.start.isoformat(), period.end.isoformat())
            sales = db.execute("""
                SELECT source_row, outlet_code FROM sales WHERE channel = ? AND sale_date BETWEEN ? AND ?
            """, dates)
            payouts = db.execute("""
                SELECT p.source_row, r.outlet_code FROM payouts p JOIN restaurants r
                ON r.aggregator = p.aggregator AND r.restaurant_id = p.restaurant_id
                WHERE p.aggregator = ? AND p.payout_date BETWEEN ? AND ?
            """, dates)
            for sheet, rows in (("Daily sales", sales), ("Aggregator payouts", payouts)):
                sources[sheet].update(row[0] for row in rows if not outlet_codes or row[1] in outlet_codes)
    return pack(db, "compare_payouts", comparisons, sources)


def balance_at(db, as_of):
    return db.execute("""
        SELECT source_row, txn_date, balance_paise FROM bank WHERE txn_date <= ?
        ORDER BY txn_date DESC, source_row DESC LIMIT 1
    """, (as_of,)).fetchone()


def bank_balance(db, query):
    validate_options(query)
    balances = [balance_at(db, period.end.isoformat()) for period in periods_for(db, query)]
    return pack(db, "bank_balance", [dict(row) for row in balances],
                {"Bank statement": {row["source_row"] for row in balances}})


def pay_overdue_scenario(db, query):
    validate_options(query)
    if query.periods:
        raise QueryError("The overdue payment scenario is available at the workbook snapshot date.")
    as_of = workbook_coverage(db)["as_of"]
    closing = balance_at(db, as_of)
    overdue = vendor_balances(db, overdue_only=True)
    amount = overdue["outstanding_paise"]
    invoices = {row[0] for row in db.execute("""
        SELECT source_row FROM invoices WHERE invoice_date <= ? AND due_date < ? AND outstanding_paise > 0
    """, (as_of, as_of))}
    return pack(db, "pay_overdue_scenario", {
        "as_of": as_of, "closing_balance_paise": closing["balance_paise"], "overdue_paise": amount,
        "projected_balance_paise": closing["balance_paise"] - amount, "vendors": overdue["vendor_count"],
        "invoices": overdue["open_invoice_count"],
    }, {"Bank statement": {closing["source_row"]}, "Purchase invoices": invoices, "Vendors": None})


def execute_query(db, query):
    if query.action == "clarify":
        questions = {
            "metric": "Which measure should I use, such as net sales, actual payouts or outstanding bills?",
            "period": "Which date range or month should I use?",
            "entity": "Which outlet, vendor, client or aggregator did you mean?",
            "unsupported": "I can answer from the workbook's sales, settlements, invoices, catering, bank and cash records. Could you narrow the question to one of those?",
            "combine": "Those measures use separate sources or date bases. Which would you like to see first?",
        }
        return pack(db, "clarify", questions[query.clarification], {})
    comparison_metrics = {"net_sales", "settlement_order_value", "payout_deductions", "payout_expected",
                          "payout_received", "payout_missing", "payout_short"}
    supported_comparison = query.action == "compare_payouts" and set(query.metrics) <= comparison_metrics
    if query.action != "aggregate" and query.metrics and not supported_comparison:
        raise QueryError("This action uses a fixed set of metrics.")
    operations = {"aggregate": aggregate, "compare_payouts": payout_comparison,
                  "bank_balance": bank_balance, "pay_overdue_scenario": pay_overdue_scenario}
    return operations[query.action](db, query)
