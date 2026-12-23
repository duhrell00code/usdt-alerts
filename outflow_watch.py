"""Lark alert when funds leave the bAI / bAIX receiving vaults (29 / 33) for a watched address.

Fireblocks logs these outflows because the vault itself sends them (unlike the USDT
that lands in 29/33 via the wrapper, which Fireblocks never records). The job asks
Fireblocks for COMPLETED transactions whose source is each watched vault, keeps the
ones whose destination address is in OUTFLOW_DEST_ADDRESSES, and posts one Lark card
per transaction.

Fireblocks' `after` filter is by createdAt, so a withdrawal created before the last
poll but completed after it would slip past a plain cursor. Instead each poll looks
back OUTFLOW_LOOKBACK_HOURS and dedupes by Fireblocks tx id (state["outflow_alerted"]).
Only transactions completed after state["outflow_watch_since_ms"] are alerted, so a
fresh start doesn't replay old history.

CLI (run with Railway creds, see HANDOFF.md):
  python outflow_watch.py --dry-run [--hours 168] [--all-destinations]
      list matching outflows, send nothing
  python outflow_watch.py --test
      send a sample card to the Lark group
"""
import argparse
import asyncio
import datetime
import html
import logging
import os
import time
from decimal import Decimal, InvalidOperation
from typing import Optional

import pytz
from fireblocks_sdk import TRANSACTION_STATUS_COMPLETED

from config import (
    LARK_OUTFLOW_WEBHOOK_URL,
    LARK_OUTFLOW_SECRET,
    LARK_OUTFLOW_MENTION,
    LARK_OUTFLOW_MESSAGE,
    OUTFLOW_VAULTS,
    OUTFLOW_DEST_ADDRESSES,
    OUTFLOW_LOOKBACK_HOURS,
    MANTLE_ASSET_ID,
    STATE_FILE,
)
from lark_notify import mention_tag, send_card
from state import save_state

logger = logging.getLogger(__name__)

SGT = pytz.timezone("Asia/Singapore")
SEEN_RETENTION_MS = 7 * 86_400_000
EXPLORER_TX_URLS = {MANTLE_ASSET_ID: "https://mantlescan.xyz/tx/"}
DEFAULT_EXPLORER_TX_URL = "https://bscscan.com/tx/"


def short(value: str) -> str:
    """0xfba3...7d2e, the house format for addresses and hashes."""
    if not value or len(value) <= 12:
        return value or ""
    return f"{value[:6]}...{value[-4:]}"


# FOMO Telegram message (22 Dec 2026, Daryl's format, one message per transfer). Sub-account = the FOMO
# account each vault's USDT lands in: AI vault 29 -> 9079, AIX vault 33 -> 7651.
FOMO_TG_CHAT_ID = os.getenv("FOMO_TG_CHAT_ID", "").strip()
FOMO_TG_MENTION = os.getenv("FOMO_TG_MENTION", "CapBridge").strip()  # "@user", "id:123|Name", or plain text
FOMO_SUBACCOUNTS = dict(p.split(":", 1) for p in os.getenv("FOMO_SUBACCOUNTS", "29:9079,33:7651").split(",") if ":" in p)


def _mention_html(spec: str) -> str:
    if spec.startswith("id:"):
        uid, _, name = spec[3:].partition("|")
        return f'<a href="tg://user?id={html.escape(uid.strip())}">{html.escape(name.strip() or "there")}</a>'
    return html.escape(spec)


def _plain_amount(tx: dict) -> str:
    raw = str((tx.get("amountInfo") or {}).get("amount") or tx.get("amount") or "?")
    try:
        d = Decimal(raw)
    except InvalidOperation:
        return raw
    return f"{d:f}".rstrip("0").rstrip(".") if "." in f"{d:f}" else f"{d:f}"


def build_fomo_message(tx: dict) -> Optional[str]:
    """Daryl's FOMO format. None if the source vault has no known sub-account (then nothing is sent)."""
    sub = FOMO_SUBACCOUNTS.get(str((tx.get("source") or {}).get("id", "")))
    tx_hash = tx.get("txHash", "")
    if not sub or not tx_hash:
        return None
    explorer = EXPLORER_TX_URLS.get(tx.get("assetId", ""), DEFAULT_EXPLORER_TX_URL)
    return (f"hi {_mention_html(FOMO_TG_MENTION)}\n\n"
            f"{_plain_amount(tx)} USDT-BSC has been transferred.\n\n"
            f"{explorer}{tx_hash} to be deposited into sub-account ending in <b>{html.escape(sub)}</b>.\n\n"
            f"thank you!")


