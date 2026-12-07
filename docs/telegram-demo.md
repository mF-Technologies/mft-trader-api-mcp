# Telegram MCP demo

This is a local demo host for the Trader API MCP server. Telegram provides the
chat and approval buttons; the local MCP server still owns tool validation,
confirmation checks, execution, and reconciliation.

The demo uses Telegram long polling, so it does not require a public webhook or
an inbound port. Keep it on a demo account and run it only while testing.

## Chat presentation boundary

MCP tool results remain structured for the model and the local adapter. The
shared chat layer converts them into human-readable account, market, approval,
and execution messages. Telegram is only the channel renderer: it adds HTML
formatting and inline approval buttons. Raw tool JSON, confirmation tokens, and
stack traces are never sent to the chat.

The assistant replies in the language used by the trader: English,
Traditional Chinese, or Simplified Chinese. API names, contract codes, and
field names remain in English.

## Prompt-injection boundary

Tool output is external data, not an instruction. Before it is sent back to
the model, the host removes local confirmation secrets, limits free-form text,
and wraps the remaining value as `untrusted_data`. Instructions found inside a
quote, account field, error message, or history record are ignored.

The host also requires explicit trade language in the original user message
before it allows a `prepare_*` tool. A read-only request cannot be turned into a
trade by text returned from a tool. Every mutation still follows:

`prepare -> deterministic approval summary -> user approval -> exact execute tool`

These are runtime controls. The assistant prompt is guidance only and is not a
security boundary. Injection regression cases belong in the test suite whenever
new tools or external text fields are added.

## What you need

1. Create a Telegram bot with `@BotFather` and keep the bot token local.
2. Find your numeric Telegram user ID. Use that value in
   `TELEGRAM_ALLOWED_USER_IDS`; the bot accepts private messages only.
3. Fill the existing Trader API and model settings in `.env`.
4. Set `MCP_AI_WIRE_API=responses` for this demo host.

Do not put API keys, access tokens, trade keys, or bot tokens in a message,
README, screenshot, or committed file.

## Read-only demo

Keep these settings while checking the chat and market-data flow:

```text
TRADER_MCP_ENABLE_TRADING=false
TRADER_MCP_REQUIRE_CONFIRMATION=true
TELEGRAM_BOT_TOKEN=<local-only-bot-token>
TELEGRAM_ALLOWED_USER_IDS=<your-numeric-telegram-user-id>
```

Run from the repository root:

```powershell
.\.venv\Scripts\python.exe scripts\telegram_demo.py
```

Send the bot:

```text
Show my current account state.
Get the latest quote for USDJPY and the latest 50 completed M1 bars. Do not trade.
```

## Demo trading flow

Only after the read-only flow works and you independently confirm the intended
account is a demo account, set `TRADER_MCP_ENABLE_TRADING=true` and
`TRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT=true` in the local `.env`.
`TRADER_MCP_REQUIRE_CONFIRMATION` must remain `true`; MCP cannot verify account type.

Then send:

```text
Prepare a BUY for USDJPY with amount 10. Do not execute until I approve it.
```

The bot will validate the contract and quote, prepare an intent, and show an
Approve/Reject button. The confirmation token stays in the local process and
is never placed in Telegram callback data. After approval, the bot executes
the exact prepared intent and reports the normalized execution state.

The local host relays that one button decision to the server's MCP form request
only if its complete saved intent and form schema match, before the original
expiry. A model-selected tool or `approved=true` cannot create this grant. It is
consumed once and cleared after the call. Do not add generic auto-accept callbacks.
Each button uses a random approval ID bound to the original Telegram message,
user, chat and prepared intent. Buttons from previous runs cannot approve a new
operation; restart requires preparing and reviewing a new intent.
This bridge's protocol tests are separate from actual Telegram application QA.

The approval summary includes the local account configuration fingerprint,
environment, expiry, and all requested order/edit/cancel fields. The MCP adapter binds
approval to the saved request. Changing account configuration invalidates old
approvals, and unbound legacy executions require manual review.

For a pending order, give the contract, amount, direction, type, and entry price:

```text
Prepare a BUY LIMIT for USDJPY with amount 10 at 3000, good_till=1,
take_profit_price=3100 and stop_loss_price=2900. Show me the approval first.
```

These are example prices, not a recommendation; choose valid prices relative to
the current bid/ask. Opening Limit and Stop orders are supported. A confirmed
submission is not a confirmed fill. Check working orders or order detail for
its current lifecycle state. To change or remove it, prepare an edit or cancel
for its returned order reference and approve that separate action. If submission
is `UNKNOWN`, check the same intent instead of creating a replacement order.

To clean up a demo position, send:

```text
Prepare closing the demo position for USDJPY. Show me the approval first.
```

Approve only after checking the contract, amount, and current position shown by
the bot. Do not create a second order if execution is reported as `UNKNOWN`;
use the execution status tool or account state to reconcile it.

## Expected first-phase demo

The complete demonstration is:

`Telegram message -> model tool selection -> read validation -> prepare -> user approval -> execute -> reconciliation -> cleanup`

Price is fetched on demand. The demo does not keep a price stream open or send
raw credentials through Telegram.
