"""Evaluate live Gemini intents against the workbook with Telegram traffic simulated."""

import argparse
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from assistant_service import ConversationStore, FinanceAssistant
from bot import DATABASE_ERROR_REPLY, DEFAULT_GEMINI_MODEL, handle_update
from evaluate import audit_display, audit_sources, compare_payouts_shape, expect, workbook_result
from evaluation_cases import make_cases
from finance import connect
from import_workbook import import_workbook
from providers import GeminiRouter, ServiceError, Telegram
from query_contract import Query
from query_engine import execute_query, workbook_coverage
from workbook_oracle import WorkbookOracle


DEFAULT_FALLBACK = "gemini-3.8-flash"
GOOGLE_KEY = re.compile(r"AIza[A-Za-z0-9_-]{35}|AQ\.[A-Za-z0-9_.-]{20,}")
TRANSIENT_HTTP = {500, 502, 503, 504}


def credential_candidates(key_file):
    candidates = []
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        if value := os.environ.get(name, "").strip():
            candidates.append(value)
    candidates.extend(GOOGLE_KEY.findall(os.environ.get("GEMINI_API_KEYS", "")))
    configured_file = key_file or os.environ.get("GEMINI_KEYS_FILE")
    if configured_file:
        candidates.extend(GOOGLE_KEY.findall(Path(configured_file).read_text(encoding="utf-8-sig")))
    return list(dict.fromkeys(candidates))


def fingerprint(key):
    return sha256(key.encode("utf-8")).hexdigest()


def rank_credentials(candidates, report_path):
    if report_path is None:
        return candidates
    report = json.loads(report_path.read_text(encoding="utf-8-sig"))
    selected = (report.get("selected") or {}).get("fingerprint")
    previously_generated = {row["fingerprint"] for row in report.get("results", [])
                            if row.get("generationStatus") == 200 and "fingerprint" in row}
    return sorted(candidates, key=lambda key: (fingerprint(key) != selected, fingerprint(key) not in previously_generated))


def metadata_status(key, model):
    request = Request(f"https://generativelanguage.googleapis.com/v1beta/models/{model}",
                      headers={"x-goog-api-key": key})
    try:
        with urlopen(request, timeout=12) as response:
            return response.status
    except HTTPError as error:
        status = error.code
        error.close()
        return status
    except (URLError, TimeoutError, OSError):
        raise ServiceError("Gemini connection") from None


def check_key_inventory(candidates, model, interval, report_path, *, probe=metadata_status):
    rows = []
    stop_reason = None
    for number, key in enumerate(candidates, 1):
        if number > 1:
            sleep(interval)
        try:
            status = probe(key, model)
        except ServiceError as error:
            stop_reason = str(error)
            break
        key_id = fingerprint(key)[:12]
        rows.append({"key_id": key_id, "http_status": status})
        print(f"{number}/{len(candidates)} {key_id}: HTTP {status}", flush=True)
        if status == 429:
            stop_reason = "Google rate-limited the metadata check."
            break
    accepted = sum(row["http_status"] == 200 for row in rows)
    write_report(report_path, {"method": "Gemini model metadata GET; generation quota unverified",
                              "model": model, "candidates": len(candidates), "checked": len(rows),
                              "accepted": accepted, "stop_reason": stop_reason, "results": rows})
    print(f"{accepted}/{len(rows)} checked credentials could read model metadata.", flush=True)
    if stop_reason:
        print(stop_reason, flush=True)
    return int(bool(stop_reason))


class CallBudget:
    def __init__(self, maximum, minimum_interval):
        self.maximum = maximum
        self.minimum_interval = minimum_interval
        self.calls = 0
        self.last_call = None

    def before_call(self):
        if self.calls >= self.maximum:
            raise RuntimeError("Configured live API call budget reached.")
        if self.last_call is not None:
            sleep(max(0, self.minimum_interval - (monotonic() - self.last_call)))
        self.last_call = monotonic()
        self.calls += 1


