"""Run the provider-to-answer path with recorded-shape mock responses."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from assistant_service import ConversationStore, FinanceAssistant
from bot import handle_update, message_parts, poll
from evaluate_live import accepted_presentation, comparable_result
from evaluation_cases import make_cases
from fallback_router import FallbackRouter
from providers import GeminiRouter, GrokRouter, ServiceError, Telegram


def response(query):
    return {"status": "completed", "output": [{"type": "message",
            "content": [{"type": "output_text", "text": json.dumps(query)}]}]}


class AssistantServiceTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.sessions = ConversationStore(Path(scratch.name) / "conversations.sqlite3")
        self.received = []
        self.db_path = os.environ.get("FINANCE_DB") or Path(__file__).with_name("finance.sqlite3")

    def assistant(self, *replies):
        sequence = iter(replies)

        def transport(url, payload, **kwargs):
            self.assertEqual(url, "https://api.x.ai/v1/responses")
            self.assertFalse(payload["store"])
            self.assertEqual(payload["text"]["format"]["type"], "json_schema")
            self.received.append(json.loads(payload["input"][1]["content"]))
            return response(next(sequence))

        return FinanceAssistant(self.db_path, GrokRouter("test", "model", post=transport), self.sessions)

    def test_payout_follow_up_and_chat_isolation(self):
        payout = {"action": "compare_payouts", "aggregators": ["Zomato"],
                  "periods": [{"start": "2026-10-01", "end": "2026-10-31"}]}
        app = self.assistant(payout, {**payout, "group_by": ["outlet"]}, payout)
        self.assertIn("₹23,00,066.65", app.answer("A", "Does Zomato match sales in October?"))
        self.assertIn("Whitefield", app.answer("A", "Break it down by outlet"))
        self.assertEqual(self.received[1]["previous_query"]["aggregators"], ["Zomato"])
        app.answer("B", "October Zomato")
        self.assertIsNone(self.received[2]["previous_query"])

    def test_clarification_preserves_pending_question(self):
        app = self.assistant({"action": "clarify", "clarification": "period"},
                             {"action": "aggregate", "metrics": ["net_sales"],
                              "periods": [{"start": "2026-11-01", "end": "2026-11-30"}]})
        self.assertIn("Which date range", app.answer("A", "How much did we sell?"))
        self.assertIn("₹1,45,88,351.00", app.answer("A", "November"))
        self.assertEqual(self.received[1]["pending_question"], "How much did we sell?")

    def test_invalid_model_fields_raise_service_error(self):
        app = self.assistant({"action": "aggregate", "metrics": ["net_sales"], "sql": "SELECT 1"})
        with self.assertRaises(ServiceError):
            app.answer("A", "How much did we sell?")
        self.assertEqual(self.sessions.get("A"), (None, None))

    def test_gemini_quota_fallback_answers_assignment_prompts_in_telegram(self):
        replies = []

        def quota(*args, **kwargs):
            raise ServiceError("Gemini", 429)

        def transport(url, payload, **kwargs):
            self.assertTrue(url.endswith("/sendMessage"))
            replies.append(payload["text"])
            return {"ok": True, "result": {}}

        telegram = Telegram("test", post=transport)
        app = FinanceAssistant(self.db_path, FallbackRouter(GeminiRouter("test", "test", post=quota)), self.sessions)
        for question, expected in (
            ("How much did Zomato pay us in October, and does it match our sales?",
             ("₹23,00,066.65", "₹28,83,611.00", "Aggregator payouts", "Data note")),
            ("Which vendors haven't we paid, and how much do we owe them?",
             ("₹42,11,215.50", "Purchase invoices", "Data note")),
            ("Which outlet did best last month?", ("Koramangala", "₹24,01,319.00", "Daily sales")),
        ):
            with self.subTest(question=question):
                replies.clear()
                with self.assertLogs("fallback_router", level="WARNING") as logs:
                    handle_update({"message": {"chat": {"type": "private", "id": 123},
                                               "text": question}}, app, telegram)
                self.assertIn("HTTP 429", logs.output[0])
                reply = "\n".join(replies)
                for fragment in expected:
                    self.assertIn(fragment, reply)

    def test_keyless_fallback_preserves_payout_context_and_rejects_unsupported_scope(self):
        app = FinanceAssistant(self.db_path, FallbackRouter(), self.sessions)
        self.assertIn("Which date range", app.answer("A", "How much did Zomato pay us, and does it match our sales?"))
        self.assertIn("₹23,00,066.65", app.answer("A", "October"))
        breakdown = app.answer("A", "Break it down by outlet")
        self.assertIn("Whitefield", breakdown)
        self.assertIn("₹1,28,473.27", breakdown)
        self.assertIn("Swiggy · 2026-10", app.answer("A", "What about Swiggy?"))
        for chat, question in (("B", "What about Swiggy?"),
                               ("A", "Which outlet did best last month after subtracting rent?")):
            self.assertIn("couldn't interpret", app.answer(chat, question))

    def test_fallback_preserves_a_successful_provider_result(self):
        requested = {"action": "aggregate", "metrics": ["gross_sales"], "group_by": ["outlet"]}
        app = self.assistant(requested)
        app.router = FallbackRouter(app.router)
        answer = app.answer("A", "Which outlet did best last month?")
        self.assertIn("Gross sales:", answer)
        self.assertEqual(len(self.received), 1)

    def test_mode_commands_are_per_chat_and_keep_online_as_the_default(self):
        intent = {"action": "aggregate", "metrics": ["gross_sales"], "group_by": ["outlet"]}
        app = self.assistant(intent, intent)
        app.router = FallbackRouter(app.router)
        app.offline_router = FallbackRouter()
        question = "Which outlet did best last month?"
        self.assertIn("Online mode", app.answer("A", "/mode"))
        self.assertIn("Offline mode", app.answer("A", "/offline"))
        self.assertIn("Net sales:", app.answer("A", question))
        self.assertEqual(self.received, [])
        self.assertIn("Gross sales:", app.answer("B", question))
        self.assertIn("Online mode", app.answer("A", "/online"))
        self.assertIn("Gross sales:", app.answer("A", question))
        self.assertEqual(len(self.received), 2)

    def test_offline_only_host_explains_why_online_is_unavailable(self):
        app = FinanceAssistant(self.db_path, FallbackRouter(), self.sessions)
        self.assertIn("requires a model key", app.answer("A", "/online"))

    def test_telegram_update_reaches_database_and_returns_reply(self):
        calls = []
        def telegram_transport(url, body, **kwargs):
            calls.append((url, body))
            return {"ok": True, "result": {}}
        telegram = Telegram("test", post=telegram_transport)
        app = self.assistant({"action": "pay_overdue_scenario"})
        update = {"update_id": 5, "message": {"chat": {"type": "private", "id": 123},
                  "text": "What if we pay all overdue vendors?"}}
        handle_update(update, app, telegram)
        self.assertEqual(calls[0][0], "https://api.telegram.org/bottest/sendMessage")
        self.assertIn("₹1,73,04,949.25", calls[0][1]["text"])
        self.assertIn("Purchase invoices", calls[0][1]["text"])
        self.assertEqual(calls[0][1]["chat_id"], 123)

    def test_long_telegram_message_chunks(self):
        full_text = "\n".join(f"line {i} with ₹1.00" for i in range(500))
        chunks = list(message_parts(full_text))
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 1900 for chunk in chunks))
        self.assertEqual("\n".join(chunks), full_text)

    def test_month_range_preserves_the_middle_month_and_checks_workbook_bounds(self):
        intent = {"action": "aggregate", "metrics": ["net_sales"],
                  "periods": [{"start": "2026-09-01", "end": "2026-11-30"}]}
        app = self.assistant(intent, intent)
        answer = app.answer("A", "Show net sales from September through November")
        self.assertIn("2026-09-01 to 2026-11-30", answer)
        self.assertIn("₹4,55,42,119.00", answer)
        self.assertIn("The workbook covers 2026-09-01 to 2026-11-30",
                      app.answer("B", "Show net sales from September to January"))

    def test_two_dates_joined_by_and_do_not_form_an_interval(self):
        app = self.assistant({"action": "aggregate", "metrics": ["net_sales"]})
        answer = app.answer("A", "Show net sales on 2026-09-01 and 2026-09-03")
        self.assertIn("₹5,07,973.00", answer)
        self.assertIn("₹5,45,701.00", answer)
        self.assertEqual(len(self.sessions.get("A")[0].periods), 2)

    def test_outlet_and_category_exclusions(self):
        sales = {"action": "aggregate", "metrics": ["net_sales"], "outlets": ["Whitefield"]}
        debits = {"action": "aggregate", "metrics": ["bank_debits"], "categories": ["rent"]}
        app = self.assistant(sales, debits, sales)
        self.assertIn("₹1,40,45,518.00",
                      app.answer("A", "October net sales for all outlets except White Field"))
        answer = app.answer("B", "October rent and salaries, but exclude salaries")
        self.assertIn("₹18,45,000.00", answer)
        self.assertNotIn("salary —", answer)
        self.assertIn("couldn't resolve what to exclude",
                      app.answer("C", "October net sales for all outlets except Right Field"))

    def test_catering_preserves_gross_sales_and_outlet_grouping(self):
        intent = {"action": "aggregate", "metrics": ["gross_sales"], "group_by": ["outlet"],
                  "channels": ["Catering"]}
        app = self.assistant(intent, {**intent, "metrics": ["net_sales"], "group_by": []})
        for chat in ("A", "B"):
            answer = app.answer(chat, "Show October gross catering sales by outlet")
            self.assertIn("Gross sales: ₹11,95,600.00", answer)
            self.assertIn("Whitefield — Gross sales: ₹2,47,000.00", answer)

    def test_overdue_compound_question_names_vendors_and_projects_cash(self):
        app = self.assistant({"action": "aggregate", "metrics": ["vendor_overdue"], "group_by": ["vendor"]})
        answer = app.answer("A", "Which vendors are overdue, and what happens to cash if we pay them all this week?")
        self.assertIn("₹1,73,04,949.25", answer)
        self.assertIn("Overdue vendors", answer)
        self.assertIn("Amma Meat Suppliers Pvt Ltd", answer)
        self.assertIn("Vendor overdue: ₹18,60,082.70", answer)

    def test_poll_resumes_a_reply_after_a_confirmed_failed_chunk(self):
        attempts, offsets = [], []
        update = {"update_id": 40, "message": {"chat": {"type": "private", "id": 1},
                                               "text": "Which vendors haven't we paid?"}}

        def transport(url, payload, **kwargs):
            method = url.rsplit("/", 1)[-1]
            if method == "getMe":
                return {"ok": True, "result": {}}
            if method == "getUpdates":
                offsets.append(payload.get("offset"))
                if len(offsets) == 3:
                    raise KeyboardInterrupt
                return {"ok": True, "result": [update]}
            attempts.append(payload["text"])
            return {"ok": False, "error_code": 503} if len(attempts) == 2 else {"ok": True, "result": {}}

        app = self.assistant({"action": "aggregate", "metrics": ["vendor_outstanding"], "group_by": ["vendor"]})
        with patch("bot.time.sleep"), self.assertRaises(KeyboardInterrupt):
            poll(app, Telegram("test", post=transport))
        self.assertEqual(len(self.received), 1)
        self.assertEqual(offsets, [None, None, 41])
        self.assertEqual(attempts[1], attempts[2])
        self.assertNotIn(attempts[0], attempts[1:])

    def test_poll_skips_a_chat_that_blocked_the_bot(self):
        replies = []
        offsets = []

        def transport(url, payload, **kwargs):
            method = url.rsplit("/", 1)[-1]
            if method == "getMe":
                return {"ok": True, "result": {"username": "test_bot"}}
            if method == "getUpdates":
                offsets.append(payload.get("offset"))
                if len(offsets) > 1:
                    raise KeyboardInterrupt
                return {"ok": True, "result": [
                    {"update_id": number, "message": {"chat": {"type": "private", "id": number}, "text": "/help"}}
                    for number in (40, 41)
                ]}
            replies.append(payload["chat_id"])
            if payload["chat_id"] == 40:
                return {"ok": False, "error_code": 403}
            return {"ok": True, "result": {}}

        with self.assertRaises(KeyboardInterrupt):
            poll(self.assistant(), Telegram("test", post=transport))
        self.assertEqual(replies, [40, 41])
        self.assertEqual(offsets, [None, 42])

    def test_nontext_and_group_updates_do_not_call_grok(self):
        replies = []
        def transport(url, payload, **kwargs):
            replies.append(payload)
            return {"ok": True, "result": {}}
        telegram = Telegram("test", post=transport)
        app = self.assistant()
        handle_update({"message": {"chat": {"type": "group", "id": 11}, "text": "/start"}}, app, telegram)
        handle_update({"message": {"chat": {"type": "private", "id": 12}, "voice": {}}}, app, telegram)
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0]["chat_id"], 12)
        self.assertIn("Please type a question", replies[0]["text"])

    def test_telegram_rejects_an_invalid_api_envelope(self):
        client = Telegram("test", post=lambda *args, **kwargs: {"ok": True})
        with self.assertRaises(ServiceError):
            client.call("getMe", {})

    def test_live_audit_respects_requested_ranking_only(self):
        cases = {case.name: case for case in make_cases()}
        rows = [{"outlet": "Whitefield", "net_sales": 100}, {"outlet": "Indiranagar", "net_sales": 50}]
        period = {"start": "2026-11-01", "end": "2026-11-30"}
        first = [period | {"rows": rows}]
        reversed_rows = [period | {"rows": rows[::-1]}]
        wrong_amount = [period | {"rows": [rows[0], rows[1] | {"net_sales": 51}]}]
        unranked = cases["net_sales-3"]
        ranked = cases["top-outlet-relative"]
        self.assertEqual(comparable_result(unranked, first), comparable_result(unranked, reversed_rows))
        self.assertNotEqual(comparable_result(unranked, first), comparable_result(unranked, wrong_amount))
        self.assertNotEqual(comparable_result(ranked, first), comparable_result(ranked, reversed_rows))

    def test_live_audit_accepts_combined_total_only_when_split_is_optional(self):
        cases = {case.name: case for case in make_cases()}
        combined = {"action": "aggregate", "metrics": ["settlement_order_value"], "group_by": []}
        flexible = cases["settlement_order_value-3"]
        explicit = cases["paid-settlement-received"]
        self.assertEqual(accepted_presentation(flexible, combined).intent["group_by"], [])
        self.assertIs(accepted_presentation(explicit, combined), explicit)

    def test_gemini_structured_output_reaches_telegram(self):
        def gemini_transport(url, payload, **kwargs):
            self.assertTrue(url.endswith("/gemini-3.5-flash-lite:generateContent"))
            self.assertEqual(kwargs["headers"], {"x-goog-api-key": "test"})
            self.assertEqual(payload["generationConfig"]["responseMimeType"], "application/json")
            self.assertIn("metrics", payload["generationConfig"]["responseJsonSchema"]["properties"])
            context = json.loads(payload["contents"][0]["parts"][0]["text"])
            self.assertEqual(context["question"], "What's the bank closing balance?")
            mock_json = json.dumps({"action": "bank_balance"})
            return {"candidates": [{"finishReason": "STOP", "content": {"parts": [
                {"thought": True, "text": "Internal analysis"},
                {"text": mock_json},
            ]}}]}

        app = FinanceAssistant(self.db_path, GeminiRouter("test", "gemini-3.5-flash-lite", post=gemini_transport),
                               self.sessions)
        sent = []

        def telegram_transport(url, payload, **kwargs):
            sent.append(payload["text"])
            return {"ok": True, "result": {}}

        handle_update({"message": {"chat": {"type": "private", "id": 12}, "text": "What's the bank closing balance?"}},
                      app, Telegram("test", post=telegram_transport))
        self.assertIn("₹1,91,65,031.95", sent[0])
        self.assertIn("Bank statement", sent[0])

    def test_python_overrides_guess_when_month_and_outlet_are_explicit(self):
        app = self.assistant({"action": "aggregate", "metrics": ["net_sales"], "outlets": ["Indiranagar"],
                              "periods": [{"start": "2026-10-01", "end": "2026-10-31"}]})
        answer = app.answer("A", "Net sales at Whitefield last month?")
        self.assertIn("2026-11-01 to 2026-11-30", answer)
        self.assertIn("₹21,12,122.00", answer)

    def test_gemini_comparison_uses_builtin_sort(self):
        def post(*args, **kwargs):
            intent = {"action": "compare_payouts", "sort_by": "payout_short"}
            return {"candidates": [{"finishReason": "STOP", "content": {"parts": [
                {"text": json.dumps(intent)},
            ]}}]}
        router = GeminiRouter("test", "test", post=post)
        result = router.parse("Which outlet had the biggest gap?", None, None, "2026-11-30")
        self.assertIsNone(result.sort_by)
        self.assertEqual(result.action, "compare_payouts")


if __name__ == "__main__":
    unittest.main()
