"""
Daily Ascent subscription report for bAI / bAIX.

Every bAI/bAIX subscription is one sweep: the product's Fireblocks OPERATOR vault
(bAI -> vault 37, bAIX -> vault 38) calls submitOfficialMint (selector 0x806aa235)
on the wrapper contract, which moves the USDT on to the receiving vault (29 / 33).
Fireblocks records only that CONTRACT_CALL (amount 0, gas in BNB) — the USDT
landing in vault 29/33 does NOT appear as a Fireblocks transaction (tested
10 Dec 2026). The USDT amount is the first argument of the call data, which
Fireblocks returns in extraParameters.contractCallData. The wrapper charges no
fee, so that amount IS the investor's deposit amount. No on-chain lookups:

  product         <- which operator vault made the call
  deposit_amount  <- call data word 0 / 1e18
  sweep_tx        <- Fireblocks txHash

Window: [cutoff day - 1 @ 16:00 SGT, cutoff day @ 16:00 SGT), judged by the
sweep's ON-CHAIN block time (what BscScan and the admin console show), not
Fireblocks createdAt, which runs ~15s earlier. Fireblocks gives the block
number; its timestamp is one call to bsc-dataseed (serves blocks of any age).
Sweeps are fetched from Fireblocks with a margin either side, then filtered.
Rows within NEAR_CUTOFF_SECONDS of either boundary are flagged in main.csv.

Writes two files (always both):
  YYYY-MM-DD_bAI_bAIX_ascent.csv  product, deposit_amount, sweep_tx   (external)
  YYYY-MM-DD_bAI_bAIX_main.csv    + chain time, Fireblocks ID, flags  (internal)

Usage:
  python ascent_report.py                       # window ending today 16:00 SGT
  python ascent_report.py --date 2026-12-10     # window ending that day 16:00
  python ascent_report.py --date 2026-12-10 --out /some/dir
"""
import argparse
import csv
import datetime
import os
import time
from decimal import Decimal

import requests
from dotenv import load_dotenv
from fireblocks_sdk import TRANSACTION_STATUS_COMPLETED

from fireblocks_client import load_sdk

load_dotenv()

SGT = datetime.timezone(datetime.timedelta(hours=8))
CUTOFF_HOUR = 16
PAGE = 500

SWEEP_SELECTOR = "0x806aa235"  # submitOfficialMint(uint256 amount, bytes32 id)
FETCH_MARGIN_MS = 10 * 60 * 1000   # widen the Fireblocks query; chain time decides
NEAR_CUTOFF_SECONDS = 120
BLOCK_BATCH_SIZE = 50
RECEIPT_RPC_URL = "https://bsc-dataseed.binance.org"

# Sweeps never reported to Ascent. Request IDs 25 and 26 (9 Dec 2026) — Daryl,
# 10 Dec 2026: "ignore ID 25 and 26" (not part of console batch 84).
EXCLUDED_SWEEP_TXS = {
    "0x72f6991d4a2dd5d594357462c6ab6883d6c510ef77a02946252255b0dfd4ca0a",
    "0x99134c89a226099b80424e59e05cfdf710d272c19c5f3ee8d108906e89b7e09b",
}

# product label, operator vault (makes the sweep call), wrapper contract
PRODUCTS = [
    ("bAI",  os.getenv("BAI_OPERATOR_VAULT_ACCOUNT_ID", "37"),
     (os.getenv("BAI_WRAPPER_CONTRACT") or "0x526b11c4978c8467ad94f66f2bd6b11a4c027f8d").lower()),
    ("bAIX", os.getenv("BAIX_OPERATOR_VAULT_ACCOUNT_ID", "38"),
     (os.getenv("BAIX_WRAPPER_CONTRACT") or "0x52eac0232920fbc993752f660c156344ae4838ee").lower()),
]


def previous_weekday(d: datetime.date) -> datetime.date:
    d -= datetime.timedelta(days=1)
    while d.weekday() >= 5:  # Sat/Sun
        d -= datetime.timedelta(days=1)
    return d


def window_for(cutoff_date: datetime.date) -> tuple[int, int]:
    """Previous weekday 16:00 -> cutoff_date 16:00 SGT (Monday's window starts Friday 16:00).
    Public holidays are not skipped."""
    end = datetime.datetime(cutoff_date.year, cutoff_date.month, cutoff_date.day, CUTOFF_HOUR, tzinfo=SGT)
    p = previous_weekday(cutoff_date)
    start = datetime.datetime(p.year, p.month, p.day, CUTOFF_HOUR, tzinfo=SGT)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def fetch_operator_calls(sdk, vault_id: str, start_ms: int, end_ms: int) -> list[dict]:
    """Completed txs from operator vault_id with start_ms <= createdAt < end_ms, paging newest-first."""
    seen, out, before = set(), [], end_ms
    while True:
        batch = sdk.get_transactions(
            after=start_ms - 1, before=before, status=TRANSACTION_STATUS_COMPLETED,
            limit=PAGE, source_type="VAULT_ACCOUNT", source_id=str(vault_id),
        )
        for tx in batch:
            if tx["id"] in seen:
                continue
            seen.add(tx["id"])
            if start_ms <= tx.get("createdAt", 0) < end_ms:
                out.append(tx)
        if len(batch) < PAGE:
            break
        before = min(tx["createdAt"] for tx in batch)  # next page: older than the oldest seen
    return sorted(out, key=lambda t: t["createdAt"])