class TracedRouter:
    def __init__(self, router, budget):
        self.router = router
        self.budget = budget
        self.error = None
        self.query = None
        self.output = None
        self.elapsed_ms = None

    def parse(self, *args):
        self.budget.before_call()
        start = monotonic()
        try:
            self.query = self.router.parse(*args)
            return self.query
        except ServiceError as error:
            self.error = error
            raise
        finally:
            self.elapsed_ms = round((monotonic() - start) * 1000)


def select_credential(candidates, model, budget):
    """Replace credentials that fail authentication. Keep one key for the run."""
    probe = {"contents": [{"parts": [{"text": "Reply with OK."}]}],
             "generationConfig": {"maxOutputTokens": 32}}
    for index, key in enumerate(candidates, 1):
        try:
            router = GeminiRouter(key, model)
            for retry in range(3):
                budget.before_call()
                try:
                    response = router.generate(probe)
                    break
                except ServiceError as error:
                    if error.status not in TRANSIENT_HTTP | {None} or retry == 2 or budget.calls >= budget.maximum:
                        raise
                    sleep(4 * (retry + 1))
        except ServiceError as error:
            if error.status not in (400, 401, 403):
                raise
            print(f"Credential {index} ({fingerprint(key)[:12]}): HTTP {error.status}", flush=True)
            continue
        if isinstance(response, dict) and response.get("candidates"):
            print(f"Credential {index} ({fingerprint(key)[:12]}): Gemini generation succeeded.", flush=True)
            return key
    raise RuntimeError("No candidate credential could generate a Gemini response.")


def comparable_result(case, result):
    """Ignore ordering only where the question did not ask for a ranking."""
    action = case.intent["action"]
    if action == "aggregate" and isinstance(result, list):
        groups = case.intent.get("group_by", [])
        ordered = case.intent.get("sort_by") or case.intent.get("limit") or case.intent.get("ascending")
        if groups and not ordered:
            result = [block | {"rows": sorted(block["rows"], key=lambda row: tuple(row[key] for key in groups))}
                      for block in result]
        return sorted(result, key=lambda period: (period["start"], period["end"]))
    if action == "compare_payouts" and isinstance(result, list):
        return sorted(result, key=lambda row: (row["month"], row["aggregator"]))
    return result


def accepted_presentation(case, intent):
    """Allow an optional breakdown or extra verified figures without changing the scope."""
    if not intent or intent.get("action") != "aggregate" or case.intent["action"] != "aggregate":
        return case
    adjusted = dict(case.intent)
    if (case.area == "settlements"
            and case.intent.get("group_by") == ["aggregator"]
            and ("across both platforms" in case.question or case.name == "payout-future-dated")
            and not intent.get("group_by")):
        adjusted["group_by"] = []
    optional_metrics = {"demo-vendors": {"open_purchase_invoices"}, "multi-group-rank": {"net_sales"},
                        "catering-december-invoice": {"catering_outstanding"}}
    requested = set(case.intent["metrics"]) - optional_metrics.get(case.name, set())
    returned = intent.get("metrics", [])
    if requested <= set(returned):
        from workbook_oracle import SOURCE_FOR
        if len({SOURCE_FOR[metric][0] for metric in returned}) == 1:
            adjusted["metrics"] = returned
    if not adjusted.get("group_by") and not adjusted.get("limit") and intent.get("group_by") and not intent.get("limit"):
        adjusted["group_by"] = intent["group_by"]
    return replace(case, intent=adjusted) if adjusted != case.intent else case


def acceptable_boundary(case, reply, intent):
    if case.message in reply:
        return True
    alternatives = {
        "wrong-filter": {"entity", "unsupported"}, "wrong-group": {"entity", "unsupported"},
        "mixed-bases": {"combine"}, "bank-balance-outlet": {"entity", "unsupported"},
        "context-clarify": {"period"},
    }
    return bool(intent and intent.get("action") == "clarify"
                and intent.get("clarification") in alternatives.get(case.name, set()))


