"""Daryl's personal AI/AIX daily-close tracker (built 22 Dec 2026).

One Telegram DM per working day (Mon-Fri, not on SG public holidays) that edits itself
as the day's steps happen. Editing a message doesn't notify, so deadline nudges are
sent as separate short replies to it.

Ticks itself from Fireblocks (every 5 min, 09:00-17:55 SGT):
  - Mint batch per product: CONTRACT_CALL from the mint vault (AI 32, AIX 36), see ascent_report.
  - Swept but not minted: sweeps of the last SWEEP_LOOKBACK_DAYS whose request ID is in no
    completed mint batch (request ID read from the sweep receipt; cached in state).
  - Redemption batches: "Redeem batch" calls (selector 0x4c7cc59b) from the mint vaults.
  - FOMO push: completed transfers from vault 29/33 to OUTFLOW_DEST_ADDRESSES today, and
    whether the vault is back under CLEARED_USDT.
  - Report sent: set by the 16:05 Ascent job.
  - Redemptions (see redemptions.py): pending AI/AIX burn requests read from the fund
    contracts, due dates, vault 30/34 vs estimated USDT owed, settled today.
Ticked by a button: "Doc + CSV to May" and "May emailed Ascent".

Nudges (each once a day): 10:00 redemptions due/overdue, 12:00 mint, 15:50 FOMO heads-up,
16:20 FOMO not pushed, 16:30 FOMO missed / May not sent, 17:00 Ascent email not confirmed.
A new redemption request gets its own DM: a ready-to-copy draft for Nathan with
"Sent to Nathan" / "Not needed" buttons (Daryl decides whether to forward it).

State: state["tracker"] (today's message id, manual ticks, nudges sent),
state["sweep_rid_cache"] (sweep txHash -> request ID; receipts never change) and
state["redemptions"] (scan position, seen request IDs, Nathan drafts). Since 22 Dec 2026 the
state file lives on the Railway volume (/data), so it survives deploys.
"""
import datetime
import html
import logging
import os
import re
from decimal import Decimal

import pytz
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyParameters
from telegram.error import BadRequest, TelegramError

from ascent_report import (
    PRODUCTS, RECEIVING_VAULTS, SWEEP_LOOKBACK_DAYS, RPC_BATCH_SIZE,
    _call_data, decode_mint, fetch_sweeps, fetch_vault_calls, sweep_request_ids,
)
from fireblocks_client import get_vault_balance
from outflow_watch import fetch_outflows, _completed_ms
import redemptions
from sg_calendar import sg_holiday

logger = logging.getLogger(__name__)

SGT = pytz.timezone("Asia/Singapore")
REDEEM_SELECTOR = "0x4c7cc59b"
MINT_LOOKBACK_DAYS = 21       # longer than the sweep lookback, so an old sweep's mint is still seen
CLEARED_USDT = 1              # a receiving vault under this counts as pushed (dust stays behind)
CLASS = {"bAI": "AI", "bAIX": "AIX"}
MANUAL_ITEMS = [("may", "Doc + CSV to May", "16:30"), ("email", "May emailed Ascent", "17:00")]


def _ms(dt: datetime.datetime) -> int:
    return int(dt.timestamp() * 1000)


def _hhmm(ms: int) -> str:
    return datetime.datetime.fromtimestamp(ms / 1000, SGT).strftime("%H:%M")


