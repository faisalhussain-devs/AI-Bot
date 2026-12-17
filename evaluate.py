"""Replay offline Telegram conversations and verify the answers against the source workbook."""

import argparse
from collections import Counter
from contextlib import closing
from hashlib import sha256
import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from assistant_service import ConversationStore, FinanceAssistant
from bot import handle_update
from evaluation_cases import make_cases
from finance import connect
from providers import GrokRouter, ServiceError, Telegram
from query_catalog import CATALOG
from query_contract import Query
from query_engine import execute_query
from workbook_oracle import WorkbookOracle


def expect(actual, expected, label):
    if actual != expected:
        raise AssertionError(f"{label}: expected {expected!r}, got {actual!r}")


def indian_money(value):
    sign = "-" if value < 0 else ""
    rupees, paise = divmod(abs(value), 100)
    digits = str(rupees)
    if len(digits) > 3:
        head, rest = digits[:-3], [digits[-3:]]
        while head:
            rest.append(head[-2:])
            head = head[:-2]
        digits = ",".join(reversed(rest))
    return f"{sign}₹{digits}.{paise:02d}"


def compare_payouts_shape(results):
    clean = []
    for row in results:
        record = {key: row[key] for key in ("month", "aggregator", "totals")}
        if "outlets" in row:
            record["outlets"] = [{key: value for key, value in outlet.items() if key != "outlet_code"}
                                 for outlet in row["outlets"]]
        clean.append(record)
    return clean


def workbook_result(oracle, case):
    action, query = case.intent["action"], case.intent
    if action == "aggregate":
        return oracle.aggregate(query, case.filters)
    if action == "compare_payouts":
        return oracle.payout_comparison(query, case.filters)
    if action == "bank_balance":
        return oracle.closing_balances(query)
    if action == "pay_overdue_scenario":
        return oracle.overdue_scenario(query)
    raise AssertionError(f"No workbook oracle for {action}")


def audit_sources(oracle, sources, actual, reply):
    reported = {item["sheet"]: item for item in actual["sources_used"]}
    for sheet, rows in sources.items():
        expect(reported[sheet]["row_count"], len(rows), f"{sheet} provenance record count")
        expect(reported[sheet].get("row_span"), [min(rows), max(rows)] if rows else None,
               f"{sheet} provenance span")
        if sheet not in reply:
            raise AssertionError(f"The Telegram reply omitted source {sheet}")
    expected = oracle.quality(sources)
    issues = {(item["sheet"], item["kind"]): item for item in actual["quality_notes"]}
    expect(set(issues), set(expected), "data-quality issue kinds")
    for key, rows in expected.items():
        note = issues[key]
        expect(note["count"], len(rows), f"{key} issue count")
        expect([item["row"] for item in note["examples"]], sorted(rows)[:3], f"{key} example rows")
        if key[1].replace("_", " ") not in reply:
            raise AssertionError(f"The Telegram reply omitted data-quality note {key}")
    if ("Catering invoices", "invoice_after_snapshot") in issues and "dated after the snapshot" not in reply:
        raise AssertionError("The Telegram reply omitted the catering snapshot caveat")


def audit_display(case, truth, reply):
    action = case.intent["action"]
    amounts = []
    proof_dates = []
    if action == "aggregate":
        count_metrics = {"sales_orders", "purchase_invoices", "open_purchase_invoices"}
        for block in truth:
            proof_dates.extend((block["start"], block["end"]))
            rows = block["rows"]
            if not rows and "No matching records" not in reply:
                raise AssertionError("An empty result should say that no matching workbook rows were found")
            for row in rows:
                amounts.extend(indian_money(row[metric]) if metric not in count_metrics else str(row[metric])
                               for metric in case.intent["metrics"])
                for dimension in case.intent.get("group_by", []):
                    if str(row[dimension]) not in reply:
                        raise AssertionError(f"Missing group label in Telegram reply: {row[dimension]!r}")
            if "total" in block:
                amounts.extend(indian_money(amount) for metric, amount in block["total"].items() if metric not in count_metrics)
    elif action == "compare_payouts":
        for entry in truth:
            proof_dates.append(entry["month"])
            amounts.extend(indian_money(entry["totals"][key]) for key in (
                "net_sales_paise", "received_paise", "sales_minus_receipts_paise", "expected_paise",
                "expected_minus_received_paise", "settlement_deductions_paise", "settlement_order_value_paise"))
            for row in entry.get("outlets", []):
                if row["outlet"] not in reply:
                    raise AssertionError(f"Missing outlet in the Telegram reply: {row['outlet']}")
                amounts.append(indian_money(row["sales_minus_receipts_paise"]))
    elif action == "bank_balance":
        for row in truth:
            proof_dates.append(row["txn_date"])
            amounts.append(indian_money(row["balance_paise"]))
    else:
        proof_dates.append(truth["as_of"])
        amounts.extend(indian_money(truth[key]) for key in ("closing_balance_paise", "overdue_paise", "projected_balance_paise"))
    for token in set(amounts + proof_dates):
        if token not in reply:
            raise AssertionError(f"The Telegram reply omitted a verified figure or date: {token}")


