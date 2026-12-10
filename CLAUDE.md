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

`get_incoming_transactions` in `fireblocks_client.py` calls `sdk.get_transactions(after=…, status=COMPLETED, limit=50)` and then filters in Python by: matching `assetId`, `destination.type == "VAULT_ACCOUNT"`, `destination.id == vault_account_id`, and optionally `extraParameters.contractAddress` (lowercased). Fireblocks does not filter by destination server-side, hence the client-side pass.

### Multi-chain subscription vaults

`SUBSCRIPTION_VAULTS` in `bot.py` is the single source of truth for every subscription vault — a list of `(label, vault_id, asset_id, contract_address)` tuples, currently rAI/rSTR/rAIX on BSC plus rAI/rAIX on Mantle (USDT0). Both `poll_mainnet_interval` and `daily_mainnet_check` derive their vault lists from it, so adding another chain or fund is a one-line addition, not a multi-spot edit. Two things that had to become chain-aware once a second stablecoin (USDT0) entered the mix, both in `bot.py`:
- **Tx-hash explorer links** — `format_alert` used to hardcode `bscscan.com`. `EXPLORER_TX_URLS` now maps a Fireblocks `assetId` to the right block explorer's tx-URL prefix (Mantle → `mantlescan.xyz`), falling back to BscScan for everything else.
- **Daily summary totals** — `daily_mainnet_check` used to sum every subscription vault's amount into one blended "Total" line, which only worked because every vault shared the same asset (USDT). It now keys the total by `assetId`, so USDT and USDT0 get separate total lines instead of being added together as if they were the same currency.

### Burn-request watch (on-chain, not Fireblocks)

Redemptions start with an investor calling `requestBurn(uint256)` directly on the asset's `FundController` smart contract on BSC (rAI/rSTR/rAIX each have their own — the contract *is* the token, ERC20 + fund logic combined). Neither side of that call touches a Fireblocks-owned address, so it is structurally invisible to `sdk.get_transactions()` — confirmed by testing a real rAIX redemption tx. `get_burn_requests` in `fireblocks_client.py` watches for it directly via BSC JSON-RPC `eth_getLogs`, filtering on the `BurnRequested(uint256 indexed requestId, address indexed user, uint256 burnAmount)` event's topic0 (`TOPIC0_BURN_REQUESTED`, a hardcoded constant — see the comment above it for how it was derived via `web3_sha3`, no crypto library needed). Note `BSC_RPC_URL` (`bsc-dataseed.binance.org`, used by the unrelated `get_nav_value`) rejects `eth_getLogs` outright ("limit exceeded") — the burn watch uses a separate `BURN_WATCH_RPC_URL` (`bsc-rpc.publicnode.com`) instead, chunked into `BURN_WATCH_MAX_RANGE_BLOCKS`-sized windows since free-tier nodes only retain a shallow non-archive log-scanning window. After `requestBurn`, DMZ's actual settle/payout process is manual (sell backing ETF, onramp USDT, settle the burn) — the bot does not track that; it only reminds once `BURN_REMINDER_DAYS` have passed, and the existing Acknowledge/Snooze poll mechanism is how ops dismisses the reminder.

### Wrapper-contract vaults (bAI / bAIX) — added 8 Dec 2026

bAI/bAIX subscriptions reach the vault in two separate BSC txs: (1) the investor calls the wrapper contract (`BAI_WRAPPER_CONTRACT` / `BAIX_WRAPPER_CONTRACT`), which pulls USDT and emits a deposit event with the investor address and a bytes32 ASCII ref like `SUB-1796351883429-0e932b`; (2) Fireblocks calls the wrapper, which sweeps the USDT into the vault and emits a sweep event. Fireblocks only sees hop 2, so its source is the contract, not the investor.

`WRAPPER_VAULTS` in `bot.py` (separate from `SUBSCRIPTION_VAULTS`) drives it. `poll_mainnet_interval` takes each Fireblocks USDT inflow to a wrapper vault and runs `trace_sweep` (`wrapper_trace.py`): confirm from the tx receipt that it's a sweep by that contract (skip if not, which is also how a shared bAI/bAIX vault is split), scan the contract's deposit+sweep logs from `WRAPPER_TRACE_LOOKBACK_BLOCKS` before the sweep, replay them in order and pair each sweep with the oldest unswept deposit of the same amount, else a contiguous batch whose sum matches. **The sweep carries no reference to the deposit** (its bytes32 id isn't a hash of the ref, tx hash, investor or amount, tested), so pairing is by amount; the alert says when it's a batch or untraceable. `daily_mainnet_check` counts wrapper inflows (receipt check only, no trace) as subscription rows.

RPC gotchas found while building this: publicnode keeps ~100k blocks (~12.5h) of logs and returns an **empty result, not an error**, for older ranges (the trace self-checks by requiring its own sweep to appear in the scan); publicnode also 403s on receipts outside that window ("archive requests require a paid plan"), so receipts come from `bsc-dataseed.binance.org` (`RECEIPT_RPC_URL`), which serves any-age receipts but rejects `eth_getLogs`. Event topic0s were taken from real bAIX txs, not an ABI; bAI is assumed to share the contract code (unverified until its first sweep).

### Alert + poll flow

`send_alert_with_poll` sends two Telegram messages: an HTML-formatted alert (`parse_mode="HTML"`, with `<b>SUBSCRIPTIONS</b>` or `<b>REDEMPTIONS</b>` as the first line when `format_alert` is called with a `category`), then a non-anonymous poll with `Acknowledge` / `Snooze` options. Dynamic content in the alert is run through `html.escape` because of the HTML parse mode. The poll ID is stored in `state["pending_polls"]`. Snooze resets `sent_at`; the 30-min re-alert path **deletes the old poll entry then re-sends a fresh alert+poll** (it does not edit the existing poll).

State mutations happen inside scheduler jobs and are all single-threaded under asyncio — no locking. Each job calls `save_state` before returning.

## Deployment notes

- Railway: set `FIREBLOCKS_PRIVATE_KEY` / `TESTNET_FIREBLOCKS_PRIVATE_KEY` with `\n`-escaped newlines (commit `4a12956`).
- `state.json` is local-only (in `.gitignore`); on Railway the worker starts with empty state and seeds the cursor 10 min back.
- Scheduler timezone is `Asia/Singapore` via `pytz`; do not assume UTC.