def collect(sdk, now: datetime.datetime, rid_cache: dict) -> dict:
    """Everything the tracker shows, read from Fireblocks (+ receipts for new sweeps).
    Raises on a Fireblocks/RPC failure; the caller keeps the last good message."""
    now_ms = _ms(now)
    day_start = _ms(SGT.localize(datetime.datetime(now.year, now.month, now.day)))
    out = {"products": {}, "outflows": [], "balances": {}}

    for product, mint_vault, operator_vault, wrapper in PRODUCTS:
        minted_rids, batches, redeems = set(), [], []
        for tx in fetch_vault_calls(sdk, mint_vault, now_ms - MINT_LOOKBACK_DAYS * 86_400_000, now_ms + 1):
            items = decode_mint(tx)
            if items:
                minted_rids |= {it["request_id"] for it in items}
                if tx["createdAt"] >= day_start:
                    batches.append({"name": items[0]["batch"], "time": tx["createdAt"], "items": items})
            elif _call_data(tx).startswith(REDEEM_SELECTOR) and tx["createdAt"] >= day_start:
                redeems.append({"note": tx.get("note") or "Redeem batch", "time": tx["createdAt"]})

        sweeps = fetch_sweeps(sdk, operator_vault, now_ms - SWEEP_LOOKBACK_DAYS * 86_400_000, now_ms + 1)
        todo = [s for s in sweeps if s["tx"]["txHash"] not in rid_cache]
        for i in range(0, len(todo), RPC_BATCH_SIZE):
            rid_cache.update(sweep_request_ids(todo[i:i + RPC_BATCH_SIZE], wrapper))
        amount_by_rid = {rid_cache[s["tx"]["txHash"]]: s for s in sweeps if rid_cache.get(s["tx"]["txHash"]) is not None}

        for b in batches:
            amts = [amount_by_rid[it["request_id"]]["amount"] for it in b["items"] if it["request_id"] in amount_by_rid]
            b["usdt"] = sum(amts, Decimal(0)) if len(amts) == len(b["items"]) else None
        unminted = sorted(
            ({"rid": rid, "amount": s["amount"], "time": s["tx"]["createdAt"]}
             for rid, s in amount_by_rid.items() if rid not in minted_rids),
            key=lambda u: u["rid"])
        out["products"][product] = {"batches": batches, "redeems": redeems, "unminted": unminted,
                                    "day_start": day_start}

    flows = fetch_outflows(sdk, day_start)
    if flows is None:
        raise RuntimeError("Fireblocks outflow read failed")
    out["outflows"] = sorted((_completed_ms(tx), label, tx) for label, tx in flows if _completed_ms(tx) >= day_start)
    for product, vault_id in RECEIVING_VAULTS:
        bal = get_vault_balance(sdk, vault_id, os.getenv("ASSET_ID", "BNB_BSC_USDT"))
        if bal is None:
            raise RuntimeError(f"Fireblocks balance read failed for vault {vault_id}")
        out["balances"][product] = bal
    return out


_last_data: dict = {}  # in memory only: lets a button tap redraw without re-reading Fireblocks


def _pushed(data: dict, product: str) -> list[tuple[int, str]]:
    vault_id = dict(RECEIVING_VAULTS)[product]
    return [(t, str(tx.get("amount"))) for t, _, tx in data["outflows"] if (tx.get("source") or {}).get("id") == vault_id]