def _completed_ms(tx: dict) -> int:
    return int(tx.get("lastUpdated") or tx.get("createdAt") or 0)


def fetch_outflows(sdk, after_ms: int, all_destinations: bool = False) -> Optional[list[tuple[str, dict]]]:
    """Return (vault_label, tx) for completed outflows from the watched vaults created
    after after_ms. None if any Fireblocks call failed, so the caller retries."""
    results = []
    for vault_id, vault_label in OUTFLOW_VAULTS.items():
        try:
            txs = sdk.get_transactions(
                after=after_ms,
                status=TRANSACTION_STATUS_COMPLETED,
                source_type="VAULT_ACCOUNT",
                source_id=vault_id,
                limit=200,
            )
        except Exception as e:
            logger.error(f"Outflow watch: Fireblocks error for vault {vault_id}: {e}")
            return None
        for tx in txs:
            dest_addr = (tx.get("destinationAddress") or "").lower()
            if not all_destinations and dest_addr not in OUTFLOW_DEST_ADDRESSES:
                continue
            results.append((vault_label, tx))
    return results


def build_card(vault_label: str, tx: dict) -> dict:
    amount = tx.get("amountInfo", {}).get("amount") or tx.get("amount", "?")
    asset = tx.get("assetId", "")
    source = tx.get("source") or {}
    vault_desc = f"{source.get('name') or vault_label} (vault {source.get('id', '?')})"
    dest = tx.get("destination") or {}
    dest_addr = tx.get("destinationAddress", "")
    dest_desc = short(dest_addr)
    if dest.get("name"):
        dest_desc = f"{dest['name']} ({dest_desc})"
    tx_hash = tx.get("txHash", "")
    completed = datetime.datetime.fromtimestamp(_completed_ms(tx) / 1000, tz=pytz.utc).astimezone(SGT)

    lines = []
    if LARK_OUTFLOW_MESSAGE:
        lines.append(f"**{LARK_OUTFLOW_MESSAGE}**")
    lines += [
        f"**Amount:** {amount} {asset}",
        f"**From:** {vault_desc}",
        f"**To:** {dest_desc}",
        f"**Completed:** {completed.strftime('%d %b %Y %H:%M SGT')}",
    ]
    if tx_hash:
        explorer = EXPLORER_TX_URLS.get(asset, DEFAULT_EXPLORER_TX_URL)
        lines.append(f"**Tx hash:** [{short(tx_hash)}]({explorer}{tx_hash})")
    lines.append(f"**Fireblocks ID:** {tx.get('id', '')}")
    if tx.get("note"):
        lines.append(f"**Note:** {tx['note']}")
    mention = mention_tag(LARK_OUTFLOW_MENTION)
    if mention:
        lines.append(mention)

    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "red",
            "title": {"tag": "plain_text", "content": f"Outflow from {vault_label}: {amount} {asset}"},
        },
        "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}}],
    }


