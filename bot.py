"""Run the restaurant finance assistant on Telegram or from the terminal."""

import argparse
from collections import deque
from contextlib import closing
import logging
import os
from pathlib import Path
import sqlite3
import sys
import time
from textwrap import wrap

from assistant_service import ConversationStore, FinanceAssistant, format_answer
from fallback_router import FallbackRouter
from finance import connect
from providers import GeminiRouter, GrokRouter, ServiceError, Telegram
from query_contract import Query
from query_engine import QueryError, execute_query, workbook_coverage


DEFAULT_MODEL = "grok-4.20-0309-non-reasoning"
DEFAULT_GEMINI_MODEL = "gemini-3.1-flash-lite"
DATABASE_ERROR_REPLY = "I couldn't read the workbook snapshot. Please try again."
LOGGER = logging.getLogger(__name__)


def message_parts(text, limit=1900):
    pending = []
    length = 0
    for line in text.split("\n"):
        fragments = wrap(line, limit, replace_whitespace=False, drop_whitespace=False) if len(line) > limit else [line]
        for fragment in fragments:
            if pending and length + len(fragment) + 1 > limit:
                yield "\n".join(pending)
                pending, length = [], 0
            pending.append(fragment)
            length += len(fragment) + 1
    if pending:
        yield "\n".join(pending)


def reply_parts(update, assistant):
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    if chat.get("type") != "private":
        return
    if isinstance(message.get("text"), str):
        try:
            answer = assistant.answer(str(chat["id"]), message["text"])
        except ServiceError as error:
            LOGGER.warning("%s", error)
            answer = "The question parser is temporarily unavailable. Please try again."
        except sqlite3.Error:
            LOGGER.error("SQLite failed while answering a Telegram message.")
            answer = DATABASE_ERROR_REPLY
    else:
        answer = "Please type a question about the restaurant workbook."
    for part in message_parts(answer):
        yield {"chat_id": chat["id"], "text": part}


def handle_update(update, assistant, telegram):
    for part in reply_parts(update, assistant):
        telegram.call("sendMessage", part)


def poll(assistant, telegram):
    bot = telegram.call("getMe", {})
    LOGGER.info("Polling for @%s", bot.get("username", "finance bot"))
    offset = None
    pending_id, pending_parts = None, deque()
    while True:
        request = {"timeout": 25, "limit": 10, "allowed_updates": ["message"]}
        if offset is not None:
            request["offset"] = offset
        try:
            updates = telegram.call("getUpdates", request, timeout=35)
            for update in updates:
                try:
                    if update["update_id"] != pending_id:
                        pending_parts = deque(reply_parts(update, assistant))
                        pending_id = update["update_id"]
                    while pending_parts:
                        telegram.call("sendMessage", pending_parts[0])
                        pending_parts.popleft()
                except ServiceError as error:
                    if error.status != 403:
                        raise
                    LOGGER.warning("Unable to reply to a Telegram chat; continuing with other updates.")
                offset = update["update_id"] + 1
                pending_id, pending_parts = None, deque()
        except ServiceError as error:
            if error.status in (401, 403, 404, 409):
                raise
            LOGGER.warning("%s; retrying Telegram in 10 seconds", error)
            time.sleep(10)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    root = Path(__file__).resolve().parent
    parser.add_argument("--db", default=os.environ.get("FINANCE_DB", root / "finance.sqlite3"), type=Path)
    parser.add_argument("--state", default=os.environ.get("FINANCE_STATE_DB", root / "conversation.sqlite3"), type=Path)
    parser.add_argument("--offline", action="store_true", help="Use local question rules without a model API key")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--intent", type=Path, help="Run a structured JSON query without calling a model")
    modes.add_argument("--question", help="Interpret one terminal question without Telegram")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        with closing(connect(args.db)) as db:
            workbook_coverage(db)
            if args.intent is not None:
                query = Query.model_validate_json(args.intent.read_text(encoding="utf-8-sig"))
                print(format_answer(execute_query(db, query)))
                return
        gemini_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        xai_key = os.environ.get("XAI_API_KEY")
        token = os.environ.get("TELEGRAM_BOT_TOKEN")
        if args.question is None and not token:
            parser.exit(2, "Set TELEGRAM_BOT_TOKEN in the environment to run Telegram.\n")
        if args.state.resolve() == args.db.resolve():
            parser.exit(2, "Use separate paths for the finance snapshot and conversation state.\n")
        primary = None
        if not args.offline and gemini_key:
            primary = GeminiRouter(gemini_key, os.environ.get("GEMINI_MODEL", DEFAULT_GEMINI_MODEL))
        elif not args.offline and xai_key:
            primary = GrokRouter(xai_key, os.environ.get("XAI_MODEL", DEFAULT_MODEL))
        assistant = FinanceAssistant(args.db, FallbackRouter(primary), ConversationStore(args.state),
                                     offline_router=FallbackRouter() if primary is not None else None)
        if args.question is not None:
            print(assistant.answer("terminal", args.question))
        else:
            poll(assistant, Telegram(token))
    except KeyboardInterrupt:
        LOGGER.info("Stopped.")
    except (QueryError, ValueError, OSError, sqlite3.Error, ServiceError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