def render(day: datetime.date, data: dict, trk: dict, now: datetime.datetime,
           red: dict | None = None, rstate: dict | None = None) -> str:
    e = html.escape
    L = [f"<b>{day:%a %d %b} - AI/AIX daily close</b>", ""]

    L.append("<b>Mint</b> (by 12:00)")
    for product, p in data["products"].items():
        cls = CLASS[product]
        for b in p["batches"]:
            usdt = f"{b['usdt']:,.2f} USDT" if b["usdt"] is not None else "USDT ?"
            L.append(f"[x] {_hhmm(b['time'])} {cls} {e(b['name'])}: {len(b['items'])} item(s), {usdt}")
        due = [u for u in p["unminted"] if u["time"] < p["day_start"]]
        if not p["batches"] and not due:
            L.append(f"[x] {cls}: nothing to mint")
        elif not p["batches"]:
            L.append(f"[ ] {cls}: {len(due)} waiting to be minted")
    for product, p in data["products"].items():
        if p["unminted"]:
            L.append(f"[!] Swept, not minted ({CLASS[product]}), request ID / USDT / swept:")
            L += [f"    {u['rid']}: {u['amount']:,.2f}, "
                  f"{datetime.datetime.fromtimestamp(u['time'] / 1000, SGT):%d %b %H:%M}" for u in p["unminted"]]
    redeems = [(product, r) for product, p in data["products"].items() for r in p["redeems"]]
    if redeems:
        L += ["", "<b>Redeem batches submitted today</b>"]
        L += [f"[x] {_hhmm(r['time'])} {CLASS[product]} {e(r['note'][:60])}" for product, r in redeems]
    if rstate is not None:
        L += redemptions.render_lines(red, rstate, day)

    L += ["", "<b>FOMO push</b> (by 16:30)"]
    for product, vault_id in RECEIVING_VAULTS:
        cls, bal = CLASS[product], data["balances"][product]
        pushes = _pushed(data, product)
        for t, amt in pushes:
            L.append(f"[x] {_hhmm(t)} {cls} pushed {e(amt)} USDT")
        if bal >= CLEARED_USDT:
            L.append(f"[ ] {cls} vault {vault_id}: {bal:,.2f} USDT to push")
        elif not pushes:
            L.append(f"[x] {cls} vault {vault_id}: empty, nothing to push")
        else:
            L.append(f"[x] {cls} vault {vault_id} cleared")

    L += ["", "<b>Ascent</b>"]
    rs = trk.get("report_sent")
    L.append(f"[x] {rs} Report sent (minted.csv)" if rs else "[ ] Report (16:05)")
    for key, label, deadline in MANUAL_ITEMS:
        L.append(_manual_line(key, label, deadline, trk))
    L += ["", f"<i>Updated {now:%H:%M}</i>"]
    return "\n".join(L)


def keyboard(day: datetime.date, trk: dict) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(("Undo: " if trk["manual"].get(key) else "Done: ") + label,
                             callback_data=f"trk|{key}|{day.isoformat()}")
    ] for key, label, _ in MANUAL_ITEMS])


def nudges(now: datetime.datetime, data: dict, trk: dict, red: dict | None = None) -> list[tuple[str, str]]:
    """(key, text) for every nudge due now and not sent yet today."""
    hm = now.strftime("%H:%M")
    out = []
    if hm >= "10:00" and "red_1000" not in trk["nudged"]:
        msg = redemptions.due_nudge(red, now)
        if msg:
            out.append(("red_1000", msg))
    left = {CLASS[p]: data["balances"][p] for p, _ in RECEIVING_VAULTS if data["balances"][p] >= CLEARED_USDT}
    left_txt = ", ".join(f"{c} {b:,.2f}" for c, b in left.items())
    if hm >= "12:00":
        waiting = [CLASS[p] for p, d in data["products"].items()
                   if not d["batches"] and any(u["time"] < d["day_start"] for u in d["unminted"])]
        if waiting:
            out.append(("mint_1100", f"12:00: no mint batch yet for {', '.join(waiting)}. Check with Maker B."))
    if hm >= "15:50" and left:
        out.append(("fomo_1550", f"FOMO push due by 16:30: {left_txt} USDT."))
    if hm >= "16:20" and left:
        out.append(("fomo_1620", f"16:20 and not pushed yet: {left_txt} USDT. Deadline 16:30."))
    if hm >= "16:30" and left:
        out.append(("fomo_1630", f"16:30 FOMO deadline missed: {left_txt} USDT still in the vault(s)."))
    if hm >= "16:30" and not trk["manual"].get("may"):
        out.append(("may_1630", "16:30: Doc + CSV not marked as sent to May. Tap Done when it's sent."))
    if hm >= "17:00" and not trk["manual"].get("email"):
        out.append(("email_1700", "17:00: Ascent email not marked as sent. Check with May."))
    return [(k, t) for k, t in out if k not in trk["nudged"]]


def _today_tracker(state: dict, day: datetime.date) -> dict:
    trk = state.get("tracker")
    if not trk or trk.get("date") != day.isoformat():
        trk = {"date": day.isoformat(), "message_id": None, "manual": {}, "nudged": [], "last_text": ""}
        state["tracker"] = trk
    return trk


