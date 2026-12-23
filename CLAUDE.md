# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A long-running Python worker that watches Fireblocks vaults for incoming transfers and pushes Telegram alerts. It runs on Railway (Procfile `worker: python bot.py`, Python 3.11). The deployed Railway project is `wc-ledger-and-usdt-alerts` (formerly `zoological-inspiration`; renamed by 10 Dec 2026), service **`worker`**, environment `production`. The same project also hosts the `wc-ledger-bot` service, so set this bot's variables on `worker` only.

## Running

```bash
# local dev (needs .env populated from .env.example, plus the testnet/rSTR vars below)
source venv/bin/activate
python bot.py

# one-shot scripts (each reads config from .env and runs to completion)
python test_connection.py   # verify mainnet Fireblocks SDK auth + list last-24h txs
python test_testnet.py      # dump raw testnet txs with destination/asset matching
python test_alert.py        # send a fake alert + poll to Telegram to validate the chat
python test_burn_watch.py [lookback_blocks]  # dump BurnRequested events (burn watch job retired 21 Dec 2026)
python test_wrapper_trace.py <bai|baix> <sweep_tx>                 # live trace of a sweep (needs it within ~12h)
python test_wrapper_trace.py <bai|baix> <sweep_tx> --deposits <tx> # offline match check from receipts, any age
```

There is no test suite, linter, or build step. `requirements.txt` is the dependency manifest; install with `pip install -r requirements.txt`.

## Environment variables beyond `.env.example`

`.env.example` is incomplete. `config.py` also requires:

- `RSTR_VAULT_ACCOUNT_ID`, `RSTR_CONTRACT_ADDRESS` — rSTR subscription vault. Still read by `config.py`, but no job uses it since 21 Dec 2026.
- `MANTLE_ASSET_ID`, `MANTLE_CONTRACT_ADDRESS`, `RAI_MANTLE_VAULT_ACCOUNT_ID`, `RAIX_MANTLE_VAULT_ACCOUNT_ID` — rAI and rAIX also collect subscriptions in USDT0 on Mantle, into their own vault accounts (11 and 20). Same asset/contract for both — it's one stablecoin, not a per-fund contract like the FundController addresses below.
- `RAI_REDEMPTION_VAULT_ACCOUNT_ID`, `RAI_REDEMPTION_ASSET_ID`, `RAI_REDEMPTION_CONTRACT_ADDRESS` — vault that receives rAI tokens from redeeming investors (asset is the rAI token itself, not USDT).
- `TESTNET_API_KEY`, `TESTNET_PRIVATE_KEY_PATH`, `TESTNET_VAULT_ACCOUNT_ID`, `TESTNET_ASSET_ID` — separate Fireblocks workspace for the testnet poller.
- `TESTNET_NOTIFICATIONS_ENABLED` (default `true`) — set to `false` to skip the testnet job entirely.
- `FIREBLOCKS_PRIVATE_KEY` / `TESTNET_FIREBLOCKS_PRIVATE_KEY` — used on Railway in place of the file path. `load_sdk` in `fireblocks_client.py` reads the env var first, falls back to the file, and replaces literal `\n` with newlines (Railway strips real newlines from env values).
- `RSTR_REDEMPTION_CONTRACT_ADDRESS`, and reused `RAI_REDEMPTION_CONTRACT_ADDRESS` / `RAIX_REDEMPTION_CONTRACT_ADDRESS` — FundController contract addresses for the burn-request watch (see below). Unlike the vault-deposit vars, these three don't need a matching vault ID or asset ID; the watch is purely on-chain.
- `BURN_WATCH_RPC_URL`, `BURN_REMINDER_DAYS`, `BURN_WATCH_LOOKBACK_BLOCKS`, `BURN_WATCH_MAX_RANGE_BLOCKS`, `BURN_RENOTIFY_SECONDS` — burn-request watch tuning, all optional with defaults in `config.py`.

## Architecture

