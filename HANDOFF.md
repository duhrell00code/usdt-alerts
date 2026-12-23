# Handoff: bAI/bAIX Ascent daily report

> **Pending (Daryl, 22 Dec 2026: "next time"):** `RAIX_REDEMPTION_ASSET_ID` is not set on Railway, so the 16:00 daily check logs "skipping rAIX redemption vault" and never checks it. Set it (plus `RAIX_REDEMPTION_VAULT_ID` / contract if missing) on the `worker` service.
>
> **22 Dec 2026, later:** the daily tracker (`daily_tracker.py`) gained an AI/AIX redemption section (`redemptions.py`, read from the fund contracts) and Nathan drafts; bot state now lives on the Railway volume `/data`. A tap on a tracker button now updates the message instantly from the last text shown (it used to re-read Fireblocks, ~30 s, when the bot had just restarted; on 22 Dec a "May emailed Ascent" tap looked slow and the 17:00 nudge still said "not sent", likely because the tap landed during the 16:50 deploy).

> **21 Dec 2026 update.** The report now lists console **mint batches** (vault 32/36 mint calls, joined to sweeps by request ID), not sweeps by sweep time, so it matches the console. Also that day: the 5-minute poll and the burn watch were retired, the daily check moved to Sun-Fri 16:00, and the sweep reminder now runs every 5 min 16:00-16:25 over rAI/rAIX/AI/AIX. Current behaviour is in `CLAUDE.md`. The notes below are the 10-15 Dec history. Item 3 (holidays) is closed: Daryl wants every job to keep running on holidays. Item 4 (console reconciliation) is closed by the mint-batch report. Item 5 (log level) is done: INFO.

**Date:** 10 to 11 Dec 2026
**Focus:** Daily Ascent submission for bAI/bAIX subscriptions, built into `fireblocks-monitor`

## Where things stand (11 Dec, ~16:25 SGT)

- **`ascent_report.py` fix.** The 16:05 job failed on 11 Dec. The fix was pushed in `503822f`, bundled with another session's Lark outflow watch work, and went live on Railway on 15 Dec at 10:52 SGT. 15 Dec 16:05 is the first scheduled run on the fixed code. *Updated 15 Dec 2026.*
- Today's report was run by hand and DM'd to Daryl about 15 minutes late.
  - Counts: bAI 103, bAIX 0.
  - Total to push to FOMO: **24,084.779661 USDT**.
  - Files: `../projects/ascent-daily-submission/2026-12-11/`.
- **bAIX at 0 is unverified.** Nobody has confirmed whether that's real. Check operator vault 38 if Daryl expected bAIX subscriptions.

## How the flow works

Every subscription is two transactions on BSC:

1. The investor deposits USDT into the wrapper contract.
   - bAI wrapper: `0x526b...7f8d`
   - bAIX wrapper: `0x52EA...38EE`
2. The product's **operator vault** calls `submitOfficialMint(amount, id)` (selector `0x806aa235`), and the wrapper forwards the USDT to the receiving vault.
   - bAI: operator vault 37, receiving vault 29.
   - bAIX: operator vault 38, receiving vault 33.

Fireblocks records only step 2. It shows up as a CONTRACT_CALL with amount 0, and the real amount is word 0 of `extraParameters.contractCallData`. The USDT landing in vaults 29/33 **never appears as a Fireblocks transaction**. The report is built from the operator vaults' contract calls for that reason.

The wrapper is free, so sweep amount = deposit amount.

## What got built