async def refresh(bot, sdk, state: dict, chat_id: str, now: datetime.datetime | None = None) -> None:
    import asyncio
    now = now or datetime.datetime.now(SGT)
    day = now.date()
    if now.weekday() >= 5:
        return
    holiday = sg_holiday(day)
    if holiday:
        logger.info(f"Tracker: {day} is an SG public holiday ({holiday}), no tracker")
        return
    trk = _today_tracker(state, day)
    cache = state.setdefault("sweep_rid_cache", {})
    try:
        data = await asyncio.to_thread(collect, sdk, now, cache)
    except Exception as e:
        logger.error(f"Tracker: data read failed, keeping the last message: {e}")
        if not trk.get("read_fail_notified"):
            trk["read_fail_notified"] = True
            await _send(bot, chat_id, trk, f"Tracker couldn't read Fireblocks ({str(e)[:150]}). Check the console; retrying every 5 min.")
        return
    trk["read_fail_notified"] = False

    rstate = state.setdefault("redemptions", {})
    try:
        red = await asyncio.to_thread(redemptions.collect, sdk, rstate, now)
    except Exception as e:
        logger.error(f"Tracker: redemption read failed: {e}")
        red = None
    _last_data[day.isoformat()] = (data, red)

    text = render(day, data, trk, now, red, rstate)
    await _show(bot, chat_id, trk, text, day)
    for key, msg in nudges(now, data, trk, red):
        if await _send(bot, chat_id, trk, msg):
            trk["nudged"].append(key)
    if red is not None:
        await _send_drafts(bot, chat_id, red, rstate)


def _draft_keyboard(did: str, status: str | None) -> InlineKeyboardMarkup:
    if status:
        return InlineKeyboardMarkup([[InlineKeyboardButton("Undo", callback_data=f"red|undo|{did}")]])
    return InlineKeyboardMarkup([[InlineKeyboardButton("Sent to Nathan", callback_data=f"red|sent|{did}"),
                                  InlineKeyboardButton("Not needed", callback_data=f"red|skip|{did}")]])


def _draft_html(d: dict) -> str:
    status = {"sent": f"Marked: sent to Nathan {d.get('at', '')}",
              "skip": f"Marked: not needed {d.get('at', '')}"}.get(d.get("status"), "")
    return (f"<b>Draft for Nathan</b> ({d['product']} redemption {', '.join(map(str, d['ids']))}). "
            f"Tap to copy, or mark it not needed if the cash comes from elsewhere:\n"
            f"<pre>{html.escape(d['text'])}</pre>" + (f"\n<i>{status}</i>" if status else ""))


async def _send_drafts(bot, chat_id: str, red: dict, rstate: dict) -> None:
    drafts = rstate.setdefault("drafts", {})
    for label, reqs in redemptions.new_requests(red, rstate).items():
        ids = [r["id"] for r in reqs]
        did = f"{label}-{ids[0]}-{ids[-1]}"
        d = {"product": label, "ids": ids, "status": None, "at": "",
             "text": redemptions.draft_text(label, reqs, red[label]), "message_id": None}
        try:
            msg = await bot.send_message(chat_id=chat_id, text=_draft_html(d), parse_mode="HTML",
                                         reply_markup=_draft_keyboard(did, None))
            d["message_id"] = msg.message_id
        except TelegramError as e:
            logger.error(f"Tracker: Nathan draft for {did} failed: {e}")
        drafts[did] = d
    # forget drafts whose requests have all been settled
    floor = rstate.get("scan_from", {})
    for did in [k for k, d in drafts.items() if max(d["ids"]) < floor.get(d["product"], 0)]:
        del drafts[did]


async def _show(bot, chat_id: str, trk: dict, text: str, day: datetime.date) -> None:
    body = text.rsplit("\n", 1)[0]  # ignore the "Updated" line when deciding whether to edit
    if trk["message_id"] and body == trk.get("last_text"):
        return
    try:
        if trk["message_id"]:
            await bot.edit_message_text(chat_id=chat_id, message_id=trk["message_id"], text=text,
                                        parse_mode="HTML", reply_markup=keyboard(day, trk))
        else:
            msg = await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=keyboard(day, trk))
            trk["message_id"] = msg.message_id
        trk["last_text"] = body
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            logger.error(f"Tracker: Telegram rejected the update: {e}")
    except TelegramError as e:
        logger.error(f"Tracker: Telegram error: {e}")


