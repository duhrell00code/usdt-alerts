"""AI/AIX redemption requests, read straight from the fund contracts (built 22 Dec 2026).

Each fund contract keeps every burn request on-chain, so nothing depends on event logs
(free BSC nodes keep only ~6h of those) or on the bot having been running:
  nextBurnRequestId()      0xce3bd7e8 -> next request id
  burnRequests(uint256)    0x6406c10c -> (user, payout address, AI amount, USDT paid,
                                          status 0 pending / 1 settled, requested at,
                                          settled at, ref "BURN-<batch>-n")
  nav()                    0xc1590cd7 -> current NAV x 1e18
Checked 22 Dec 2026: request 24 = 127.461288 AI, paid 99.816974 USDT, settled 22 Dec 12:19,
matching the Maker B console.

Payout due date (Daryl, 22 Dec 2026): a request before 16:00 SGT on a business day counts
from that day, otherwise from the next business day; due = that day + 5 business days
(weekends and SG public holidays skipped). Mon 15:00 -> next Mon; Mon 17:00 -> next Tue.
"Due" is the day the burn must be submitted on Maker B, with vault 30 (AI) / 34 (AIX) funded.

USDT owed is an estimate: AI amount x the current NAV. The console uses the execution-date
NAV, so the console figure is the one to fund to; keep a small buffer.
"""
import datetime
import logging
import os
from decimal import Decimal

import pytz

from ascent_report import _rpc_batch
from fireblocks_client import get_vault_balance
from sg_calendar import add_business_days, is_business_day, next_business_day

logger = logging.getLogger(__name__)

SGT = pytz.timezone("Asia/Singapore")
E18 = Decimal(10) ** 18
SEL_NEXT_ID, SEL_REQUEST, SEL_NAV = "0xce3bd7e8", "0x6406c10c", "0xc1590cd7"
DUE_BUSINESS_DAYS = 5
CUTOFF_HOUR = 16
FIRST_SCAN_BACK = 60       # first run reads this many of the latest requests
KEEP_SETTLED_DAYS = 3      # keep re-reading recently settled ones so "settled today" shows

# label, fund contract, redemption (payout) vault
FUNDS = [
    ("AI", os.getenv("AI_FUND_ADDRESS", "0x9ae2aba4e18cccfe5323d01b61e879ac15a547e5"),
     os.getenv("AI_REDEMPTION_VAULT_ID", "30")),
    ("AIX", os.getenv("AIX_FUND_ADDRESS", "0xFE1bdea75202211c2a67992CD75b743B57A20A38"),
     os.getenv("AIX_REDEMPTION_VAULT_ID", "34")),
]


def due_date(requested_ts: int) -> datetime.date:
    dt = datetime.datetime.fromtimestamp(requested_ts, SGT)
    start = dt.date()
    if not (is_business_day(start) and dt.hour < CUTOFF_HOUR):
        start = next_business_day(start)
    return add_business_days(start, DUE_BUSINESS_DAYS)


def _words(hexdata: str) -> list[str]:
    h = hexdata[2:]
    return [h[i:i + 64] for i in range(0, len(h), 64)]


def _call(to: str, data: str) -> list:
    return [{"to": to, "data": data}, "latest"]


def _decode_request(rid: int, result: str) -> dict:
    w = _words(result)
    ref = bytes.fromhex(w[7]).rstrip(b"\0").decode("latin1") if int(w[7], 16) else ""
    return {
        "id": rid,
        "user": "0x" + w[0][-40:],
        "amount": Decimal(int(w[2], 16)) / E18,
        "paid": Decimal(int(w[3], 16)) / E18,
        "status": int(w[4], 16),
        "requested_ts": int(w[5], 16),
        "settled_ts": int(w[6], 16),
        "ref": ref,
    }


def collect(sdk, rstate: dict, now: datetime.datetime) -> dict:
    """Per fund: NAV, payout-vault balance, pending requests (with due date and estimate) and
    requests settled today. Updates rstate["scan_from"]. Raises on an RPC/Fireblocks failure."""
    scan_from = rstate.setdefault("scan_from", {})
    today = now.date()
    out = {}
    for label, fund, vault in FUNDS:
        next_id = int(_rpc_batch("eth_call", [_call(fund, SEL_NEXT_ID)])[0], 16)
        start = scan_from.get(label, max(0, next_id - FIRST_SCAN_BACK))
        ids = list(range(start, next_id))
        results = _rpc_batch("eth_call", [_call(fund, SEL_NAV)] +
                             [_call(fund, SEL_REQUEST + hex(i)[2:].rjust(64, "0")) for i in ids])
        nav = Decimal(int(results[0], 16)) / E18
        # empty slots (id 0 on both funds) come back all zeros: skip them
        reqs = [q for q in (_decode_request(i, r) for i, r in zip(ids, results[1:])) if q["requested_ts"]]

        pending, settled_today, keep = [], [], []
        recent = now.timestamp() - KEEP_SETTLED_DAYS * 86400
        for r in reqs:
            if r["status"] == 0:
                r["due"] = due_date(r["requested_ts"])
                r["est_usdt"] = r["amount"] * nav
                pending.append(r)
                keep.append(r["id"])
            else:
                if r["settled_ts"] >= recent:
                    keep.append(r["id"])
                if r["settled_ts"] and datetime.datetime.fromtimestamp(r["settled_ts"], SGT).date() == today:
                    settled_today.append(r)
        scan_from[label] = min(keep) if keep else next_id

        balance = get_vault_balance(sdk, vault, os.getenv("ASSET_ID", "BNB_BSC_USDT"))
        if balance is None:
            raise RuntimeError(f"Fireblocks balance read failed for vault {vault}")
        out[label] = {"vault": vault, "nav": nav, "balance": Decimal(str(balance)), "next_id": next_id,
                      "pending": pending, "settled_today": settled_today}
    return out