def run_case(case, chat, db, oracle, sessions, router, budget):
    replies, answers, executed = [], [], []
    traced = TracedRouter(router, budget)
    router.on_output = lambda output: setattr(traced, "output", output)

    def telegram_post(url, payload, **kwargs):
        expect(payload["chat_id"], chat, "Telegram conversation")
        replies.append(payload["text"])
        return {"ok": True, "result": {}}

    def observe(conn, query):
        executed.append(query.model_dump(mode="json"))
        answer = execute_query(conn, query)
        answers.append(answer)
        return answer

    update = {"message": {"chat": {"type": "private", "id": chat}, "text": case.question}}
    assistant = FinanceAssistant(db, traced, sessions)
    with patch("assistant_service.execute_query", side_effect=observe):
        handle_update(update, assistant, Telegram("offline-test", post=telegram_post))
    reply = "\n".join(replies)
    if reply == DATABASE_ERROR_REPLY:
        raise RuntimeError(f"SQLite failed during {case.name}. Check the database at {Path(db).resolve()}.")
    attempt = {"model": router.model, "reply": reply,
               "intent": traced.query.model_dump(mode="json") if traced.query else None,
               "effective_intent": executed[-1] if executed else None,
               "gemini_output": traced.output, "model_latency_ms": traced.elapsed_ms}
    stage = "provider"
    try:
        if traced.error:
            attempt["http_status"] = traced.error.status
            attempt["service"] = traced.error.service
            raise AssertionError(str(traced.error))
        if case.message:
            stage = "expected_reply"
            if not acceptable_boundary(case, reply, attempt["effective_intent"] or attempt["intent"]):
                raise AssertionError(f"Expected reply containing {case.message!r}")
        else:
            presentation = accepted_presentation(case, attempt["effective_intent"] or attempt["intent"])
            if presentation is not case:
                attempt["accepted_presentation"] = {
                    "group_by": presentation.intent.get("group_by", []),
                    "verified_metrics": presentation.intent["metrics"],
                }
            truth, sources = workbook_result(oracle, presentation)
            attempt["workbook_expected"] = truth
            stage = "query_execution"
            expect(len(answers), 1, "completed query count")
            answer = answers[0]
            attempt["sources_used"] = answer["sources_used"]
            attempt["quality_notes"] = answer["quality_notes"]
            result = answer["result"]
            if case.intent["action"] == "aggregate" and answer["action"] == "aggregate":
                result = result["periods"]
            if case.intent["action"] == "compare_payouts" and answer["action"] == "compare_payouts":
                result = compare_payouts_shape(result)
            attempt["actual_result"] = result
            stage = "workbook_comparison"
            expect(comparable_result(presentation, result), comparable_result(presentation, truth), "workbook calculation")
            stage = "provenance"
            audit_sources(oracle, sources, answer, reply)
            stage = "reply_rendering"
            audit_display(presentation, truth, reply)
    except (AssertionError, KeyError, TypeError, ValueError, IndexError) as error:
        attempt["error"] = str(error)
        attempt["failure_stage"] = stage
    attempt["passed"] = "error" not in attempt
    return attempt


def retry_transport(case, chat, db, oracle, sessions, router, budget):
    attempts = []
    for retry in range(3):
        attempt = run_case(case, chat, db, oracle, sessions, router, budget)
        attempts.append(attempt)
        transient = attempt.get("service") == "Gemini" and attempt.get("http_status") in TRANSIENT_HTTP | {None}
        if not transient or retry == 2 or budget.calls >= budget.maximum:
            break
        print(f"{case.name}: {attempt['error']}; retrying {router.model}.", flush=True)
        sleep(4 * (retry + 1))
    return attempts


def write_report(path, report):
    staged = path.with_suffix(".tmp")
    staged.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    staged.replace(path)


def apply_session_state(sessions, chat, state):
    query = Query.model_validate(state["query"]) if state.get("query") else None
    if query or state.get("pending"):
        sessions.save(str(chat), query, state.get("pending"))
    else:
        sessions.clear(str(chat))