def sweep_amount(tx: dict) -> Decimal | None:
    """USDT amount from submitOfficialMint call data, or None if tx isn't a sweep."""
    data = ((tx.get("extraParameters") or {}).get("contractCallData") or "").lower()
    if not data.startswith(SWEEP_SELECTOR) or len(data) < 10 + 64:
        return None
    return Decimal(int(data[10:74], 16)) / Decimal(10**18)


def block_times(block_numbers: set[int]) -> dict[int, int]:
    """Block number -> unix seconds, via batched JSON-RPC calls.

    bsc-dataseed rejects batches over ~100 calls (every entry comes back as an
    error with id null; hit on 11 Dec 2026 with 103 sweep blocks), so batches
    are capped at BLOCK_BATCH_SIZE and any block still missing is retried alone.
    """
    out: dict[int, int] = {}
    blocks = sorted(block_numbers)
    for i in range(0, len(blocks), BLOCK_BATCH_SIZE):
        chunk = blocks[i:i + BLOCK_BATCH_SIZE]
        reqs = [{"jsonrpc": "2.0", "id": j, "method": "eth_getBlockByNumber", "params": [hex(b), False]}
                for j, b in enumerate(chunk)]
        try:
            resp = requests.post(RECEIPT_RPC_URL, json=reqs, timeout=60)
            resp.raise_for_status()
            body = resp.json()
        except Exception:
            body = []
        for r in body if isinstance(body, list) else []:
            if isinstance(r.get("id"), int) and r.get("result"):
                out[chunk[r["id"]]] = int(r["result"]["timestamp"], 16)
    for b in blocks:
        if b in out:
            continue
        for _ in range(3):
            try:
                resp = requests.post(RECEIPT_RPC_URL, json={"jsonrpc": "2.0", "id": 1,
                                     "method": "eth_getBlockByNumber", "params": [hex(b), False]}, timeout=20)
                result = resp.json().get("result")
                if result:
                    out[b] = int(result["timestamp"], 16)
                    break
            except Exception:
                pass
            time.sleep(1)
        else:
            raise RuntimeError(f"block {b} not returned by {RECEIPT_RPC_URL}")
    return out