def _d(day: datetime.date) -> str:
    return day.strftime("%a %d %b")


def _t(ts: int, fmt: str = "%d %b %H:%M") -> str:
    return datetime.datetime.fromtimestamp(ts, SGT).strftime(fmt)


def nathan_status(rstate: dict, label: str, rid: int) -> str:
    for d in rstate.get("drafts", {}).values():
        if d["product"] == label and rid in d["ids"]:
            return {"sent": f"told Nathan {d.get('at', '')}".strip(),
                    "skip": "Nathan not needed",
                    None: "Nathan draft waiting"}.get(d.get("status"), "")
    return ""


def render_lines(red: dict | None, rstate: dict, today: datetime.date) -> list[str]:
    L = ["", "<b>Redemptions</b> (burn on Maker B by the due date)"]
    if red is None:
        return L + ["[!] Couldn't read the fund contracts this round; showing nothing rather than guessing."]
    for label, f in red.items():
        owed = sum((r["est_usdt"] for r in f["pending"]), Decimal(0))
        short = owed - f["balance"]
        head = f"{label} vault {f['vault']}: {f['balance']:,.2f} USDT"
        if not f["pending"]:
            L.append(f"[x] {head}, nothing pending")
        else:
            gap = f"short ~{short:,.2f}" if short > 0 else "funded"
            L.append(f"{'[!]' if short > 0 else '[x]'} {head}, owed ~{owed:,.2f} "
                     f"({len(f['pending'])} req, NAV {f['nav']:.6f}), {gap}")
        for r in sorted(f["pending"], key=lambda r: (r["due"], r["id"])):
            mark = "[!]" if r["due"] < today else ("[ ]" if r["due"] == today else "   ")
            when = "OVERDUE " if r["due"] < today else ("DUE TODAY " if r["due"] == today else "")
            extra = nathan_status(rstate, label, r["id"])
            L.append(f"{mark} {r['id']}: {r['amount']:,.2f} {label} ~{r['est_usdt']:,.2f}, "
                     f"{when}due {_d(r['due'])}" + (f" ({extra})" if extra else ""))
        for r in f["settled_today"]:
            L.append(f"[x] {_t(r['settled_ts'], '%H:%M')} {label} {r['id']} paid {r['paid']:,.2f} USDT")
    return L


def due_nudge(red: dict | None, now: datetime.datetime) -> str | None:
    """10:00 message: anything overdue, due today or due the next business day, with funding."""
    if red is None:
        return None
    today = now.date()
    horizon = next_business_day(today)
    parts = []
    for label, f in red.items():
        soon = [r for r in f["pending"] if r["due"] <= horizon]
        if not soon:
            continue
        owed_soon = sum((r["est_usdt"] for r in soon), Decimal(0))
        tags = ", ".join(f"{r['id']} ({'overdue' if r['due'] < today else 'today' if r['due'] == today else 'next day'})"
                         for r in sorted(soon, key=lambda r: r["id"]))
        short = owed_soon - f["balance"]
        fund = (f"vault {f['vault']} has {f['balance']:,.2f}, short ~{short:,.2f}" if short > 0
                else f"vault {f['vault']} has {f['balance']:,.2f}, enough")
        parts.append(f"{label}: {tags}. ~{owed_soon:,.2f} USDT; {fund}.")
    if not parts:
        return None
    return "Redemptions due (submit burn on Maker B once funded):\n" + "\n".join(parts)


def new_requests(red: dict, rstate: dict) -> dict[str, list[dict]]:
    """Pending requests not seen before, per product. The first ever run only records what's
    there (no drafts for the backlog)."""
    known = rstate.setdefault("known", {})
    first_run = not rstate.get("seeded")
    out = {}
    for label, f in red.items():
        seen = set(known.get(label, []))
        fresh = [r for r in f["pending"] if r["id"] not in seen]
        if fresh and not first_run:
            out[label] = fresh
        floor = rstate["scan_from"].get(label, 0)
        known[label] = sorted(i for i in seen | {r["id"] for r in f["pending"]} if i >= floor)
    rstate["seeded"] = True
    return out


def draft_text(label: str, reqs: list[dict], f: dict) -> str:
    est = sum((r["est_usdt"] for r in reqs), Decimal(0))
    due = min(r["due"] for r in reqs)
    items = ", ".join(f"{r['id']} ({r['amount']:,.2f} {label}, requested {_t(r['requested_ts'])})" for r in reqs)
    return (f"Hi Nathan, new {label} redemption request(s): {items}. "
            f"Estimated payout about {est:,.2f} USDT at the current NAV of {f['nav']:.6f}. "
            f"Please sell ETFs for about {est:,.2f} USDT so the {label} redemption vault is funded "
            f"by {_d(due)}.")