async def _send(bot, chat_id: str, trk: dict, text: str) -> bool:
    try:
        reply = ReplyParameters(message_id=trk["message_id"], allow_sending_without_reply=True) if trk.get("message_id") else None
        await bot.send_message(chat_id=chat_id, text=text, reply_parameters=reply)
        return True
    except TelegramError as e:
        logger.error(f"Tracker: nudge failed: {e}")
        return False


async def mark_report_sent(state: dict) -> None:
    now = datetime.datetime.now(SGT)
    _today_tracker(state, now.date())["report_sent"] = now.strftime("%H:%M")


async def handle_callback(bot, sdk, state: dict, query, chat_id: str) -> bool:
    """Button taps on the tracker and the Nathan drafts. Returns True if the update was ours."""
    if not (query.data or "").startswith(("trk|", "red|")):
        return False
    if str(query.from_user.id) != str(chat_id):
        await query.answer("Not yours.")
        return True
    if query.data.startswith("red|"):
        return await _draft_callback(bot, sdk, state, query, chat_id)
    _, key, day = query.data.split("|")
    trk = state.get("tracker")
    if not trk or trk.get("date") != day:
        await query.answer("That's an old tracker.")
        return True
    now = datetime.datetime.now(SGT)
    trk["manual"][key] = None if trk["manual"].get(key) else now.strftime("%H:%M")
    await query.answer("Updated")
    await _redraw(bot, sdk, state, chat_id, now)
    return True


async def _redraw(bot, sdk, state: dict, chat_id: str, now: datetime.datetime) -> None:
    trk = state.get("tracker")
    if not trk or trk.get("date") != now.date().isoformat():
        return
    cached = _last_data.get(now.date().isoformat())
    if cached:
        data, red = cached
        await _show(bot, chat_id, trk, render(now.date(), data, trk, now, red, state.get("redemptions", {})), now.date())
    elif trk.get("last_text") and trk.get("message_id"):
        # No data in memory (just after a restart): patch the manual lines of the last message instead of
        # re-reading Fireblocks (~30 s, and it stalled the button checker). Fixed 22 Dec 2026 after a tap
        # looked slow and the 17:00 nudge still said "not sent".
        await _show(bot, chat_id, trk, _patch_manual(trk["last_text"], trk) + f"\n<i>Updated {now:%H:%M}</i>", now.date())
    else:
        trk["last_text"] = ""
        await refresh(bot, sdk, state, chat_id, now)


def _manual_line(key: str, label: str, deadline: str, trk: dict) -> str:
    t = trk["manual"].get(key)
    return f"[x] {t} {label}" if t else f"[ ] {label} (by {deadline})"


def _patch_manual(body: str, trk: dict) -> str:
    out = []
    for line in body.split("\n"):
        for key, label, deadline in MANUAL_ITEMS:
            if line == f"[ ] {label} (by {deadline})" or re.fullmatch(rf"\[x\] \d\d:\d\d {re.escape(label)}", line):
                line = _manual_line(key, label, deadline, trk)
        out.append(line)
    return "\n".join(out)


async def _draft_callback(bot, sdk, state: dict, query, chat_id: str) -> bool:
    _, action, did = query.data.split("|", 2)
    d = state.get("redemptions", {}).get("drafts", {}).get(did)
    if not d:
        await query.answer("That request has been settled.")
        return True
    now = datetime.datetime.now(SGT)
    d["status"] = None if action == "undo" else action
    d["at"] = "" if action == "undo" else now.strftime("%d %b %H:%M")
    await query.answer("Updated")
    try:
        await bot.edit_message_text(chat_id=chat_id, message_id=query.message.message_id, text=_draft_html(d),
                                    parse_mode="HTML", reply_markup=_draft_keyboard(did, d["status"]))
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            logger.error(f"Tracker: draft edit rejected: {e}")
    if now.weekday() < 5:
        await _redraw(bot, sdk, state, chat_id, now)
    return True