def build_rows(sdk, cutoff_date: datetime.date) -> list[dict]:
    start_ms, end_ms = window_for(cutoff_date)
    candidates = []
    for product, vault_id, wrapper in PRODUCTS:
        for tx in fetch_operator_calls(sdk, vault_id, start_ms - FETCH_MARGIN_MS, end_ms + FETCH_MARGIN_MS):
            amount = sweep_amount(tx)
            if tx.get("operation") != "CONTRACT_CALL" or amount is None:
                continue
            if (tx.get("txHash") or "").lower() in EXCLUDED_SWEEP_TXS:
                continue
            candidates.append((product, vault_id, wrapper, amount, tx))

    times = block_times({int(tx["blockInfo"]["blockHeight"]) for *_, tx in candidates})
    rows = []
    for product, vault_id, wrapper, amount, tx in candidates:
        chain_ts = times[int(tx["blockInfo"]["blockHeight"])]
        if not (start_ms // 1000 <= chain_ts < end_ms // 1000):
            continue
        near = min(abs(chain_ts - start_ms // 1000), abs(chain_ts - end_ms // 1000)) <= NEAR_CUTOFF_SECONDS
        target = (tx.get("destinationAddress") or "").lower()
        rows.append({
            "product": product,
            "deposit_amount": f"{amount:.6f}",
            "sweep_tx": tx.get("txHash", ""),
            "sweep_time_sgt": datetime.datetime.fromtimestamp(chain_ts, SGT).strftime("%Y-%m-%d %H:%M:%S"),
            "fireblocks_id": tx.get("id", ""),
            "operator_vault": vault_id,
            "near_cutoff": "YES - check console batch" if near else "",
            # A sweep call to anything other than the product's wrapper is flagged, not dropped.
            "to_wrapper": "yes" if target == wrapper else f"NO - {target}",
        })
    return sorted(rows, key=lambda r: r["sweep_time_sgt"])


def write_files(rows: list[dict], cutoff_date: datetime.date, out_dir: str) -> tuple[str, str]:
    os.makedirs(out_dir, exist_ok=True)
    stem = os.path.join(out_dir, f"{cutoff_date.isoformat()}_bAI_bAIX")
    ascent_path, main_path = f"{stem}_ascent.csv", f"{stem}_main.csv"
    with open(ascent_path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["product", "deposit_amount", "sweep_tx"])
        for r in rows:
            w.writerow([r["product"], r["deposit_amount"], r["sweep_tx"]])
    with open(main_path, "w", newline="") as f:
        fields = ["product", "deposit_amount", "sweep_tx", "sweep_time_sgt", "fireblocks_id",
                  "operator_vault", "near_cutoff", "to_wrapper"]
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    return ascent_path, main_path


# Receiving vaults (where the USDT sits until it's pushed to FOMO), for the balance cross-check.
RECEIVING_VAULTS = [("bAI", os.getenv("BAI_WRAPPER_VAULT_ACCOUNT_ID", "29")),
                    ("bAIX", os.getenv("BAIX_WRAPPER_VAULT_ACCOUNT_ID", "33"))]


def format_summary(rows: list[dict], cutoff_date: datetime.date, balances: dict[str, float], test: bool = False) -> str:
    start_ms, end_ms = window_for(cutoff_date)
    fmt = lambda ms: datetime.datetime.fromtimestamp(ms / 1000, SGT).strftime("%a %d %b %H:%M")
    lines = []
    if test:
        lines.append("[TEST — not a live report]")
    lines += [f"bAI / bAIX subscriptions", f"{fmt(start_ms)} -> {fmt(end_ms)} SGT", ""]
    total = Decimal(0)
    for product, _, _ in PRODUCTS:
        sub = [r for r in rows if r["product"] == product]
        amt = sum((Decimal(r["deposit_amount"]) for r in sub), Decimal(0))
        total += amt
        lines.append(f"{product}: {amt:,.6f} USDT ({len(sub)})")
    lines += [f"Total to push to FOMO: {total:,.6f} USDT", ""]
    if balances:
        lines.append("Vault balances now (cross-check):")
        for product, vault_id in RECEIVING_VAULTS:
            bal = balances.get(product)
            lines.append(f"  {product} vault {vault_id}: " + (f"{bal:,.6f} USDT" if bal is not None else "couldn't read, check the console"))
    near = [r for r in rows if r["near_cutoff"]]
    if near:
        lines.append(f"{len(near)} sweep(s) within 2 min of a cutoff — check the console batch (see main.csv).")
    odd = [r for r in rows if r["to_wrapper"] != "yes"]
    if odd:
        lines.append(f"{len(odd)} sweep call(s) not to the wrapper — check main.csv.")
    lines.append("Files: ascent.csv (send to Ascent), main.csv (internal).")
    return "\n".join(lines)


def get_balances(sdk) -> dict[str, float]:
    asset = os.getenv("ASSET_ID", "BNB_BSC_USDT")
    out = {}
    for product, vault_id in RECEIVING_VAULTS:
        try:
            out[product] = float(sdk.get_vault_account_asset(vault_id, asset).get("total", 0) or 0)
        except Exception:
            out[product] = None  # shown as "couldn't read", not 0
    return out


async def send_report(bot, sdk, cutoff_date: datetime.date, chat_id: str, out_dir: str, test: bool = False) -> None:
    """Build both CSVs for the window ending cutoff_date 16:00 and DM them with the FOMO total."""
    import asyncio
    rows = await asyncio.to_thread(build_rows, sdk, cutoff_date)
    balances = await asyncio.to_thread(get_balances, sdk)
    ascent, main = write_files(rows, cutoff_date, out_dir)
    await bot.send_message(chat_id=chat_id, text=format_summary(rows, cutoff_date, balances, test))
    for path in (ascent, main):
        with open(path, "rb") as f:
            await bot.send_document(chat_id=chat_id, document=f, filename=os.path.basename(path))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--date", help="cutoff date YYYY-MM-DD (window ends 16:00 SGT that day); default today")
    p.add_argument("--out", help="output folder; default ../projects/ascent-daily-submission/<date>")
    p.add_argument("--send", metavar="CHAT_ID", help="also DM the summary + files to this Telegram chat")
    p.add_argument("--test", action="store_true", help="mark the Telegram message as a test")
    a = p.parse_args()
    cutoff = datetime.date.fromisoformat(a.date) if a.date else datetime.datetime.now(SGT).date()
    out = a.out or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "projects",
                                "ascent-daily-submission", cutoff.isoformat())

    sdk = load_sdk(os.getenv("FIREBLOCKS_API_KEY"), os.getenv("FIREBLOCKS_PRIVATE_KEY_PATH"))
    if a.send:
        import asyncio
        from telegram import Bot
        asyncio.run(send_report(Bot(token=os.getenv("BOT_TOKEN")), sdk, cutoff, a.send, out, a.test))
        print(f"sent to {a.send}")
    else:
        rows = build_rows(sdk, cutoff)
        ascent, main = write_files(rows, cutoff, out)
        total = sum(Decimal(r["deposit_amount"]) for r in rows)
        by_product = {p: sum(1 for r in rows if r["product"] == p) for p, _, _ in PRODUCTS}
        print(f"{len(rows)} subscriptions {by_product}, total {total:,.6f} USDT")
        print(ascent)
        print(main)
