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
python test_burn_watch.py [lookback_blocks]  # dump BurnRequested events found for each configured FundController contract
python test_wrapper_trace.py <bai|baix> <sweep_tx>                 # live trace of a sweep (needs it within ~12h)
python test_wrapper_trace.py <bai|baix> <sweep_tx> --deposits <tx> # offline match check from receipts, any age
```

There is no test suite, linter, or build step. `requirements.txt` is the dependency manifest; install with `pip install -r requirements.txt`.

## Environment variables beyond `.env.example`

`.env.example` is incomplete. `config.py` also requires:

- `RSTR_VAULT_ACCOUNT_ID`, `RSTR_CONTRACT_ADDRESS` — second mainnet subscription vault (rSTR), polled alongside the rAI subscription vault on the daily check.
- `MANTLE_ASSET_ID`, `MANTLE_CONTRACT_ADDRESS`, `RAI_MANTLE_VAULT_ACCOUNT_ID`, `RAIX_MANTLE_VAULT_ACCOUNT_ID` — rAI and rAIX also collect subscriptions in USDT0 on Mantle, into their own vault accounts (11 and 20). Same asset/contract for both — it's one stablecoin, not a per-fund contract like the FundController addresses below.
- `RAI_REDEMPTION_VAULT_ACCOUNT_ID`, `RAI_REDEMPTION_ASSET_ID`, `RAI_REDEMPTION_CONTRACT_ADDRESS` — vault that receives rAI tokens from redeeming investors (asset is the rAI token itself, not USDT).
- `TESTNET_API_KEY`, `TESTNET_PRIVATE_KEY_PATH`, `TESTNET_VAULT_ACCOUNT_ID`, `TESTNET_ASSET_ID` — separate Fireblocks workspace for the testnet poller.
- `TESTNET_NOTIFICATIONS_ENABLED` (default `true`) — set to `false` to skip the testnet job entirely.
- `FIREBLOCKS_PRIVATE_KEY` / `TESTNET_FIREBLOCKS_PRIVATE_KEY` — used on Railway in place of the file path. `load_sdk` in `fireblocks_client.py` reads the env var first, falls back to the file, and replaces literal `\n` with newlines (Railway strips real newlines from env values).
- `RSTR_REDEMPTION_CONTRACT_ADDRESS`, and reused `RAI_REDEMPTION_CONTRACT_ADDRESS` / `RAIX_REDEMPTION_CONTRACT_ADDRESS` — FundController contract addresses for the burn-request watch (see below). Unlike the vault-deposit vars, these three don't need a matching vault ID or asset ID; the watch is purely on-chain.
- `BURN_WATCH_RPC_URL`, `BURN_REMINDER_DAYS`, `BURN_WATCH_LOOKBACK_BLOCKS`, `BURN_WATCH_MAX_RANGE_BLOCKS`, `BURN_RENOTIFY_SECONDS` — burn-request watch tuning, all optional with defaults in `config.py`.

## Architecture

Single-process asyncio app with one `AsyncIOScheduler` running five jobs:

1. **`poll_mainnet_interval`** — every 5 min, 24/7. Sends individual tx alert + poll immediately when any mainnet deposit is detected across all vaults.
2. **`daily_mainnet_check`** — cron Mon–Fri 15:30 SGT. Sends summary only (no individual alerts — those come from the interval poller). Polls every vault in `SUBSCRIPTION_VAULTS` (see below) plus rAI redemption (`RAI_REDEMPTION_VAULT_ACCOUNT_ID` + `RAI_REDEMPTION_ASSET_ID` + `RAI_REDEMPTION_CONTRACT_ADDRESS`). Subscription txs are tagged `SUBSCRIPTIONS`, redemption txs `REDEMPTIONS` — the tag becomes a bold first line in the Telegram alert. Sends per-tx alert+poll, then **always** sends a daily summary that breaks out the subscription and redemption counts (this is intentional — see commit `961f1ef`).
3. **`poll_fireblocks` (testnet)** — interval `POLL_INTERVAL_SECONDS` (default 60). Only registered when `TESTNET_NOTIFICATIONS_ENABLED`.
4. **`check_unacknowledged_polls`** — every 5 seconds. Reads `bot.get_updates(allowed_updates=["poll_answer"])`, advances `state["update_offset"]`, handles `Acknowledge` (clears) and `Snooze` (resets timer). Re-sends any poll that has been pending ≥ `RENOTIFY_SECONDS` (30 min).
5. **`send_sweep_reminder`** — cron Tue–Sat 15:30 SGT. Fetches both mainnet vault balances in parallel via `asyncio.to_thread`; sends one consolidated message only if at least one vault is ≥ 99 of `ASSET_ID`.
6. **`poll_burn_requests`** — every 5 min, only registered when at least one of `RAI_REDEMPTION_CONTRACT_ADDRESS` / `RSTR_REDEMPTION_CONTRACT_ADDRESS` / `RAIX_REDEMPTION_CONTRACT_ADDRESS` is set. Watches each asset's FundController contract directly on BSC (not via Fireblocks — see below) for `BurnRequested` events, then sends a Telegram alert+poll once `BURN_REMINDER_DAYS` (default 5) have elapsed since an unacknowledged request, reminding ops to do the manual settle/payout.

State is a single JSON file (`STATE_FILE`, default `state.json`) persisted after every poll cycle. Keys: `last_checked_ms` (shared cursor for **every** subscription vault polled by `daily_mainnet_check` — see below), `rai_redemption_last_checked_ms`, `raix_redemption_last_checked_ms`, `interval_last_checked_ms` (shared cursor for `poll_mainnet_interval`, covers subscriptions + redemptions), `testnet_last_checked_ms`, `update_offset` (Telegram long-poll cursor), `pending_polls` (poll_id → `{sent_at, alert_text}`), `burn_watch_cursors` (FundController contract address → last-scanned BSC block number), `pending_burns` (`"{contract}:{requestId}"` → `{contract, asset_label, user, amount, tx_hash, requested_at_ms, alerted}`). On fresh start, `load_state` seeds each cursor to `now − 10 min` so a restart still catches recent activity; burn-watch cursors are seeded lazily by the job itself (`current block − BURN_WATCH_LOOKBACK_BLOCKS`) since they're block-based, not time-based.

### Fireblocks tx filtering

`get_incoming_transactions` in `fireblocks_client.py` calls `sdk.get_transactions(after=…, status=COMPLETED, dest_type="VAULT_ACCOUNT", dest_id=vault, limit=500)`, so Fireblocks filters by destination vault server-side. It then filters in Python by `assetId`, destination and optionally `extraParameters.contractAddress` (lowercased). *Changed 15 Dec 2026: it used to take the latest 50 txs workspace-wide and filter locally, which could miss deposits on busy bAI days (50 txs in 24h seen on 15 Dec). Verified identical results over 120 days (133 rAI deposits).*

**Fireblocks failures are never treated as "nothing new"** (since 15 Dec 2026, after the 13-14 Dec API freeze produced a false all clear). `get_incoming_transactions` returns `None` and `get_vault_balance` returns `None` on an API error. The interval poll then alerts nothing and keeps its cursor. After 3 failed cycles (15 min) it posts one warning to the alert chat, and a "reachable again" notice on recovery (`fireblocks_fail_count` / `fireblocks_fail_alerted` in state). The daily check posts "FAILED, not an all clear" and keeps its cursors. The sweep reminder posts "couldn't read balances". The Ascent DM shows "couldn't read" instead of 0 for vault balances.

### Multi-chain subscription vaults

`SUBSCRIPTION_VAULTS` in `bot.py` is the single source of truth for every subscription vault — a list of `(label, vault_id, asset_id, contract_address)` tuples, currently rAI/rSTR/rAIX on BSC plus rAI/rAIX on Mantle (USDT0). Both `poll_mainnet_interval` and `daily_mainnet_check` derive their vault lists from it, so adding another chain or fund is a one-line addition, not a multi-spot edit. Two things that had to become chain-aware once a second stablecoin (USDT0) entered the mix, both in `bot.py`:
- **Tx-hash explorer links** — `format_alert` used to hardcode `bscscan.com`. `EXPLORER_TX_URLS` now maps a Fireblocks `assetId` to the right block explorer's tx-URL prefix (Mantle → `mantlescan.xyz`), falling back to BscScan for everything else.
- **Daily summary totals** — `daily_mainnet_check` used to sum every subscription vault's amount into one blended "Total" line, which only worked because every vault shared the same asset (USDT). It now keys the total by `assetId`, so USDT and USDT0 get separate total lines instead of being added together as if they were the same currency.

### Burn-request watch (on-chain, not Fireblocks)

Redemptions start with an investor calling `requestBurn(uint256)` directly on the asset's `FundController` smart contract on BSC (rAI/rSTR/rAIX each have their own — the contract *is* the token, ERC20 + fund logic combined). Neither side of that call touches a Fireblocks-owned address, so it is structurally invisible to `sdk.get_transactions()` — confirmed by testing a real rAIX redemption tx. `get_burn_requests` in `fireblocks_client.py` watches for it directly via BSC JSON-RPC `eth_getLogs`, filtering on the `BurnRequested(uint256 indexed requestId, address indexed user, uint256 burnAmount)` event's topic0 (`TOPIC0_BURN_REQUESTED`, a hardcoded constant — see the comment above it for how it was derived via `web3_sha3`, no crypto library needed). Note `BSC_RPC_URL` (`bsc-dataseed.binance.org`, used by the unrelated `get_nav_value`) rejects `eth_getLogs` outright ("limit exceeded") — the burn watch uses a separate `BURN_WATCH_RPC_URL` (`bsc-rpc.publicnode.com`) instead, chunked into `BURN_WATCH_MAX_RANGE_BLOCKS`-sized windows since free-tier nodes only retain a shallow non-archive log-scanning window. After `requestBurn`, DMZ's actual settle/payout process is manual (sell backing ETF, onramp USDT, settle the burn) — the bot does not track that; it only reminds once `BURN_REMINDER_DAYS` have passed, and the existing Acknowledge/Snooze poll mechanism is how ops dismisses the reminder.

### bAI / bAIX: Ascent daily report (`ascent_report.py`) — 10 Dec 2026

Subscriptions arrive in two BSC txs: (1) the investor calls the wrapper contract (bAI `0x526b...7f8d`, bAIX `0x52EA...38EE`), which pulls their USDT; (2) the product's **operator vault** (bAI **37**, bAIX **38**) calls `submitOfficialMint(uint256 amount, bytes32 id)` (selector `0x806aa235`) on the wrapper, which forwards the USDT to the receiving vault (29 / 33). **Fireblocks records only (2), as a CONTRACT_CALL with amount 0; the USDT landing in 29/33 never appears as a Fireblocks tx** (tested 10 Dec 2026). The amount is word 0 of `extraParameters.contractCallData`. The wrapper takes no fee, so sweep amount = deposit amount.

`send_daily_ascent_report` (cron Mon–Fri 16:05 SGT, only if `REPORT_DM_CHAT_ID` is set) DMs Daryl the bAI/bAIX totals to push to FOMO, the vault 29/33 balances, and two CSVs: `*_ascent.csv` (`product, deposit_amount, sweep_tx`, sent to Ascent) and `*_main.csv` (internal). Window = previous weekday 16:00 → today 16:00, judged by **on-chain block time** (block number from Fireblocks `blockInfo`, timestamp from bsc-dataseed); rows within 2 min of a cutoff are flagged. Request IDs 25/26 (9 Dec) are hard-excluded per Daryl. Run by hand: `python ascent_report.py --date YYYY-MM-DD [--send CHAT_ID --test]`. There are **no per-subscription Telegram alerts** for bAI/bAIX (Daryl's call).

`wrapper_trace.py` / `test_wrapper_trace.py` trace a sweep back to the investor's wallet, **on request only** for investigations. RPC gotchas: publicnode keeps only ~6h of logs (10 Dec 2026, was ~12h on 8 Dec) and returns an **empty result, not an error**, for older ranges; it also 403s on old receipts. bsc-dataseed serves blocks and receipts of any age but rejects `eth_getLogs`. For older sweeps, walk the few minutes of blocks before the sweep (the deposit lands about 2 min earlier).

### Outflow watch → Lark (`outflow_watch.py`, `lark_notify.py`) — 11 Dec 2026

Job `outflow_watch_poll` (every minute 16:00-16:30 SGT Mon-Fri, Daryl's call; holidays not skipped) posts a red Lark interactive card to a group's **custom-bot webhook** when a COMPLETED Fireblocks tx leaves vault 29 or 33 (`OUTFLOW_VAULT_IDS`) for an address in `OUTFLOW_DEST_ADDRESSES`. Unlike the inflows above, these outflows *are* Fireblocks txs (TRANSFER, dest EXTERNAL_WALLET; confirmed by dry run 11 Dec 2026). Filtering by source vault is server-side (`source_type`/`source_id`). Each poll looks back `OUTFLOW_LOOKBACK_HOURS` (default 72, which spans the weekend, so a transfer completed outside the window alerts at the next one; also because `after` is by createdAt, and a withdrawal can complete after the cursor) and dedupes by tx id in `state["outflow_alerted"]`. Only txs completed after `state["outflow_watch_since_ms"]` alert. A failed Lark send is not marked, so it retries. Registered only when `LARK_OUTFLOW_WEBHOOK_URL` and `OUTFLOW_DEST_ADDRESSES` are both set. Optional: `LARK_OUTFLOW_SECRET` (signature verification), `LARK_OUTFLOW_MENTION` (open_id `ou_...`, email, or `all`), `LARK_OUTFLOW_MESSAGE`. CLI: `python outflow_watch.py --dry-run [--hours N] [--all-destinations] [--send]` / `--test`.

### Alert + poll flow

`send_alert_with_poll` sends two Telegram messages: an HTML-formatted alert (`parse_mode="HTML"`, with `<b>SUBSCRIPTIONS</b>` or `<b>REDEMPTIONS</b>` as the first line when `format_alert` is called with a `category`), then a non-anonymous poll with `Acknowledge` / `Snooze` options. Dynamic content in the alert is run through `html.escape` because of the HTML parse mode. The poll ID is stored in `state["pending_polls"]`. Snooze resets `sent_at`; the 30-min re-alert path **deletes the old poll entry then re-sends a fresh alert+poll** (it does not edit the existing poll).

State mutations happen inside scheduler jobs and are all single-threaded under asyncio — no locking. Each job calls `save_state` before returning.

## Deployment notes

- Railway: set `FIREBLOCKS_PRIVATE_KEY` / `TESTNET_FIREBLOCKS_PRIVATE_KEY` with `\n`-escaped newlines (commit `4a12956`).
- `state.json` is local-only (in `.gitignore`); on Railway the worker starts with empty state and seeds the cursor 10 min back.
- Scheduler timezone is `Asia/Singapore` via `pytz`; do not assume UTC.
