"""
Daily Ascent subscription report for bAI / bAIX: what the admin console MINTED.

Since 21 Dec 2026 the report lists the subscriptions in the console mint batches
completed in the window, so it matches the console batch (e.g. mint_20261218_c6_153a2b)
one for one. It used to list sweeps by sweep time, which never lined up with the
batches: the console mints a day or more after the sweep, whenever Maker B runs it.

Three pieces, all joined by the on-chain request ID (the console's "On-chain request ID"):

1. Mint batch: a Fireblocks CONTRACT_CALL from the fund's mint vault (AI -> vault 32,
   AIX -> vault 36), selector 0x28585f6a, note "Mint batch <name> (...)". Call data is
   (uint256[] requestIds, uint256[] aiAmounts, bytes32[] refs); a ref reads
   "MINT-<batch>-<console row id>". Checked 21 Dec 2026 against mint_20261218_c6_153a2b:
   request IDs 220-224, AI 122.798975 x4 + 122.811135, as on the console.
2. Sweep: the operator vault (bAI -> 37, bAIX -> 38) calls submitOfficialMint(amount, id)
   (selector 0x806aa235) on the wrapper, moving the investor's USDT to vault 29 / 33.
   USDT amount = call data word 0 (the wrapper charges no fee, so it IS the deposit).
3. The link: the sweep's receipt has a wrapper event with topics[1] = the sweep's id
   (call data word 1) and topics[2] = the request ID. Read from bsc-dataseed (serves
   receipts of any age). Checked on 0x9d38...ea79 -> 220 and 0x949e...ff03 -> 224.

Window: mint batches created in [previous weekday 16:00, cutoff day 16:00) SGT, so a
batch minted in the evening or at the weekend lands in the next report. Cancelled and
failed mint calls are ignored (Fireblocks status COMPLETED only). Sweeps are looked
up to SWEEP_LOOKBACK_DAYS before the window.

Writes two files (always both):
  YYYY-MM-DD_bAI_bAIX_minted.csv  product, deposit_amount, sweep_tx   (send to Ascent)
  YYYY-MM-DD_bAI_bAIX_main.csv    + request ID, batch, AI minted, times, IDs  (internal)

Usage:
  python ascent_report.py                       # window ending today 16:00 SGT
  python ascent_report.py --date 2026-12-18     # window ending that day 16:00
  python ascent_report.py --date 2026-12-18 --out /some/dir
"""
import argparse
import csv
import datetime
import os
import re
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
MINT_SELECTOR = "0x28585f6a"   # console mint batch: (uint256[] requestIds, uint256[] amounts, bytes32[] refs)
SWEEP_LOOKBACK_DAYS = 14       # a sweep can be minted days later (15 Dec bAIX sweeps -> 17 Dec batch)
RPC_BATCH_SIZE = 50            # bsc-dataseed rejects JSON-RPC batches over ~100 calls (11 Dec 2026)
RECEIPT_RPC_URL = "https://bsc-dataseed.binance.org"