def run_evaluation(workbook_path, db_path):
    oracle = WorkbookOracle(workbook_path)
    cases = make_cases()
    expect(len({case.name for case in cases}), len(cases), "unique case names")
    expect(len({case.question for case in cases}), len(cases), "unique natural-language prompts")
    metrics_found = {metric for case in cases if not case.message for metric in case.intent.get("metrics", [])}
    expect(metrics_found, set(CATALOG), "deterministic metric coverage")

    results = []
    with TemporaryDirectory(prefix="finance-eval-") as scratch:
        sessions = ConversationStore(Path(scratch) / "conversation.sqlite3")
        chat_ids = {}
        for index, case in enumerate(cases, start=1):
            messages, routed, answers = [], [], []
            chat = chat_ids.setdefault(case.chat or case.name, 1000 + index)

            def fake_grok(url, payload, **kwargs):
                expect(url, "https://api.x.ai/v1/responses", "provider endpoint")
                expect(kwargs["headers"]["Authorization"], "Bearer offline-grok-key", "fake credential")
                expect(payload["text"]["format"]["type"], "json_schema", "structured output format")
                context = json.loads(payload["input"][1]["content"])
                expect(context["question"], case.question, "prompt delivered to model adapter")
                expect(context["reporting_date"], "2026-12-01", "relative-date reference sent to Grok")
                expect(context["pending_question"], case.pending, "previous clarification")
                previous = context["previous_query"]
                if case.previous is None:
                    expect(previous, None, "chat isolation")
                else:
                    expect(previous, Query.model_validate(case.previous).model_dump(mode="json"), "follow-up context")
                routed.append(context)
                if case.failure == "quota":
                    raise ServiceError("Grok", 429)
                if case.failure == "incomplete":
                    return {"status": "incomplete", "output": []}
                text = "{" if case.failure == "malformed" else json.dumps(case.intent)
                return {"status": "completed", "output": [{"type": "message",
                        "content": [{"type": "output_text", "text": text}]}]}

            def fake_telegram(url, payload, **kwargs):
                expect(url, "https://api.telegram.org/botoffline-telegram-token/sendMessage", "Telegram endpoint")
                expect(payload["chat_id"], chat, "reply chat")
                if len(payload["text"]) > 1900:
                    raise AssertionError("Telegram message chunk exceeded configured length")
                messages.append(payload["text"])
                return {"ok": True, "result": {"message_id": len(messages)}}

            assistant = FinanceAssistant(db_path, GrokRouter("offline-grok-key", "simulated", post=fake_grok), sessions)
            telegram = Telegram("offline-telegram-token", post=fake_telegram)
            update = {"update_id": index, "message": {"chat": {"type": "private", "id": chat}, "text": case.question}}

            def observe(db, query):
                result = execute_query(db, query)
                answers.append(result)
                return result

            error = None
            truth = None
            try:
                with patch("assistant_service.execute_query", side_effect=observe):
                    handle_update(update, assistant, telegram)
                reply = "\n".join(messages)
                if not reply:
                    raise AssertionError("Telegram sent no reply")
                expect(len(routed), 0 if case.question.startswith("/") else 1, "Grok request count")
                if case.message:
                    if case.message not in reply:
                        raise AssertionError(f"Missing expected reply fragment {case.message!r}")
                    if case.failure:
                        expect(answers, [], "rejected provider responses reached SQL")
                else:
                    expect(len(answers), 1, "completed query count")
                    truth, sources = workbook_result(oracle, case)
                    actual = answers[0]
                    result = actual["result"]
                    if case.intent["action"] == "aggregate":
                        result = result["periods"]
                    elif case.intent["action"] == "compare_payouts":
                        result = compare_payouts_shape(result)
                    expect(result, truth, "workbook calculation")
                    audit_sources(oracle, sources, actual, reply)
                    audit_display(case, truth, reply)
            except (AssertionError, KeyError, ValueError, TypeError, IndexError) as exc:
                error = str(exc)
            results.append({"id": case.name, "area": case.area, "question": case.question, "simulated_intent": case.intent,
                            "provider_fixture_error": case.failure, "passed": error is None, "error": error,
                            "reply": "\n".join(messages), "workbook_expected": truth,
                            "sources_used": answers[0]["sources_used"] if answers else [],
                            "quality_notes": answers[0]["quality_notes"] if answers else []})
    return {
        "method": "Offline Telegram update and Grok response fixtures, with independent calculations from the original workbook.",
        "total": len(results), "passed": sum(case["passed"] for case in results),
        "checked_metrics": sorted(metrics_found),
        "areas": dict(Counter(result["area"] for result in results)), "cases": results,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook", type=Path)
    parser.add_argument("--db", type=Path, default=Path(__file__).with_name("finance.sqlite3"))
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    logging.disable(logging.WARNING)
    with closing(connect(args.db)) as db:
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            parser.exit(1, "Finance database integrity check failed.\n")
    before = sha256(args.db.read_bytes()).hexdigest()
    report = run_evaluation(args.workbook, args.db)
    if sha256(args.db.read_bytes()).hexdigest() != before:
        parser.exit(1, "The finance snapshot changed during evaluation.\n")
    if args.report:
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{report['passed']}/{report['total']} scenarios passed across {len(report['checked_metrics'])} metrics.")
    print(", ".join(f"{name} ({count})" for name, count in report["areas"].items()))
    for case in report["cases"]:
        if not case["passed"]:
            print(f"FAIL {case['id']}: {case['error'][:750]}")
    return int(report["passed"] != report["total"])


if __name__ == "__main__":
    raise SystemExit(main())