| Piece | What it does |
|---|---|
| `ascent_report.py` | Builds the report from the Fireblocks API.<br>Window: previous weekday 16:00 to today 16:00 SGT, by on-chain block time.<br>Flags rows within 2 min of a cutoff.<br>Hard-excludes request IDs 25/26.<br>CLI: `--date`, `--out`, `--send CHAT_ID`, `--test`. |
| `bot.py` job `ascent_daily_report` | Runs Mon-Fri at 16:05 SGT.<br>DMs Daryl (`REPORT_DM_CHAT_ID=51816086`) the FOMO total, the vault 29/33 balances and two CSVs.<br>On error it DMs a FAILED message instead. |
| `wrapper_trace.py`, `test_wrapper_trace.py` | Traces a sweep back to the investor's wallet. **On request only**, never in the daily files. |
| Burn-watch fix (`418e24a`, `1291d53`) | The cursor no longer advances past a failed RPC scan.<br>Scans stop 200 blocks behind head (publicnode backends were seen 77 blocks apart). |
| Mantle made optional (`dd9b045`) | Mantle isn't in use. |
| `../projects/ascent-daily-submission/README.md` | The process, the cutoff rule and the daily log. |

The per-subscription Telegram alerts for bAI/bAIX were built and then removed, at Daryl's request.

## Today's failure

- **Cause:** `block_times()` fetched every sweep's block timestamp in a single batch call to bsc-dataseed. bsc-dataseed rejects batches over about 100 calls: every entry comes back as an error with `id: null`. Today had 103 sweeps (10 Dec had 22).
- **Fix:** batches of 50 (`BLOCK_BATCH_SIZE`), then retry any missing block on its own, up to 3 times. Without this, any day with more than about 100 sweeps fails.

## Decisions (Daryl)

- **Always produce two files.**
  - `*_ascent.csv` has `product, deposit_amount, sweep_tx` and goes to Ascent.
  - `*_main.csv` is internal.
  - No investor addresses in either. Tracing happens only on request.
- **No Telegram alerts per subscription.** Only the 16:05 DM with the total and the files.
- **Ignore request IDs 25 and 26** (9 Dec).
- **Cutoff is by on-chain sweep time.** The 15:56:43 deposit on 10 Dec was swept at 22:29:58, so it landed in the 11 Dec file. Daryl leans toward following the Maker B console's cutoff instead. Reconciling against the console was **parked** ("skip that for now").
- **Show addresses and hashes as `0xfba3...7d2e`.** Saved to memory.

## Open items

1. Done 15 Dec: `block_times` fix pushed (`503822f`). Confirm the 15 Dec 16:05 DM arrives with no FAILED message.
2. **Late sweep.** A message to Rick (Chinglish, with BscScan links) asks why the 15:56 deposit wasn't swept until 22:29, and how deposits around the cutoff are handled. No reply recorded yet. In today's window the last sweep was at 15:00:51, and no rows were near the cutoff.
3. The 16:05 job doesn't skip public holidays.
4. Parked: reconciling against the Maker B console. Options were:
   - A: a second 2FA code at 16:05.
   - B: Daryl drops a manual CSV export.
   - C: reuse the 11:00 NAV-bot session the next day.
5. Optional: lower the bot's log level. The DEBUG lines from the 5-second poll flood the Railway logs.
6. `export_workspace.py` and `.claude/` are deliberately left untracked.
7. Possible address-poisoning dust: 0.00002 USDT into vault 29 from `0x8295...135a`. Noted only.

## Useful commands

```bash
# run the report by hand with Railway creds (the local key path doesn't exist on this Mac)
FIREBLOCKS_SDK_SUPPRESS_DEPRECATION_WARNING=1 railway run --service worker -- \
  venv/bin/python ascent_report.py --date YYYY-MM-DD \
  --out ../projects/ascent-daily-submission/YYYY-MM-DD [--send 51816086]

railway logs --service worker | grep -i ascent    # check the 16:05 run
```

RPC gotchas:
- **publicnode:** keeps only about 6h of logs and returns *empty* (not an error) for older ranges. It also returns 403 on old receipts.
- **bsc-dataseed:** serves blocks and receipts of any age and accepts batches of up to about 100 calls, but rejects `eth_getLogs`.

Don't open the CSVs in Excel or Numbers and then save: that drops seconds and decimals.