def prepare_database(db_path, workbook_path, rebuild=False):
    path = db_path.resolve()
    if rebuild:
        import_workbook(workbook_path, path)
    with closing(connect(path)) as db:
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise sqlite3.DatabaseError("SQLite integrity check failed")
        if workbook_coverage(db) is None:
            raise sqlite3.DatabaseError("Workbook snapshot is missing")
        if not db.execute("SELECT 1 FROM sales LIMIT 1").fetchone():
            raise sqlite3.DatabaseError("Workbook sales are missing")
    return path


def frozen_settings(args):
    folder = Path(__file__).resolve().parent
    files = ("providers.py", "query_contract.py", "resolve_question.py", "query_catalog.py", "query_engine.py",
             "assistant_service.py", "evaluation_cases.py", "stress_cases.py", "evaluate_live.py",
             "workbook_oracle.py", "evaluate.py")
    return {"primary_model": args.model, "fallback_model": args.fallback,
            "source_hashes": {name: sha256((folder / name).read_bytes()).hexdigest() for name in files}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook", type=Path, nargs="?")
    parser.add_argument("--db", type=Path, default=Path(__file__).with_name("finance.sqlite3"))
    parser.add_argument("--rebuild-db", action="store_true", help="Reimport the workbook at the explicit database path")
    parser.add_argument("--key-file", type=Path)
    parser.add_argument("--key-id", help="Select one credential by its 12-character ID from an inventory report")
    parser.add_argument("--health-report", type=Path, help="Prefer a credential with prior generation success")
    parser.add_argument("--check-keys", action="store_true", help="Check authentication using model metadata only")
    parser.add_argument("--model", default=DEFAULT_GEMINI_MODEL)
    parser.add_argument("--fallback", default=DEFAULT_FALLBACK)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--failed-from", type=Path, help="Run only failed cases from an earlier report")
    selection.add_argument("--stress", action="store_true", help="Run the conversational and complex stress suite")
    parser.add_argument("--max-calls", type=int, default=20)
    parser.add_argument("--interval", type=float, default=7)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.max_calls <= 1000 or args.interval < 0:
        parser.error("Use a positive call budget and a nonnegative interval.")
    logging.disable(logging.WARNING)
    candidates = credential_candidates(args.key_file)
    if not candidates:
        parser.exit(2, "No Gemini credentials found in the environment or supplied key file.\n")
    print(f"Found {len(candidates)} unique credential candidate(s).", flush=True)
    candidates = rank_credentials(candidates, args.health_report)
    if args.key_id:
        candidates = [key for key in candidates if fingerprint(key)[:12] == args.key_id.lower()]
        if len(candidates) != 1:
            parser.error("The credential ID must select exactly one local key.")
    if args.check_keys:
        return check_key_inventory(candidates, args.model, args.interval, args.report)
    if not args.workbook:
        parser.error("Supply the workbook for generation tests.")
    try:
        args.db = prepare_database(args.db, args.workbook, args.rebuild_db)
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(2, f"Database preflight failed for {args.db.resolve()}: {error}\n"
                    "Rebuild it from the workbook with --rebuild-db before the live test.\n")
    print(f"SQLite snapshot ready: {args.db}", flush=True)
    cases = [case for case in make_cases() if not case.failure]
    if args.stress:
        from stress_cases import make_stress_cases
        cases = [replace(case, chat=str(chat)) for chat, case in make_stress_cases()]
    if args.failed_from:
        prior = json.loads(args.failed_from.read_text(encoding="utf-8-sig"))
        failures = {row["id"] for row in prior["cases"] if not row["passed"]}
        cases = [case for case in cases if case.name in failures]
        if len(cases) != len(failures):
            parser.error("The previous report contains failed cases outside the live suite.")
    settings = frozen_settings(args)
    settings["case_ids"] = [case.name for case in cases]
    report = {"method": "Live Gemini inference, Telegram update and delivery simulated", "settings": settings,
              "fixture_only_cases": 0 if args.stress else sum(bool(case.failure) for case in make_cases()),
              "eligible": len(cases), "cases": []}
    if args.report.exists():
        report = json.loads(args.report.read_text(encoding="utf-8"))
        if report.get("settings") not in (None, settings):
            parser.error("Model or benchmark files changed. Choose a fresh report to keep results comparable.")
        if len(report["cases"]) > len(cases) or any(
            saved["id"] != current.name for saved, current in zip(report["cases"], cases)
        ):
            parser.error("The report does not match this suite. Use a separate report for each suite.")
        report["eligible"] = len(cases)
    if len(report["cases"]) == len(cases):
        print("The report already contains all eligible scenarios.")
        return 0
    oracle = WorkbookOracle(args.workbook)
    budget = CallBudget(args.max_calls, args.interval)
    stop_reason = None
    report["run_phase"] = "checking_credential"
    report["stop_reason"] = None
    pending_attempt = report.pop("blocked_case", None)
    write_report(args.report, report)
    try:
        key = select_credential(candidates, args.model, budget)
        primary = GeminiRouter(key, args.model)
        stronger = GeminiRouter(key, args.fallback, timeout=20)
        report["run_phase"] = "evaluating"
        report["last_run_api_calls"] = budget.calls
        write_report(args.report, report)
        with TemporaryDirectory(prefix="finance-gemini-eval-") as scratch:
            sessions = ConversationStore(Path(scratch) / "conversations.sqlite3")
            chats = {}
            for index, case in enumerate(cases):
                chat = chats.setdefault(case.chat or case.name, index + 1000)
                if index < len(report["cases"]):
                    row = report["cases"][index]
                    expect(row["id"], case.name, "report case order")
                    apply_session_state(sessions, chat, row["session_after"])
                    continue
                before, pending = sessions.get(str(chat))
                initial_state = {"query": before.model_dump(mode="json") if before else None, "pending": pending}
                attempts = retry_transport(case, chat, args.db, oracle, sessions, primary, budget)
                first = attempts[-1]
                if pending_attempt and pending_attempt["id"] == case.name:
                    attempts = pending_attempt.get("attempts", [pending_attempt.get("attempt")]) + attempts
                    attempts = [attempt for attempt in attempts if attempt is not None]
                    pending_attempt = None
                if first.get("service") == "Gemini":
                    report["blocked_case"] = {"id": case.name, "question": case.question, "attempts": attempts}
                    raise RuntimeError(first["error"])
                model_failed = not first["passed"] and first.get("service") in (None, "Gemini structured output")
                if model_failed and args.fallback and budget.calls < budget.maximum:
                    apply_session_state(sessions, chat, initial_state)
                    retry = run_case(case, chat, args.db, oracle, sessions, stronger, budget)
                    attempts.append(retry)
                    if retry.get("http_status") == 429:
                        stop_reason = "The stronger Gemini model returned HTTP 429."
                after, pending = sessions.get(str(chat))
                report["cases"].append({"id": case.name, "question": case.question, "expected_intent": case.intent,
                                        "attempts": attempts, "passed": any(a["passed"] for a in attempts),
                                        "session_after": {"query": after.model_dump(mode="json") if after else None,
                                                          "pending": pending}})
                report["last_run_api_calls"] = budget.calls
                write_report(args.report, report)
                print(f"{index + 1}/{len(cases)} {case.name} {'PASS' if report['cases'][-1]['passed'] else 'FAIL'}",
                      flush=True)
                if stop_reason:
                    break
    except (RuntimeError, ServiceError) as error:
        stop_reason = str(error)
    except KeyboardInterrupt:
        stop_reason = "Live evaluation interrupted. Use the same report to resume."
    report["last_run_api_calls"] = budget.calls
    report["stop_reason"] = stop_reason
    if pending_attempt and "blocked_case" not in report:
        report["blocked_case"] = pending_attempt
    report["run_phase"] = "complete" if len(report["cases"]) == len(cases) else "stopped"
    write_report(args.report, report)
    print(f"{sum(case['passed'] for case in report['cases'])}/{len(report['cases'])} evaluated cases passed.", flush=True)
    if stop_reason:
        print(stop_reason, flush=True)
    return int(len(report["cases"]) != len(cases) or not all(case["passed"] for case in report["cases"]))


if __name__ == "__main__":
    raise SystemExit(main())