Single-process asyncio app with one `AsyncIOScheduler`. Jobs as of 21 Dec 2026 (Daryl's changes that day: the 5-minute per-transaction poll and the burn-request watch were retired, rSTR dropped):

1. **`daily_mainnet_check`** (job id `fireblocks_poll_mainnet`) — cron **Sun–Fri 16:00 SGT**. One summary message + one Acknowledge poll covering every vault in `SUBSCRIPTION_VAULTS` (rAI/rAIX on BSC, rAI/rAIX on Mantle) plus the rAI and rAIX redemption vaults. If nothing came in it posts the "all clear" message instead (no poll). Window = previous run day 16:00 → now (Sunday looks back to Friday 16:00), **worked out from the clock, not a saved cursor**: Railway wipes `state.json` on every deploy and a reset cursor only looks back 10 minutes, which would have dropped most of a day after a deploy.
2. **`poll_fireblocks` (testnet)** — interval `POLL_INTERVAL_SECONDS` (default 60). Only registered when `TESTNET_NOTIFICATIONS_ENABLED`.
3. **`check_unacknowledged_polls`** — every 5 seconds. Reads `bot.get_updates(allowed_updates=["poll_answer"])`, advances `state["update_offset"]`, handles option 0 (clears) and option 1 (resets timer). Re-sends any poll pending ≥ its `renotify_seconds` (default `RENOTIFY_SECONDS`, 30 min).
4. **`send_sweep_reminder`** — cron **Mon–Fri every 5 min, 16:00–16:25 SGT**. Reads `SWEEP_VAULTS` (rAI 4, rAIX 17, AI 29, AIX 33) fresh each run and posts a plain message (no poll) listing any vault ≥ `SWEEP_THRESHOLD_USDT` (99). Stops by itself once everything is swept. A Fireblocks read failure is posted once a day (`state["sweep_unread_notified"]`).
5. **`send_daily_ascent_report`** — cron Mon–Fri 16:05 SGT (see the Ascent section).
6. **`poll_outflows`** — every minute 16:00–16:45 SGT Mon–Fri (was 16:30; Daryl 22 Dec 2026: pushes never before 16:00, buffer past the 16:30 deadline; see the outflow section). Also posts the **FOMO Telegram message** (below).
7. **`daily_tracker`** (`daily_tracker.py`, 22 Dec 2026) — every 5 min 09:00–17:55 Mon–Fri, skipped on SG public holidays (`sg_holidays.json`, helpers in `sg_calendar.py`). Daryl's personal AI/AIX daily-close DM (`REPORT_DM_CHAT_ID`): mint batches, swept-not-minted, FOMO push, Ascent report, May doc/email buttons, deadline nudges. Button taps arrive as `callback_query` through `check_unacknowledged_polls`.
   - **Redemptions** (`redemptions.py`): pending AI/AIX burn requests read directly from the fund contracts (`nextBurnRequestId()`, `burnRequests(id)`, `nav()` via eth_call on bsc-dataseed, so no event logs and no gaps after downtime). Shows each pending request with its due date (before 16:00 on a business day counts from that day, else next business day; +5 business days, weekends and SG holidays skipped), vault 30/34 balance vs estimated USDT owed (amount × current NAV; the console uses the execution-date NAV), and requests settled today. 10:00 nudge for anything overdue / due today / due next business day. A new request gets a ready-to-copy "Draft for Nathan" DM with Sent / Not needed buttons (never sent to Nathan by the bot).

Public holidays are not skipped by any job (Daryl, 21 Dec 2026: keep running).

State is a single JSON file (`STATE_FILE`, default `state.json`). **On Railway since 22 Dec 2026 it lives on the volume `worker-volume` mounted at `/data` (`STATE_FILE=/data/state.json`), so it survives deploys.** Writes are write-then-rename; a corrupt file is moved to `*.corrupt` and the bot starts clean. Tracker keys: `tracker`, `sweep_rid_cache`, `redemptions` (`scan_from`, `known`, `drafts`, `seeded`). Live keys: `testnet_last_checked_ms`, `update_offset` (Telegram long-poll cursor), `pending_polls` (poll_id → `{sent_at, alert_text, renotify_seconds, options}`), `outflow_watch_since_ms`, `outflow_alerted`, `sweep_unread_notified`. The old cursor keys (`last_checked_ms`, `*_redemption_last_checked_ms`, `interval_last_checked_ms`, `burn_watch_cursors`, `pending_burns`, `fireblocks_fail_*`) are still seeded by `state.py` but no longer read.

### Fireblocks tx filtering

`get_incoming_transactions` in `fireblocks_client.py` calls `sdk.get_transactions(after=…, status=COMPLETED, dest_type="VAULT_ACCOUNT", dest_id=vault, limit=500)`, so Fireblocks filters by destination vault server-side. It then filters in Python by `assetId`, destination and optionally `extraParameters.contractAddress` (lowercased). *Changed 15 Dec 2026: it used to take the latest 50 txs workspace-wide and filter locally, which could miss deposits on busy bAI days (50 txs in 24h seen on 15 Dec). Verified identical results over 120 days (133 rAI deposits).*

**Fireblocks failures are never treated as "nothing new"** (since 15 Dec 2026, after the 13-14 Dec API freeze produced a false all clear). `get_incoming_transactions` returns `None` and `get_vault_balance` returns `None` on an API error. The daily check posts "FAILED, not an all clear". (The interval poll's 15-minute failure warning went with the interval poll on 21 Dec 2026.) The sweep reminder posts "couldn't read balances". The Ascent DM shows "couldn't read" instead of 0 for vault balances.

### Multi-chain subscription vaults

`SUBSCRIPTION_VAULTS` in `bot.py` is the single source of truth for every subscription vault — a list of `(label, vault_id, asset_id, contract_address)` tuples, currently rAI/rAIX on BSC plus rAI/rAIX on Mantle (USDT0) (rSTR dropped 21 Dec 2026). `daily_mainnet_check` derives its vault list from it, so adding another chain or fund is a one-line addition, not a multi-spot edit. Two things that had to become chain-aware once a second stablecoin (USDT0) entered the mix, both in `bot.py`:
- **Tx-hash explorer links** — `format_alert` used to hardcode `bscscan.com`. `EXPLORER_TX_URLS` now maps a Fireblocks `assetId` to the right block explorer's tx-URL prefix (Mantle → `mantlescan.xyz`), falling back to BscScan for everything else.
- **Daily summary totals** — `daily_mainnet_check` used to sum every subscription vault's amount into one blended "Total" line, which only worked because every vault shared the same asset (USDT). It now keys the total by `assetId`, so USDT and USDT0 get separate total lines instead of being added together as if they were the same currency.

### Burn-request watch (on-chain, not Fireblocks) — RETIRED 21 Dec 2026

The job and its bot.py code were removed at Daryl's request. `get_burn_requests` in `fireblocks_client.py`, the config vars and `test_burn_watch.py` remain if it's ever needed again. Background kept for reference:

Redemptions start with an investor calling `requestBurn(uint256)` directly on the asset's `FundController` smart contract on BSC (rAI/rSTR/rAIX each have their own — the contract *is* the token, ERC20 + fund logic combined). Neither side of that call touches a Fireblocks-owned address, so it is structurally invisible to `sdk.get_transactions()` — confirmed by testing a real rAIX redemption tx. `get_burn_requests` in `fireblocks_client.py` watches for it directly via BSC JSON-RPC `eth_getLogs`, filtering on the `BurnRequested(uint256 indexed requestId, address indexed user, uint256 burnAmount)` event's topic0 (`TOPIC0_BURN_REQUESTED`, a hardcoded constant — see the comment above it for how it was derived via `web3_sha3`, no crypto library needed). Note `BSC_RPC_URL` (`bsc-dataseed.binance.org`, used by the unrelated `get_nav_value`) rejects `eth_getLogs` outright ("limit exceeded") — the burn watch uses a separate `BURN_WATCH_RPC_URL` (`bsc-rpc.publicnode.com`) instead, chunked into `BURN_WATCH_MAX_RANGE_BLOCKS`-sized windows since free-tier nodes only retain a shallow non-archive log-scanning window. After `requestBurn`, DMZ's actual settle/payout process is manual (sell backing ETF, onramp USDT, settle the burn) — the bot does not track that; it only reminds once `BURN_REMINDER_DAYS` have passed, and the existing Acknowledge/Snooze poll mechanism is how ops dismisses the reminder.

### bAI / bAIX: Ascent daily report (`ascent_report.py`) — 10 Dec 2026

Subscriptions arrive in two BSC txs: (1) the investor calls the wrapper contract (bAI `0x526b...7f8d`, bAIX `0x52EA...38EE`), which pulls their USDT; (2) the product's **operator vault** (bAI **37**, bAIX **38**) calls `submitOfficialMint(uint256 amount, bytes32 id)` (selector `0x806aa235`) on the wrapper, which forwards the USDT to the receiving vault (29 / 33). **Fireblocks records only (2), as a CONTRACT_CALL with amount 0; the USDT landing in 29/33 never appears as a Fireblocks tx** (tested 10 Dec 2026). The amount is word 0 of `extraParameters.contractCallData`. The wrapper takes no fee, so sweep amount = deposit amount.

`send_daily_ascent_report` (cron Mon–Fri 16:05 SGT, only if `REPORT_DM_CHAT_ID` is set) DMs Daryl what the admin console **minted**: every console mint batch created in the window (previous weekday 16:00 → today 16:00), as `*_minted.csv` (`product, deposit_amount, sweep_tx`, sent to Ascent) and `*_main.csv` (adds request ID, console row ID, batch, AI minted, sweep/mint times, IDs, a `check` flag), plus per-batch totals and the vault 29/33 balances. *Changed 21 Dec 2026: it used to list sweeps by sweep time, which never matched the console batch, because the console mints a day or more after the sweep.*

How the rows are found (all Fireblocks + bsc-dataseed receipts, verified 21 Dec 2026 against `mint_20261218_c6_153a2b`: 5 rows, request IDs 220–224, 504.96 USDT, identical to the console):
- **Mint batch** = CONTRACT_CALL from the mint vault (AI **32**, AIX **36**), selector `0x28585f6a`, note "Mint batch <name> (...)". Call data `(uint256[] requestIds, uint256[] aiAmounts, bytes32[] refs)`; a ref reads `MINT-<batch>-<console row id>`. Cancelled/failed mint calls are skipped (COMPLETED only). Vaults 32/36 also make "Publish daily statement and set NAV" (`0x32e6b861`) and "Redeem batch" (`0x4c7cc59b`) calls.
- **Sweep** = `submitOfficialMint(amount, id)` from operator vault 37/38, looked up to `SWEEP_LOOKBACK_DAYS` (14) before the window.
- **Join**: the sweep receipt's wrapper event has `topics[1]` = the sweep's `id` (call data word 1) and `topics[2]` = the request ID.
- A minted request with no sweep found is left out of `minted.csv`, listed in `main.csv` with `check = NO SWEEP FOUND`, and called out in the DM.

Run by hand: `python ascent_report.py --date YYYY-MM-DD [--out DIR] [--send CHAT_ID --test]`. There are **no per-subscription Telegram alerts** for bAI/bAIX (Daryl's call).

`wrapper_trace.py` / `test_wrapper_trace.py` trace a sweep back to the investor's wallet, **on request only** for investigations. RPC gotchas: publicnode keeps only ~6h of logs (10 Dec 2026, was ~12h on 8 Dec) and returns an **empty result, not an error**, for older ranges; it also 403s on old receipts. bsc-dataseed serves blocks and receipts of any age but rejects `eth_getLogs`. For older sweeps, walk the few minutes of blocks before the sweep (the deposit lands about 2 min earlier).

### Outflow watch → Lark (`outflow_watch.py`, `lark_notify.py`) — 11 Dec 2026

Job `outflow_watch_poll` (every minute 16:00-16:30 SGT Mon-Fri, Daryl's call; holidays not skipped) posts a red Lark interactive card to a group's **custom-bot webhook** when a COMPLETED Fireblocks tx leaves vault 29 or 33 (`OUTFLOW_VAULT_IDS`) for an address in `OUTFLOW_DEST_ADDRESSES`. Unlike the inflows above, these outflows *are* Fireblocks txs (TRANSFER, dest EXTERNAL_WALLET; confirmed by dry run 11 Dec 2026). Filtering by source vault is server-side (`source_type`/`source_id`). Each poll looks back `OUTFLOW_LOOKBACK_HOURS` (default 72, which spans the weekend, so a transfer completed outside the window alerts at the next one; also because `after` is by createdAt, and a withdrawal can complete after the cursor) and dedupes by tx id in `state["outflow_alerted"]`. Only txs completed after `state["outflow_watch_since_ms"]` alert. A failed Lark send is not marked, so it retries. Registered only when `LARK_OUTFLOW_WEBHOOK_URL` and `OUTFLOW_DEST_ADDRESSES` are both set. Optional: `LARK_OUTFLOW_SECRET` (signature verification), `LARK_OUTFLOW_MENTION` (open_id `ou_...`, email, or `all`), `LARK_OUTFLOW_MESSAGE`. CLI: `python outflow_watch.py --dry-run [--hours N] [--all-destinations] [--send]` / `--test`.

### FOMO Telegram message (22 Dec 2026)

When `FOMO_TG_CHAT_ID` is set, each FOMO push found by `poll_outflows` also gets one Telegram message in the FOMO chat (CapBridge operations, real external people), in Daryl's format: "hi <mention>", "<amount> USDT-BSC has been transferred.", the BscScan link "to be deposited into sub-account ending in **<n>**.", "thank you!". One message per transfer. Sub-accounts: `FOMO_SUBACCOUNTS` (default `29:9079,33:7651`, AI and AIX). Mention: `FOMO_TG_MENTION` (`id:<user id>|<name>` for a tap-able mention of a user with no handle, `@username`, or plain text). Deduped by Fireblocks tx id in `state["fomo_tg_sent"]`, separately from the Lark card. `state["fomo_tg_since_ms"]` is set the first time the chat is configured, so earlier pushes are never replayed. Preview: `python outflow_watch.py --dry-run --hours 48 --fomo-preview`. `/chatid` sent by Daryl in any chat makes the bot DM him that chat's ID (never replies in the group); Telegram Web's address bar is the quieter way.

### Alert + poll flow

`send_alert_with_poll` sends two Telegram messages: an HTML-formatted alert (`parse_mode="HTML"`, with `<b>SUBSCRIPTIONS</b>` or `<b>REDEMPTIONS</b>` as the first line when `format_alert` is called with a `category`), then a non-anonymous poll with `Acknowledge` / `Snooze` options. Dynamic content in the alert is run through `html.escape` because of the HTML parse mode. The poll ID is stored in `state["pending_polls"]`. Snooze resets `sent_at`; the 30-min re-alert path **deletes the old poll entry then re-sends a fresh alert+poll** (it does not edit the existing poll).

State mutations happen inside scheduler jobs and are all single-threaded under asyncio — no locking. Each job calls `save_state` before returning.

## Deployment notes

- Railway: set `FIREBLOCKS_PRIVATE_KEY` / `TESTNET_FIREBLOCKS_PRIVATE_KEY` with `\n`-escaped newlines (commit `4a12956`).
- `state.json` is local-only (in `.gitignore`). On Railway it persists on the `/data` volume (22 Dec 2026); before that every deploy started with empty state. Inspect with `railway volume files --volume worker-volume list /`.
- Scheduler timezone is `Asia/Singapore` via `pytz`; do not assume UTC.
