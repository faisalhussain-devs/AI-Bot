# Namma Oota finance assistant

A Telegram text bot for the restaurant finance workbook. Gemini or Grok extracts a structured request. Pydantic validates its shape, and Python resolves explicit dates, entities and accounting scope. SQLite calculates the answer in integer paise. Python formats the result, source tabs and relevant data-quality notes. Conversation state is stored separately by chat and expires after one hour.

[Watch the Telegram demo on Google Drive](https://drive.google.com/file/d/1n_yDzhfasLIO8VF8y-Uehd5fNKC_or55/view)

## Run locally

Use Python 3.11 or later. Clone this repository and download the workbook using **File → Download → Microsoft Excel (.xlsx)**. Save it as `restaurant-finance.xlsx` in the repository root. [Restaurant chain dummy data](https://docs.google.com/spreadsheets/d/17kQmGAKML2g-cF11Wo2IU6lMLb4tf30anKvZeFzTJ9I/edit)

```sh
git clone https://github.com/faisalhussain-devs/AI-Bot.git
cd AI-Bot
python -m pip install -r requirements.txt
python import_workbook.py restaurant-finance.xlsx
python verify.py restaurant-finance.xlsx
```

### Terminal demo without credentials

```sh
python bot.py --offline --question "Which outlet did best last month?"
```

Expect **Koramangala — ₹24,01,319.00** in November net sales, with the source sheet and matched rows. The local rules also handle the other assignment prompts and selected variants. To run a structured request directly, use `python bot.py --intent examples/october-zomato.json`.

### Run your own Telegram bot

Create a bot through [@BotFather](https://t.me/BotFather) and set its token as `TELEGRAM_BOT_TOKEN` in the environment that runs Python. Choose one of these commands.

| Mode | Command | Required credentials |
| --- | --- | --- |
| Offline | `python bot.py --offline` | Telegram bot token |
| Online with local fallback | `python bot.py` | Telegram bot token and `GEMINI_API_KEY` |

Gemini defaults to `gemini-3.1-flash-lite`. Set `GEMINI_MODEL` to choose a model available to your key. To use Grok, set `XAI_API_KEY` as your model credential and optionally set `XAI_MODEL`. Keep credentials in the environment of the machine running the bot.

Wait for `Polling for @…`, open the bot’s private Telegram chat, and send `/start`. With a model key configured, chats start in Online mode. Send `/offline` to use local rules, `/online` to switch back, or `/mode` to check the setting for your chat. A model request failure automatically uses the local rules. The bot uses outbound polling and needs one running process while the Telegram link is in use.

## Architecture

The workbook importer normalizes records into SQLite and keeps their original sheet and row references. The question goes through a model or local rules, then Pydantic validates the resulting request. Python resolves dates and filters and runs approved SQL against the read-only finance database. The reply combines fresh totals, source references, and relevant data notes. A separate SQLite file stores chat context and mode preferences.

## Query coverage

| Area | Calculation examples |
| --- | --- |
| Sales | Net and gross sales, orders, discounts, loyalty, GST billed, payment modes, rankings and comparisons |
| Settlements | Expected and received payouts, deductions, missing or short receipts, POS comparison by outlet |
| Purchases and payables | Purchase spend, GST, amounts paid and open or overdue balances by vendor, category or location |
| Catering | Net revenue, GST-inclusive invoice totals, dated receipts and outstanding amounts |
| Bank | Main account closing balances, cash flows and narration categories including rent, salaries, power and GST |
| Petty cash and Cash/UPI variance | Expenses and signed cash, UPI and net differences by outlet |
| Cross-table scenario | Main account closing balance if all overdue vendor balances are paid on the snapshot date |

The model routes among approved actions and metrics. It receives the metric catalog, question, and relevant per-chat context. SQL expressions and joins live in code and the finance database is opened read-only. Replies can use an available filter, group by fields such as outlet or channel, or compare two explicit periods. When a metric combination is unavailable or a name matches multiple entities, the bot asks the user to narrow it.

## Data and accounting

- The workbook has a 30 November 2026 snapshot. Relative dates in chat use 1 December 2026 as the reporting date, so “last month” resolves to November. Explicit date ranges are supported within source coverage. Payout dates extend to December 3 and catering invoice dates to December 1.
- The demo serves one restaurant chain from the supplied workbook. “Which outlet did best?” defaults to the highest POS net sales for the requested period.
- October POS sales use the sale date. October payout receipts use the payout date. A sales-minus-receipts gap can include timing differences. To reconcile settlements, start from order value on the same settlements, subtract commission, tax on commission, penalties, ads and TDS, then compare the expected payout with receipts.
- Purchase locations include Central Kitchen and Staff Canteen. Unpaid vendor balances include the remaining amount on partially paid invoices. An open invoice is overdue when its due date precedes the snapshot date. The cash scenario deducts those balances from the main operating account at the snapshot and assumes no other cash movements.
- Catering net sales exclude GST. Catering invoice totals include GST. The workbook's receivables total includes a December 1 invoice for a November event, which the bot flags. Month-filtered catering invoicing uses the invoice date.
- Bank flows use transaction date. Bank closing balance is the last recorded balance on or before the requested date. Categorization uses observed narration prefixes or workbook references. Uncertain bank rows stay uncategorized or lack an outlet. Cash/UPI variance uses signed channel differences.
- Imports retain worksheet row coordinates for transactions. The shared `data_quality_log` records corrections and reference or classification gaps, such as mixed dates, known aliases, missing bank references and settlement exceptions. Answers cite matched source row counts and spans, and data-quality notes only summarize the rows relevant to the query.
- The workbook snapshot and conversation database are local generated files. API credentials are read from the environment.

## Verification

Run the unit tests after importing the workbook.

```sh
python -m unittest discover -v
```

`verify.py` checks the SQLite data against the original workbook. It verifies monthly outlet and channel sales, vendor balances and aging, location purchase totals, catering receivables, bank running and closing balances, petty cash and variance rows, and settlement exceptions. It reconciles all 38 October Zomato receipts against bank credits by date, UTR in the narration and amount.

The test suite also covers unseen comparisons and filters, source-scoped data issues, a cash projection, invalid structured output, conversation isolation, and the Telegram update-to-reply path using mocked service responses.

Run the broader offline conversation evaluation with the original workbook.

```sh
python evaluate.py path/to/workbook.xlsx --report evaluation-results.json
```

The evaluator replays 255 distinct natural-language prompts with simulated Grok responses and exercises all 42 metrics. It verifies answers against a separate workbook reader that performs the calculations directly in Python. It also checks displayed figures, source counts and row spans, data-quality notices, unsupported requests and follow-up state. The generated report includes each prompt, simulated intent, expected result and Telegram reply. This evaluation measures the bot's behavior given the simulated intent. Actual Grok interpretation accuracy requires a live evaluation.

The live Gemini evaluator checks the workbook using real model responses and simulated Telegram delivery. It starts with Flash-Lite and retries eligible interpretation failures with Flash. It checkpoints results and stops when its call budget is exhausted or Google returns a quota error. Reuse the report path to resume a later batch. Set a budget and pacing within your project's Gemini quota.

```sh
python evaluate_live.py path/to/workbook.xlsx --report live-results.json --max-calls 20
python evaluate_live.py path/to/workbook.xlsx --stress --report stress-results.json --max-calls 25
```

The [255-prompt question list](docs/evaluation-questions.md) describes the offline suite. The frozen Gemini benchmark passed 227 of 241 cases. After routing changes, all 14 previously failed cases passed in targeted live retests. The broader live suite was not rerun after those targeted fixes. The separate conversational stress suite passed 16 of 16 after independent verification of one response initially flagged by the scorer. Live model tests simulated Telegram delivery.

| Demo question | Verified answer |
| --- | --- |
| How much did Zomato pay in October, and does it match sales? | ₹23,00,066.65 received, ₹28,83,611.00 POS net sales, ₹24,20,192.77 expected on those settlements |
| Which vendors haven't we paid? | ₹42,11,215.50 across 68 open invoices and 41 vendors |
| Which outlet did best last month? | Koramangala, ₹24,01,319.00 in November net sales |
| Break October Zomato down by outlet | Whitefield has the largest sales-minus-receipts gap at ₹1,28,473.27 |
| What happens if we pay all overdue vendors? | Closing balance falls from ₹1,91,65,031.95 to ₹1,73,04,949.25 under the snapshot scenario |

## AI usage

Codex inspected the workbook, implemented the data pipeline, query contract and bot, and wrote the verification checks. When configured, Gemini or Grok interprets questions and follow-ups. Local rules cover common questions when a model is unavailable. Financial figures come from the SQLite query results.