async def poll_outflows(sdk, state: dict, bot=None) -> None:
    now_ms = int(time.time() * 1000)
    since_ms = state["outflow_watch_since_ms"]
    alerted = state["outflow_alerted"]
    fomo_sent = state.setdefault("fomo_tg_sent", {})
    if FOMO_TG_CHAT_ID and "fomo_tg_since_ms" not in state:
        state["fomo_tg_since_ms"] = now_ms  # first run with the chat set: never replay pushes made before it
    lookback_ms = OUTFLOW_LOOKBACK_HOURS * 3_600_000

    outflows = await asyncio.to_thread(fetch_outflows, sdk, now_ms - lookback_ms)
    if outflows is None:
        return  # Fireblocks error; nothing marked, so next cycle retries

    for vault_label, tx in outflows:
        tx_id = tx.get("id")
        if not tx_id or _completed_ms(tx) < since_ms:
            continue
        # FOMO Telegram message, deduped on its own so a Lark failure and a Telegram failure retry separately
        if (bot is not None and FOMO_TG_CHAT_ID and tx_id not in fomo_sent
                and _completed_ms(tx) >= state.get("fomo_tg_since_ms", now_ms)):
            text = build_fomo_message(tx)
            if text:
                try:
                    await bot.send_message(chat_id=FOMO_TG_CHAT_ID, text=text, parse_mode="HTML")
                    fomo_sent[tx_id] = now_ms
                    logger.info(f"Outflow watch: FOMO Telegram message sent for {tx_id}")
                except Exception as e:
                    logger.error(f"Outflow watch: FOMO Telegram send failed for {tx_id}, will retry: {e}")
        if tx_id in alerted:
            continue
        try:
            await asyncio.to_thread(send_card, LARK_OUTFLOW_WEBHOOK_URL, build_card(vault_label, tx), LARK_OUTFLOW_SECRET)
        except Exception as e:
            logger.error(f"Outflow watch: Lark send failed for {tx_id}, will retry: {e}")
            continue
        alerted[tx_id] = now_ms
        logger.info(f"Outflow watch: alerted {tx_id} ({vault_label}, {tx.get('amount')} {tx.get('assetId')})")

    for seen in (alerted, fomo_sent):
        for tx_id, ts in list(seen.items()):
            if now_ms - ts > SEEN_RETENTION_MS:
                del seen[tx_id]
    save_state(STATE_FILE, state)


def _cli() -> None:
    from config import FIREBLOCKS_API_KEY, FIREBLOCKS_PRIVATE_KEY_PATH
    from fireblocks_client import load_sdk

    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--hours", type=int, default=168)
    parser.add_argument("--all-destinations", action="store_true", help="dry-run: list every outflow, not just watched addresses")
    parser.add_argument("--test", action="store_true", help="send a sample card to Lark")
    parser.add_argument("--send", action="store_true", help="dry-run: also post a card for each listed outflow (no state change)")
    parser.add_argument("--fomo-preview", action="store_true", help="dry-run: print the FOMO Telegram text for each outflow")
    args = parser.parse_args()

    if args.test:
        if not LARK_OUTFLOW_WEBHOOK_URL:
            raise SystemExit("LARK_OUTFLOW_WEBHOOK_URL is not set")
        sample = {
            "id": "TEST-0000", "assetId": "USDT_BSC", "amount": 1234.5,
            "source": {"id": next(iter(OUTFLOW_VAULTS), "29"), "name": "TEST VAULT"},
            "destinationAddress": next(iter(OUTFLOW_DEST_ADDRESSES), "0x0000000000000000000000000000000000000000"),
            "txHash": "0x" + "0" * 64, "lastUpdated": int(time.time() * 1000),
            "note": "TEST, please ignore",
        }
        send_card(LARK_OUTFLOW_WEBHOOK_URL, build_card("TEST", sample), LARK_OUTFLOW_SECRET)
        print("Test card sent.")
        return

    sdk = load_sdk(FIREBLOCKS_API_KEY, FIREBLOCKS_PRIVATE_KEY_PATH)
    after = int(time.time() * 1000) - args.hours * 3_600_000
    outflows = fetch_outflows(sdk, after, all_destinations=args.all_destinations)
    if outflows is None:
        raise SystemExit("Fireblocks call failed, see log")
    print(f"{len(outflows)} completed outflow(s) in the last {args.hours}h:")
    for vault_label, tx in sorted(outflows, key=lambda p: _completed_ms(p[1])):
        when = datetime.datetime.fromtimestamp(_completed_ms(tx) / 1000, tz=pytz.utc).astimezone(SGT)
        print(f"  {when:%d %b %H:%M} {vault_label:<14} {tx.get('operation', ''):<14} "
              f"{tx.get('amount')} {tx.get('assetId')} -> {short(tx.get('destinationAddress', ''))} "
              f"({(tx.get('destination') or {}).get('type', '')}) tx {short(tx.get('txHash', ''))}")
        if args.fomo_preview:
            print("    FOMO message:\n      " + (build_fomo_message(tx) or "(none: unknown vault)").replace("\n", "\n      "))
        if args.send:
            send_card(LARK_OUTFLOW_WEBHOOK_URL, build_card(vault_label, tx), LARK_OUTFLOW_SECRET)
            print("    -> sent to Lark")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    _cli()
