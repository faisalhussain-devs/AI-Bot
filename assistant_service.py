"""Finance conversation state and deterministic response formatting."""

from contextlib import closing
from pathlib import Path
import sqlite3
import time

from finance import connect
from query_contract import Query
from query_engine import QueryError, execute_query, workbook_coverage
from resolve_question import OVERDUE_VENDOR_SCENARIO, apply_explicit_scope


STATE_TTL_SECONDS = 3600
HELP = (
    "Ask about restaurant sales, aggregator payouts, vendors, purchases, catering, bank transactions or cash.\n"
    "Try: How much did Zomato pay in October, and does it match our sales?\n"
    "Then ask: Break that down by outlet.\n"
    "Use /mode to check your mode, /offline for local rules, or /online for the model."
)
FALLBACK_HELP = (
    "I couldn't interpret that with the local question rules. Try asking about Zomato or Swiggy payouts "
    "for a month, unpaid vendors, or which outlet did best last month."
)


class ConversationStore:
    def __init__(self, path):
        self.path = Path(path)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS conversation (
                    chat_id TEXT PRIMARY KEY, last_query TEXT, pending TEXT, updated INTEGER NOT NULL
                )
            """)
            db.execute("CREATE TABLE IF NOT EXISTS offline_chat (chat_id TEXT PRIMARY KEY)")

    def prefers_offline(self, chat_id):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT 1 FROM offline_chat WHERE chat_id = ?", (chat_id,)).fetchone() is not None

    def set_offline(self, chat_id, enabled):
        with closing(sqlite3.connect(self.path)) as db, db:
            if enabled:
                db.execute("INSERT OR IGNORE INTO offline_chat VALUES (?)", (chat_id,))
            else:
                db.execute("DELETE FROM offline_chat WHERE chat_id = ?", (chat_id,))

    def get(self, chat_id):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("""
                SELECT last_query, pending FROM conversation WHERE chat_id = ? AND updated >= ?
            """, (chat_id, int(time.time()) - STATE_TTL_SECONDS)).fetchone()
        if not row:
            return None, None
        return (Query.model_validate_json(row[0]) if row[0] else None, row[1])

    def save(self, chat_id, query, pending=None):
        now = int(time.time())
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM conversation WHERE updated < ?", (now - STATE_TTL_SECONDS,))
            db.execute("""
                INSERT INTO conversation VALUES (?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET last_query = excluded.last_query,
                    pending = excluded.pending, updated = excluded.updated
            """, (chat_id, query.model_dump_json() if query else None, pending, now))

    def clear(self, chat_id):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM conversation WHERE chat_id = ?", (chat_id,))


def rupees(paise):
    whole, fraction = divmod(abs(paise), 100)
    digits = str(whole)
    if len(digits) > 3:
        head, tail = digits[:-3], digits[-3:]
        leading = len(head) % 2
        groups = [head[index:index + 2] for index in range(leading, len(head), 2)]
        if leading:
            groups.insert(0, head[:leading])
        digits = ",".join([*groups, tail])
    sign = "-" if paise < 0 else ""
    return f"{sign}₹{digits}.{fraction:02d}"


def label(metric):
    names = {"pos_cash": "POS cash", "pos_upi": "POS UPI", "pos_card": "POS card", "sales_gst": "GST billed",
             "catering_gst": "Catering GST billed", "purchases_gst": "GST on purchases",
             "vendor_paid": "Vendor payments recorded", "payout_missing": "Expected on missing receipts",
             "payout_short": "Shortfall on recorded receipts", "upi_variance": "UPI variance"}
    return names.get(metric, metric.replace("_", " ").capitalize())


def aggregate_lines(data):
    def format_values(row):
        return " · ".join(
            f"{label(metric)}: {row[metric] if metric in data['count_metrics'] else rupees(row[metric])}"
            for metric in data["metrics"]
        )

    lines = [f"Date basis — {data['date_basis']}"]
    if {"cash_variance", "upi_variance"} & set(data["metrics"]):
        lines.append("Register differences identify mismatches. They do not establish that a cashier lost money.")
    if data["as_of"]:
        lines.append(f"Workbook snapshot — {data['as_of']}")
    for period in data["periods"]:
        lines.append(f"\n{period['start']} to {period['end']}")
        if not period["rows"]:
            lines.append("No matching records.")
        if "total" in period:
            lines.append("Total — " + format_values(period["total"]))
        for row in period["rows"]:
            groups = " / ".join(str(row[key]) for key in data["group_by"])
            figures = format_values(row)
            lines.append(f"{groups} — {figures}" if groups else figures)
    return lines


def payout_lines(comparisons):
    lines = []
    for entry in comparisons:
        totals = entry["totals"]
        lines += [
            f"{entry['aggregator']} · {entry['month']}",
            f"Received: {rupees(totals['received_paise'])} · POS net sales: {rupees(totals['net_sales_paise'])}",
            f"Sales minus receipts: {rupees(totals['sales_minus_receipts_paise'])}",
            f"Settlement order value {rupees(totals['settlement_order_value_paise'])} − "
            f"deductions {rupees(totals['settlement_deductions_paise'])} = expected {rupees(totals['expected_paise'])}",
            f"Expected minus received: {rupees(totals['expected_minus_received_paise'])}",
        ]
        if totals["settlements_with_sales_outside_month"]:
            lines.append(f"{totals['settlements_with_sales_outside_month']} settlements include sales outside the month.")
        for row in entry.get("outlets", []):
            lines.append(f"{row['outlet']} — sales {rupees(row['net_sales_paise'])} · "
                         f"received {rupees(row['received_paise'])} · gap {rupees(row['sales_minus_receipts_paise'])}")
        lines.append("")
    lines.append("Date basis — POS sale date for sales and payout date for receipts.")
    return lines


def format_answer(answer):
    data, action = answer["result"], answer["action"]
    if action == "clarify":
        return data
    if action == "aggregate":
        lines = aggregate_lines(data)
    elif action == "compare_payouts":
        lines = payout_lines(data)
    elif action == "bank_balance":
        lines = [f"Main operating account closing balance on {row['txn_date']}: {rupees(row['balance_paise'])}"
                 for row in data]
    else:
        lines = [f"Projected cash after paying overdue bills at {data['as_of']}",
                 f"Bank closing balance {rupees(data['closing_balance_paise'])} − "
                 f"overdue invoices {rupees(data['overdue_paise'])} = {rupees(data['projected_balance_paise'])}.",
                 f"Covers {data['invoices']} invoices across {data['vendors']} vendors. "
                 "This scenario assumes no other cash movements."]
    lines.append("")
    source_names = []
    for source in answer["sources_used"]:
        if "row_span" in source:
            first, last = source["row_span"]
            span = str(first) if first == last else f"{first}–{last}"
            source_names.append(f"{source['sheet']} ({source['row_count']} matched; row span {span})")
        else:
            source_names.append(source["sheet"])
    lines.append("Sources — " + "; ".join(source_names))
    for note in answer["quality_notes"]:
        examples = ", ".join(str(example["row"]) for example in note["examples"])
        issue = note["kind"].replace("_", " ")
        lines.append(f"Data note — {note['sheet']}: {issue} in {note['count']} "
                     f"row{'s' if note['count'] != 1 else ''} "
                     f"(e.g. row{'s' if len(note['examples']) > 1 else ''} {examples}).")
        if note["kind"] == "invoice_after_snapshot":
            lines.append(note["examples"][0]["detail"])
    return "\n".join(lines)


class FinanceAssistant:
    def __init__(self, db_path, router, sessions, *, offline_router=None):
        self.db_path = db_path
        self.router = router
        self.sessions = sessions
        self.offline_router = offline_router

    def answer(self, chat_id, text):
        text = text.strip()
        if not text:
            return HELP
        if text in {"/start", "/help"}:
            return HELP
        if text in {"/online", "/offline", "/mode"}:
            if self.offline_router is None:
                return "Offline mode · local question rules. Online mode requires a model key on the bot host."
            if text != "/mode":
                self.sessions.set_offline(chat_id, text == "/offline")
            if self.sessions.prefers_offline(chat_id):
                return "Offline mode · local question rules. Send /online to switch back."
            return "Online mode · model with local fallback. Send /offline to use local rules only."
        if text == "/reset":
            self.sessions.clear(chat_id)
            return "Conversation context cleared. Ask a new finance question."
        if len(text) > 1000:
            return "Please send a finance question of 1,000 characters or fewer."
        previous, pending = self.sessions.get(chat_id)
        with closing(connect(self.db_path)) as db:
            as_of = workbook_coverage(db)["as_of"]
        try:
            router = self.router
            if self.offline_router is not None and self.sessions.prefers_offline(chat_id):
                router = self.offline_router
            query = router.parse(text, previous, pending, as_of)
            if query is None:
                return FALLBACK_HELP
            with closing(connect(self.db_path)) as db:
                query = apply_explicit_scope(query, text, pending, as_of, db, previous)
                answer = execute_query(db, query)
                overdue_vendors = None
                if query.action == "pay_overdue_scenario" and OVERDUE_VENDOR_SCENARIO.search(text):
                    overdue_vendors = execute_query(db, Query(action="aggregate", metrics=["vendor_overdue"],
                                                              group_by=["vendor"]))
        except QueryError as error:
            self.sessions.save(chat_id, previous, text)
            return str(error)
        if query.action == "clarify":
            self.sessions.save(chat_id, previous, text)
        else:
            self.sessions.save(chat_id, query)
        reply = format_answer(answer)
        if overdue_vendors:
            reply += "\n\nOverdue vendors\n" + format_answer(overdue_vendors)
        return reply