# label, mint vault (console mint batches), operator vault (sweeps), wrapper contract
PRODUCTS = [
    ("bAI",  os.getenv("BAI_MINT_VAULT_ACCOUNT_ID", "32"), os.getenv("BAI_OPERATOR_VAULT_ACCOUNT_ID", "37"),
     (os.getenv("BAI_WRAPPER_CONTRACT") or "0x526b11c4978c8467ad94f66f2bd6b11a4c027f8d").lower()),
    ("bAIX", os.getenv("BAIX_MINT_VAULT_ACCOUNT_ID", "36"), os.getenv("BAIX_OPERATOR_VAULT_ACCOUNT_ID", "38"),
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


def fetch_vault_calls(sdk, vault_id: str, start_ms: int, end_ms: int) -> list[dict]:
    """Completed txs from vault_id with start_ms <= createdAt < end_ms, paging newest-first."""
    seen, out, before = set(), [], end_ms
    while True:
        batch = sdk.get_transactions(
            after=start_ms - 1, before=before, status=TRANSACTION_STATUS_COMPLETED,
            limit=PAGE, source_type="VAULT_ACCOUNT", source_id=str(vault_id),
        )
        new = 0
        for tx in batch:
            if tx["id"] in seen:
                continue
            seen.add(tx["id"])
            new += 1
            if start_ms <= tx.get("createdAt", 0) < end_ms:
                out.append(tx)
        if len(batch) < PAGE or not new:
            break
        before = min(tx["createdAt"] for tx in batch)  # next page: older than the oldest seen
    return sorted(out, key=lambda t: t["createdAt"])


def _call_data(tx: dict) -> str:
    return ((tx.get("extraParameters") or {}).get("contractCallData") or "").lower()


def _words(data: str) -> list[str]:
    body = data[10:]
    return [body[i:i + 64] for i in range(0, len(body), 64)]


def decode_mint(tx: dict) -> list[dict] | None:
    """Items of a console mint batch call, or None if tx isn't one."""
    data = _call_data(tx)
    if tx.get("operation") != "CONTRACT_CALL" or not data.startswith(MINT_SELECTOR):
        return None
    w = _words(data)

    def array(offset_word: int) -> list[str]:
        start = int(w[offset_word], 16) // 32
        n = int(w[start], 16)
        return w[start + 1:start + 1 + n]

    ids, amounts, refs = array(0), array(1), array(2)
    if not (len(ids) == len(amounts) == len(refs)):
        raise RuntimeError(f"mint tx {tx.get('txHash')}: array lengths differ ({len(ids)}/{len(amounts)}/{len(refs)})")
    m = re.search(r"Mint batch (\S+)", tx.get("note") or "")
    items = []
    for rid, amt, ref in zip(ids, amounts, refs):
        ref_text = bytes.fromhex(ref).rstrip(b"\0").decode("ascii", "replace")  # "MINT-<batch>-<row id>"
        items.append({
            "request_id": int(rid, 16),
            "ai_minted": Decimal(int(amt, 16)) / Decimal(10**18),
            "batch": m.group(1) if m else ref_text.removeprefix("MINT-").rsplit("-", 1)[0],
            "console_id": ref_text.rsplit("-", 1)[-1],
            "mint_tx": tx.get("txHash", ""),
            "mint_time_ms": tx.get("createdAt", 0),
        })
    return items


def sweep_info(tx: dict) -> tuple[Decimal, str] | None:
    """(USDT amount, sweep id) from submitOfficialMint call data, or None if tx isn't a sweep."""
    data = _call_data(tx)
    if tx.get("operation") != "CONTRACT_CALL" or not data.startswith(SWEEP_SELECTOR) or len(data) < 10 + 128:
        return None
    w = _words(data)
    return Decimal(int(w[0], 16)) / Decimal(10**18), "0x" + w[1]


def _rpc_batch(method: str, params: list[list]) -> list:
    """Run one JSON-RPC method over many param sets against bsc-dataseed. Batches of
    RPC_BATCH_SIZE, then anything missing is retried alone up to 3 times."""
    out: list = [None] * len(params)
    for i in range(0, len(params), RPC_BATCH_SIZE):
        chunk = params[i:i + RPC_BATCH_SIZE]
        reqs = [{"jsonrpc": "2.0", "id": i + j, "method": method, "params": p} for j, p in enumerate(chunk)]
        try:
            resp = requests.post(RECEIPT_RPC_URL, json=reqs, timeout=60)
            resp.raise_for_status()
            body = resp.json()
        except Exception:
            body = []
        for r in body if isinstance(body, list) else []:
            if isinstance(r.get("id"), int) and r.get("result"):
                out[r["id"]] = r["result"]
    for k, p in enumerate(params):
        if out[k] is not None:
            continue
        for _ in range(3):
            try:
                resp = requests.post(RECEIPT_RPC_URL, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": p}, timeout=20)
                result = resp.json().get("result")
                if result:
                    out[k] = result
                    break
            except Exception:
                pass
            time.sleep(1)
        else:
            raise RuntimeError(f"{method} {p} not returned by {RECEIPT_RPC_URL}")
    return out


def block_times(block_numbers: set[int]) -> dict[int, int]:
    """Block number -> unix seconds."""
    blocks = sorted(block_numbers)
    results = _rpc_batch("eth_getBlockByNumber", [[hex(b), False] for b in blocks])
    return {b: int(r["timestamp"], 16) for b, r in zip(blocks, results)}


def sweep_request_ids(sweeps: list[dict], wrapper: str) -> dict[str, int | None]:
    """sweep txHash -> request ID (None if the receipt has no matching wrapper event),
    from each sweep's receipt (wrapper event: topics[1] = sweep id, topics[2] = request ID)."""
    receipts = _rpc_batch("eth_getTransactionReceipt", [[s["tx"]["txHash"]] for s in sweeps])
    out: dict[str, int | None] = {}
    for s, receipt in zip(sweeps, receipts):
        out[s["tx"]["txHash"]] = None
        if receipt.get("status") != "0x1":
            continue
        for log in receipt.get("logs", []):
            t = log.get("topics", [])
            if log.get("address", "").lower() == wrapper and len(t) >= 3 and t[1].lower() == s["sweep_id"]:
                out[s["tx"]["txHash"]] = int(t[2], 16)
                break
    return out


def request_ids_for(sweeps: list[dict], wrapper: str) -> dict[int, dict]:
    """request ID -> sweep."""
    by_hash = {s["tx"]["txHash"]: s for s in sweeps}
    return {rid: by_hash[h] for h, rid in sweep_request_ids(sweeps, wrapper).items() if rid is not None}


def fetch_sweeps(sdk, operator_vault: str, start_ms: int, end_ms: int) -> list[dict]:
    """Sweep calls from an operator vault, as {tx, amount, sweep_id}."""
    out = []
    for tx in fetch_vault_calls(sdk, operator_vault, start_ms, end_ms):
        info = sweep_info(tx)
        if info:
            out.append({"tx": tx, "amount": info[0], "sweep_id": info[1]})
    return out


def build_rows(sdk, cutoff_date: datetime.date) -> list[dict]:
    start_ms, end_ms = window_for(cutoff_date)
    rows = []
    for product, mint_vault, operator_vault, wrapper in PRODUCTS:
        items = []
        for tx in fetch_vault_calls(sdk, mint_vault, start_ms, end_ms):
            items += decode_mint(tx) or []
        if not items:
            continue

        sweeps = fetch_sweeps(sdk, operator_vault, start_ms - SWEEP_LOOKBACK_DAYS * 86_400_000, end_ms)

        # Newest sweeps first, a chunk at a time, until every minted request ID is found.
        wanted = {it["request_id"] for it in items}
        by_request: dict[int, dict] = {}
        sweeps.sort(key=lambda s: s["tx"]["createdAt"], reverse=True)
        for i in range(0, len(sweeps), RPC_BATCH_SIZE):
            by_request.update(request_ids_for(sweeps[i:i + RPC_BATCH_SIZE], wrapper))
            if wanted <= by_request.keys():
                break

        matched = [by_request[it["request_id"]] for it in items if it["request_id"] in by_request]
        times = block_times({int(s["tx"]["blockInfo"]["blockHeight"]) for s in matched})
        fmt = lambda sec: datetime.datetime.fromtimestamp(sec, SGT).strftime("%Y-%m-%d %H:%M:%S")
        for it in items:
            s = by_request.get(it["request_id"])
            target = ((s or {}).get("tx", {}).get("destinationAddress") or "").lower()
            rows.append({
                "product": product,
                "deposit_amount": f"{s['amount']:.6f}" if s else "",
                "sweep_tx": s["tx"].get("txHash", "") if s else "",
                "request_id": it["request_id"],
                "console_id": it["console_id"],
                "mint_batch": it["batch"],
                "ai_minted": f"{it['ai_minted']:.6f}",
                "sweep_time_sgt": fmt(times[int(s["tx"]["blockInfo"]["blockHeight"])]) if s else "",
                "mint_time_sgt": fmt(it["mint_time_ms"] // 1000),
                "mint_tx": it["mint_tx"],
                "sweep_fireblocks_id": s["tx"].get("id", "") if s else "",
                "operator_vault": operator_vault,
                # Flagged, not dropped: a minted request with no sweep found, or a sweep not to the wrapper.
                "check": ("NO SWEEP FOUND" if not s else ("" if target == wrapper else f"sweep not to wrapper: {target}")),
            })
    return sorted(rows, key=lambda r: (r["product"], r["request_id"]))


MAIN_FIELDS = ["product", "deposit_amount", "sweep_tx", "request_id", "console_id", "mint_batch", "ai_minted",
               "sweep_time_sgt", "mint_time_sgt", "mint_tx", "sweep_fireblocks_id", "operator_vault", "check"]


def write_files(rows: list[dict], cutoff_date: datetime.date, out_dir: str) -> tuple[str, str]:
    os.makedirs(out_dir, exist_ok=True)
    stem = os.path.join(out_dir, f"{cutoff_date.isoformat()}_bAI_bAIX")
    ascent_path, main_path = f"{stem}_minted.csv", f"{stem}_main.csv"
    with open(ascent_path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["product", "deposit_amount", "sweep_tx"])
        for r in rows:
            if r["sweep_tx"]:  # unmatched requests stay out of the Ascent file; they're flagged in the DM
                w.writerow([r["product"], r["deposit_amount"], r["sweep_tx"]])
    with open(main_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=MAIN_FIELDS)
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
    lines += ["bAI / bAIX minted (console batches)", f"{fmt(start_ms)} -> {fmt(end_ms)} SGT", ""]
    total = Decimal(0)
    for product, *_ in PRODUCTS:
        sub = [r for r in rows if r["product"] == product and r["sweep_tx"]]
        amt = sum((Decimal(r["deposit_amount"]) for r in sub), Decimal(0))
        total += amt
        lines.append(f"{product}: {amt:,.6f} USDT ({len(sub)})")
    lines.append(f"Total minted: {total:,.6f} USDT")
    batches: dict[str, list[dict]] = {}
    for r in rows:
        batches.setdefault(r["mint_batch"], []).append(r)
    for name, rs in batches.items():
        amt = sum((Decimal(r["deposit_amount"]) for r in rs if r["sweep_tx"]), Decimal(0))
        lines.append(f"  {name}: {len(rs)} item(s), {amt:,.6f} USDT")
    lines.append("")
    if balances:
        lines.append("Vault balances now (cross-check):")
        for product, vault_id in RECEIVING_VAULTS:
            bal = balances.get(product)
            lines.append(f"  {product} vault {vault_id}: " + (f"{bal:,.6f} USDT" if bal is not None else "couldn't read, check the console"))
    missing = [r for r in rows if not r["sweep_tx"]]
    if missing:
        ids = ", ".join(f"{r['product']} {r['request_id']}" for r in missing)
        lines.append(f"{len(missing)} minted request(s) with NO sweep found, left out of minted.csv: {ids}. Check the console.")
    odd = [r for r in rows if r["check"].startswith("sweep not")]
    if odd:
        lines.append(f"{len(odd)} sweep call(s) not to the wrapper — check main.csv.")
    lines.append("Files: minted.csv (send to Ascent), main.csv (internal).")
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
    """Build both CSVs for the mint batches in the window ending cutoff_date 16:00 and DM them."""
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
        print(format_summary(rows, cutoff, {}))
        print(*write_files(rows, cutoff, out), sep="\n")
