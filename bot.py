import asyncio
import datetime
import html
import logging
import time
from typing import Optional
import pytz

from telegram import Bot
from telegram.error import TelegramError
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from config import (
    BOT_TOKEN,
    CHAT_ID,
    FIREBLOCKS_API_KEY,
    FIREBLOCKS_PRIVATE_KEY_PATH,
    RAI_VAULT_ACCOUNT_ID,
    ASSET_ID,
    CONTRACT_ADDRESS,
    RAI_REDEMPTION_VAULT_ACCOUNT_ID,
    RAI_REDEMPTION_ASSET_ID,
    RAI_REDEMPTION_CONTRACT_ADDRESS,
    RAIX_VAULT_ACCOUNT_ID,
    RAIX_CONTRACT_ADDRESS,
    RAIX_REDEMPTION_VAULT_ACCOUNT_ID,
    RAIX_REDEMPTION_ASSET_ID,
    RAIX_REDEMPTION_CONTRACT_ADDRESS,
    MANTLE_ASSET_ID,
    MANTLE_CONTRACT_ADDRESS,
    RAI_MANTLE_VAULT_ACCOUNT_ID,
    RAIX_MANTLE_VAULT_ACCOUNT_ID,
    DUST_THRESHOLD_USDT,
    REPORT_DM_CHAT_ID,
    LARK_OUTFLOW_WEBHOOK_URL,
    OUTFLOW_DEST_ADDRESSES,
    OUTFLOW_VAULTS,
    TESTNET_API_KEY,
    TESTNET_PRIVATE_KEY_PATH,
    TESTNET_VAULT_ACCOUNT_ID,
    TESTNET_ASSET_ID,
    TESTNET_NOTIFICATIONS_ENABLED,
    POLL_INTERVAL_SECONDS,
    STATE_FILE,
)
from fireblocks_client import (
    load_sdk,
    get_incoming_transactions,
    get_vault_balance,
)
from state import load_state, save_state
from ascent_report import send_report as send_ascent_report, RECEIVING_VAULTS
from outflow_watch import poll_outflows
import daily_tracker

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(message)s",
    level=logging.INFO,  # was DEBUG: the 5-second poll-answer check flooded the Railway logs
)
# httpx logs full request URLs, which contain the Telegram bot token
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

RENOTIFY_SECONDS = 1800  # 30 minutes
SWEEP_THRESHOLD_USDT = 99  # a vault at or above this still needs sweeping to FOMO

# Every subscription vault polled by daily_mainnet_check (rSTR dropped 21 Dec 2026).
# Adding a new chain/vault is a one-line addition here — nothing else needs touching.
# Rows with no vault ID or asset ID are dropped (Mantle is optional).
SUBSCRIPTION_VAULTS = [
    row for row in [
        ("rAI",           RAI_VAULT_ACCOUNT_ID,         ASSET_ID,        CONTRACT_ADDRESS),
        ("rAIX",          RAIX_VAULT_ACCOUNT_ID,        ASSET_ID,        RAIX_CONTRACT_ADDRESS),
        ("rAI (Mantle)",  RAI_MANTLE_VAULT_ACCOUNT_ID,  MANTLE_ASSET_ID, MANTLE_CONTRACT_ADDRESS),
        ("rAIX (Mantle)", RAIX_MANTLE_VAULT_ACCOUNT_ID, MANTLE_ASSET_ID, MANTLE_CONTRACT_ADDRESS),
    ] if row[1] and row[2]
]

# Tx-hash explorer link varies by chain — keyed by Fireblocks assetId. Falls back to
# BscScan, correct for every asset tracked before Mantle was added.
EXPLORER_TX_URLS = {
    MANTLE_ASSET_ID: "https://mantlescan.xyz/tx/",
}
DEFAULT_EXPLORER_TX_URL = "https://bscscan.com/tx/"


def format_alert(tx: dict, category: Optional[str] = None, testnet: bool = False) -> str:
    amount = html.escape(str(tx.get("amount", "?")))
    asset = html.escape(tx.get("assetId", ""))
    tx_hash = html.escape(tx.get("txHash", ""))
    tx_id = html.escape(str(tx.get("id", "")))
    source_name = html.escape((tx.get("source") or {}).get("name", "unknown"))
    source_address = html.escape(tx.get("sourceAddress", ""))

    label = "💰 Incoming transfer received!" if not testnet else "🧪 [TESTNET] Incoming transfer received!"
    lines = []
    if category:
        lines.append(f"<b>{html.escape(category)}</b>")
    ts_ms = tx.get("createdAt") or tx.get("lastUpdated")
    if ts_ms:
        sgt = pytz.timezone("Asia/Singapore")
        dt = datetime.datetime.fromtimestamp(ts_ms / 1000, tz=pytz.utc).astimezone(sgt)
        date_str = dt.strftime("%d %b %Y %H:%M SGT")
    else:
        date_str = None

    lines.extend([
        label,
        f"Amount:  {amount} {asset}",
    ])
    if date_str:
        lines.append(f"Date:    {date_str}")
    lines.append(f"From:    {source_name}")
    if source_address:
        lines.append(f"Address: {source_address}")
    if tx_hash:
        explorer_url = EXPLORER_TX_URLS.get(tx.get("assetId"), DEFAULT_EXPLORER_TX_URL)
        lines.append(f'Tx hash: <a href="{explorer_url}{tx_hash}">{tx_hash}</a>')
    lines.append(f"Fireblocks ID: {tx_id}")
    lines.append("@daryllty")
    return "\n".join(lines)


def format_amount_table(txs: list[dict]) -> str:
    lines = []
    total = 0.0
    asset = ""
    for tx in txs:
        amt = float(tx.get("amount") or 0)
        asset = html.escape(tx.get("assetId", ""))
        total += amt
        lines.append(f"  {amt:,.2f} {asset}")
    lines.append(f"  {'─' * 22}")
    lines.append(f"  <b>Total: {total:,.2f} {asset}</b>")
    return "\n".join(lines)


POLL_OPTIONS_DEFAULT = ["✅ Acknowledge"]


async def send_alert_with_poll(
    bot: Bot, alert_text: str, state: dict,
    renotify_seconds: int = RENOTIFY_SECONDS,
    options: list[str] = None,
) -> None:
    if options is None:
        options = POLL_OPTIONS_DEFAULT
    await bot.send_message(chat_id=CHAT_ID, text=alert_text, parse_mode="HTML")
    poll_msg = await bot.send_poll(
        chat_id=CHAT_ID,
        question="Tap to acknowledge this alert.",
        options=options,
        is_anonymous=False,
    )
    poll_id = poll_msg.poll.id
    state["pending_polls"][poll_id] = {
        "sent_at": int(time.time()),
        "alert_text": alert_text,
        "renotify_seconds": renotify_seconds,
        "options": options,
    }
    logger.info(f"Poll sent: {poll_id}")


async def poll_fireblocks(
    bot: Bot,
    sdk,
    state: dict,
    vault_account_id: str,
    asset_id: str,
    contract_address: str,
    state_key: str,
    category: Optional[str] = None,
    testnet: bool = False,
) -> None:
    now_ms = int(time.time() * 1000)
    after_ms = state[state_key]
    label = "testnet" if testnet else "mainnet"

    logger.info(f"Polling Fireblocks ({label}) for transactions after {after_ms} ...")
    txs = get_incoming_transactions(sdk, vault_account_id, asset_id, after_ms, contract_address)
    if txs is None:
        logger.warning(f"Fireblocks ({label}) poll failed; cursor kept at {after_ms} for retry")
        return

    if txs:
        logger.info(f"Found {len(txs)} new {label} transaction(s)")
    for tx in txs:
        try:
            alert_text = format_alert(tx, category=category, testnet=testnet)
            await send_alert_with_poll(bot, alert_text, state)
        except TelegramError as e:
            logger.error(f"Failed to send alert for tx {tx.get('id')}: {e}")

    state[state_key] = now_ms
    save_state(STATE_FILE, state)


async def _chatid_command(bot: Bot, msg) -> None:
    """/chatid in any chat the bot is in: DMs Daryl that chat's ID and any people mentioned in the message
    (for FOMO_TG_CHAT_ID / FOMO_TG_MENTION). Never replies in the group itself. Other messages are ignored."""
    if not REPORT_DM_CHAT_ID or not (msg.text or "").startswith("/chatid"):
        return
    if str(msg.from_user.id if msg.from_user else "") != str(REPORT_DM_CHAT_ID):
        return
    lines = [f"Chat: {msg.chat.title or msg.chat.type}", f"Chat ID: {msg.chat.id}"]
    for ent in msg.entities or []:
        if ent.type == "text_mention" and ent.user:
            lines.append(f"Mention: {ent.user.full_name} -> FOMO_TG_MENTION=id:{ent.user.id}|{ent.user.first_name}")
        elif ent.type == "mention":
            lines.append(f"Mention: {msg.text[ent.offset:ent.offset + ent.length]} (username)")
    try:
        await bot.send_message(chat_id=REPORT_DM_CHAT_ID, text="\n".join(lines))
    except TelegramError as e:
        logger.error(f"/chatid reply failed: {e}")


async def check_unacknowledged_polls(bot: Bot, state: dict, sdk=None) -> None:
    """The bot's only getUpdates reader: poll answers, and the daily tracker's buttons."""
    try:
        updates = await bot.get_updates(
            offset=state["update_offset"],
            allowed_updates=["poll_answer", "callback_query", "message"],
        )
    except TelegramError as e:
        logger.error(f"Failed to fetch updates: {e}")
        return

    for update in updates:
        state["update_offset"] = update.update_id + 1
        if update.message:
            await _chatid_command(bot, update.message)
            continue
        if update.callback_query and REPORT_DM_CHAT_ID:
            try:
                await daily_tracker.handle_callback(bot, sdk, state, update.callback_query, REPORT_DM_CHAT_ID)
            except TelegramError as e:
                logger.error(f"Tracker button failed: {e}")
            continue
        if not update.poll_answer:
            continue
        poll_id = update.poll_answer.poll_id
        option_ids = update.poll_answer.option_ids
        if poll_id not in state["pending_polls"]:
            continue
        if 0 in option_ids:  # Acknowledge / Transferred
            del state["pending_polls"][poll_id]
            logger.info(f"Poll {poll_id} acknowledged")
            await bot.send_message(chat_id=CHAT_ID, text="✅ Acknowledged by @daryllty")
        elif 1 in option_ids:  # Delay — reset timer, re-nag after renotify_seconds
            state["pending_polls"][poll_id]["sent_at"] = int(time.time())
            logger.info(f"Poll {poll_id} delayed — resetting nag timer")

    # Re-alert for any poll unacknowledged or snoozed past its nag interval
    now = int(time.time())
    for poll_id, poll_data in list(state["pending_polls"].items()):
        if now - poll_data["sent_at"] >= poll_data.get("renotify_seconds", RENOTIFY_SECONDS):
            logger.info(f"Poll {poll_id} unacknowledged after 30min — re-sending alert")
            try:
                del state["pending_polls"][poll_id]
                await send_alert_with_poll(
                    bot, poll_data["alert_text"], state,
                    renotify_seconds=poll_data.get("renotify_seconds", RENOTIFY_SECONDS),
                    options=poll_data.get("options"),
                )
            except TelegramError as e:
                logger.error(f"Failed to re-send alert: {e}")

    save_state(STATE_FILE, state)


SGT = pytz.timezone("Asia/Singapore")
DAILY_CHECK_HOUR = 16


def daily_check_window_start(now: datetime.datetime) -> int:
    """Start of the daily check's window, in ms: the previous run day at 16:00 SGT.
    The check runs Sun-Fri, so Sunday looks back to Friday 16:00 (covers Saturday).
    Worked out from the clock, not a saved cursor: Railway wipes state.json on every
    deploy, and a reset cursor only looks back 10 minutes (21 Dec 2026)."""
    day = now.astimezone(SGT).date() - datetime.timedelta(days=1)
    if day.weekday() == 5:  # Saturday: no run, go back to Friday
        day -= datetime.timedelta(days=1)
    start = SGT.localize(datetime.datetime(day.year, day.month, day.day, DAILY_CHECK_HOUR))
    return int(start.timestamp() * 1000)


async def daily_mainnet_check(bot: Bot, sdk, state: dict) -> None:
    """Sun-Fri 16:00 SGT: one summary + one Acknowledge poll for every rAI/rAIX
    subscription (BSC + Mantle) and redemption since the previous run day 16:00.
    Replaced the 5-minute per-transaction alerts on 21 Dec 2026 (Daryl)."""
    after_ms = daily_check_window_start(datetime.datetime.now(SGT))
    logger.info(f"Daily mainnet check — window from {after_ms}")

    subscription_results = []  # (label, txs), one entry per SUBSCRIPTION_VAULTS row
    for label, vault_id, asset_id, contract_addr in SUBSCRIPTION_VAULTS:
        txs = get_incoming_transactions(sdk, vault_id, asset_id, after_ms, contract_addr, min_amount=DUST_THRESHOLD_USDT)
        subscription_results.append((label, txs))

    rai_redemption_txs = get_incoming_transactions(
        sdk, RAI_REDEMPTION_VAULT_ACCOUNT_ID, RAI_REDEMPTION_ASSET_ID,
        after_ms, RAI_REDEMPTION_CONTRACT_ADDRESS,
    )

    raix_redemption_txs = []
    if RAIX_REDEMPTION_ASSET_ID:
        raix_redemption_txs = get_incoming_transactions(
            sdk, RAIX_REDEMPTION_VAULT_ACCOUNT_ID, RAIX_REDEMPTION_ASSET_ID,
            after_ms, RAIX_REDEMPTION_CONTRACT_ADDRESS,
        )
    else:
        logger.info("Daily mainnet check — skipping rAIX redemption vault (RAIX_REDEMPTION_ASSET_ID not set)")

    # Never send "all clear" when a vault couldn't be checked (13-14 Dec 2026 freeze
    # produced a false all-clear).
    failed = [label for label, txs in subscription_results if txs is None]
    if rai_redemption_txs is None:
        failed.append("rAI redemption")
    if raix_redemption_txs is None:
        failed.append("rAIX redemption")
    if failed:
        logger.error(f"Daily mainnet check: Fireblocks failed for {failed}; no summary sent")
        try:
            await bot.send_message(
                chat_id=CHAT_ID,
                text=(
                    f"Daily vault check FAILED: couldn't read Fireblocks for {', '.join(failed)}. "
                    "This is NOT an all clear. Check the vaults in the Fireblocks console.\n@daryllty"
                ),
            )
        except TelegramError as e:
            logger.error(f"Failed to send daily check failure notice: {e}")
        return

    subscription_txs = [tx for _, txs in subscription_results for tx in txs]
    redemption_txs = rai_redemption_txs + raix_redemption_txs
    if subscription_txs or redemption_txs:
        sub_breakdown = ", ".join(f"{label}={len(txs)}" for label, txs in subscription_results)
        logger.info(
            f"Found {len(subscription_txs)} subscription(s) ({sub_breakdown}), "
            f"{len(redemption_txs)} redemption(s) (rAI={len(rai_redemption_txs)})"
        )

    total = len(subscription_txs) + len(redemption_txs)
    try:
        if total:
            parts = [
                f"✅ Daily vault check — {len(subscription_txs)} subscription(s), "
                f"{len(redemption_txs)} redemption(s)\n"
            ]
            if subscription_txs:
                sub_lines = []
                # Keyed by assetId, not blended into one number — subscription vaults now
                # span more than one stablecoin (USDT on BSC, USDT0 on Mantle), and summing
                # different assets into a single total would misrepresent the amount.
                asset_totals: dict[str, float] = {}
                for vault_label, txs in subscription_results:
                    if txs:
                        vault_total = sum(float(tx.get("amount") or 0) for tx in txs)
                        asset = html.escape(txs[0].get("assetId", ""))
                        asset_totals[asset] = asset_totals.get(asset, 0.0) + vault_total
                        sub_lines.append(f"  {vault_label}: {vault_total:,.2f} {asset}")
                sub_lines.append(f"  {'─' * 22}")
                for asset, total_amt in asset_totals.items():
                    sub_lines.append(f"  <b>Total ({asset}): {total_amt:,.2f}</b>")
                parts.append("<b>SUBSCRIPTIONS</b>\n" + "\n".join(sub_lines))
            if redemption_txs:
                parts.append(f"<b>REDEMPTIONS</b>\n{format_amount_table(redemption_txs)}")
            parts.append("@daryllty")
            await send_alert_with_poll(bot, "\n\n".join(parts), state)
        else:
            await bot.send_message(
                chat_id=CHAT_ID,
                text="✅ Polled the vault — no new incoming funds today.\n\nAll clear, relax for today!\n\n@daryllty",
            )
        logger.info(f"Daily summary sent (subs={len(subscription_txs)}, redemptions={len(redemption_txs)})")
    except TelegramError as e:
        logger.error(f"Failed to send daily summary: {e}")
    save_state(STATE_FILE, state)  # keeps the summary's pending poll for the 30-min re-alert


# Vaults the sweep reminder watches (rSTR dropped, AI/AIX added 21 Dec 2026).
SWEEP_VAULTS = [("rAI", RAI_VAULT_ACCOUNT_ID), ("rAIX", RAIX_VAULT_ACCOUNT_ID)] + [
    ("AI" if product == "bAI" else "AIX", vault_id) for product, vault_id in RECEIVING_VAULTS
]


async def send_sweep_reminder(bot: Bot, sdk, state: dict) -> None:
    """Mon-Fri every 5 min, 16:00-16:25 SGT. Reads the balances fresh each run and posts
    only while a vault still holds >= SWEEP_THRESHOLD_USDT, so it stops by itself once
    everything is swept to FOMO. No poll: the next run is the nag (Daryl, 21 Dec 2026)."""
    balances = await asyncio.gather(*[
        asyncio.to_thread(get_vault_balance, sdk, vault_id, ASSET_ID) for _, vault_id in SWEEP_VAULTS
    ])
    results = [(label, vault_id, bal) for (label, vault_id), bal in zip(SWEEP_VAULTS, balances)]
    today = datetime.datetime.now(SGT).date().isoformat()

    unread = [label for label, _, bal in results if bal is None]
    if unread:
        logger.error(f"Sweep reminder: couldn't read balances for {unread}")
        if state.get("sweep_unread_notified") != today:  # once a day, not every 5 min
            try:
                await bot.send_message(
                    chat_id=CHAT_ID,
                    text=f"@daryllty Sweep reminder couldn't read the {', '.join(unread)} vault balance(s) from Fireblocks. Check them in the console before 16:25.",
                )
                state["sweep_unread_notified"] = today
                save_state(STATE_FILE, state)
            except TelegramError as e:
                logger.error(f"Failed to send sweep reminder failure notice: {e}")

    due = [(label, vault_id, bal) for label, vault_id, bal in results if bal is not None and bal >= SWEEP_THRESHOLD_USDT]
    if not due:
        logger.info(f"Sweep reminder: nothing to sweep ({', '.join(f'{l}={b}' for l, _, b in results)})")
        return
    lines = ["@daryllty Sweep funds -> FOMO", ""]
    lines += [f"{label} vault {vault_id}: {bal:,.6f} {ASSET_ID}" for label, vault_id, bal in due]
    lines += ["", "Checking again in 5 min until 16:25."]
    try:
        await bot.send_message(chat_id=CHAT_ID, text="\n".join(lines))
        logger.info(f"Sweep reminder sent ({', '.join(f'{l}={b}' for l, _, b in due)})")
    except TelegramError as e:
        logger.error(f"Failed to send sweep reminder: {e}")


async def send_daily_ascent_report(bot: Bot, sdk, state: dict) -> None:
    """Mon–Fri 16:05 SGT: DM the bAI/bAIX console mint batches completed in the window
    that closed at 16:00, as minted.csv + main.csv (see ascent_report.py). Files are
    written to a temp dir; the DM is the record."""
    import tempfile
    today = datetime.datetime.now(pytz.timezone("Asia/Singapore")).date()
    try:
        with tempfile.TemporaryDirectory() as out_dir:
            await send_ascent_report(bot, sdk, today, REPORT_DM_CHAT_ID, out_dir)
        logger.info(f"Ascent report sent for window ending {today} 16:00")
        await daily_tracker.mark_report_sent(state)
        await daily_tracker.refresh(bot, sdk, state, REPORT_DM_CHAT_ID)
        save_state(STATE_FILE, state)
    except Exception as e:
        logger.error(f"Ascent report failed for {today}: {e}")
        try:
            await bot.send_message(chat_id=REPORT_DM_CHAT_ID, text=f"Ascent report FAILED for {today}: {str(e)[:300]}\nRun ascent_report.py manually.")  # plain text: no html.escape (it showed &quot; on 14 Dec)
        except TelegramError:
            pass


async def main():
    bot = Bot(token=BOT_TOKEN)
    me = await bot.get_me()
    logger.info(f"Bot started: @{me.username}")

    sdk = load_sdk(FIREBLOCKS_API_KEY, FIREBLOCKS_PRIVATE_KEY_PATH)
    logger.info("Fireblocks mainnet SDK initialised")


    testnet_sdk = load_sdk(TESTNET_API_KEY, TESTNET_PRIVATE_KEY_PATH, env_var="TESTNET_FIREBLOCKS_PRIVATE_KEY")
    logger.info("Fireblocks testnet SDK initialised")

    state = load_state(STATE_FILE)
    logger.info(f"State loaded, pending polls={len(state['pending_polls'])}")

    scheduler = AsyncIOScheduler(job_defaults={"misfire_grace_time": 60})

    sgt = pytz.timezone("Asia/Singapore")
    # The 5-minute per-transaction poll (mainnet_interval_poll) was retired 21 Dec 2026:
    # this one daily summary covers the same vaults (Daryl).
    scheduler.add_job(
        daily_mainnet_check,
        # Not "sun-fri": APScheduler weeks run mon=0..sun=6, so that range is backwards and crashes startup.
        CronTrigger(day_of_week="mon-fri,sun", hour=DAILY_CHECK_HOUR, minute=0, timezone=sgt),
        kwargs={"bot": bot, "sdk": sdk, "state": state},
        id="fireblocks_poll_mainnet",
        misfire_grace_time=1800,
    )
    if TESTNET_NOTIFICATIONS_ENABLED:
        scheduler.add_job(
            poll_fireblocks,
            "interval",
            seconds=POLL_INTERVAL_SECONDS,
            kwargs={
                "bot": bot, "sdk": testnet_sdk, "state": state,
                "vault_account_id": TESTNET_VAULT_ACCOUNT_ID, "asset_id": TESTNET_ASSET_ID,
                "contract_address": None, "state_key": "testnet_last_checked_ms",
                "category": "SUBSCRIPTIONS", "testnet": True,
            },
            id="fireblocks_poll_testnet",
            next_run_time=datetime.datetime.now() + datetime.timedelta(seconds=5),
        )
    else:
        logger.info("Testnet notifications disabled — skipping testnet poll job")
    scheduler.add_job(
        check_unacknowledged_polls,
        "interval",
        seconds=5,
        kwargs={"bot": bot, "state": state, "sdk": sdk},
        id="poll_check",
        next_run_time=datetime.datetime.now(),
    )

    scheduler.add_job(
        send_sweep_reminder,
        CronTrigger(day_of_week="mon-fri", hour=16, minute="0-25/5", timezone=sgt),
        kwargs={"bot": bot, "sdk": sdk, "state": state},
        id="sweep_reminder",
    )

    if REPORT_DM_CHAT_ID:
        scheduler.add_job(
            send_daily_ascent_report,
            CronTrigger(day_of_week="mon-fri", hour=16, minute=5, timezone=sgt),
            kwargs={"bot": bot, "sdk": sdk, "state": state},
            id="ascent_daily_report",
            misfire_grace_time=1800,
        )
        logger.info("Ascent daily report: Mon-Fri 16:05 SGT -> DM")

        async def tracker_job():
            await daily_tracker.refresh(bot, sdk, state, REPORT_DM_CHAT_ID)
            save_state(STATE_FILE, state)

        # Daryl's personal daily-close tracker (22 Dec 2026): Mon-Fri, quiet on SG holidays.
        scheduler.add_job(
            tracker_job,
            CronTrigger(day_of_week="mon-fri", hour="9-17", minute="*/5", timezone=sgt),
            id="daily_tracker",
            misfire_grace_time=240,
        )
        logger.info("Daily tracker: Mon-Fri 09:00-17:55 every 5 min -> DM")
    else:
        logger.info("Ascent daily report disabled — REPORT_DM_CHAT_ID not set")

    # Burn-request watch (rAI/rSTR/rAIX requestBurn reminders) retired 21 Dec 2026 (Daryl).

    if LARK_OUTFLOW_WEBHOOK_URL and OUTFLOW_DEST_ADDRESSES:
        # Every minute 16:00-16:45 SGT, Mon-Fri (holidays not skipped). Daryl, 22 Dec 2026: FOMO pushes are never
        # before 16:00; the deadline is 16:30, so 16:45 leaves a buffer (was 16:00-16:30).
        scheduler.add_job(
            poll_outflows,
            CronTrigger(day_of_week="mon-fri", hour=16, minute="0-45", timezone=sgt),
            kwargs={"sdk": sdk, "state": state, "bot": bot},
            id="outflow_watch_poll",
        )
        from outflow_watch import FOMO_TG_CHAT_ID
        logger.info(f"Outflow watch: vaults {', '.join(OUTFLOW_VAULTS)} -> {len(OUTFLOW_DEST_ADDRESSES)} address(es), every minute 16:00-16:45 SGT Mon-Fri, Lark"
                    + (f" + FOMO Telegram chat {FOMO_TG_CHAT_ID}" if FOMO_TG_CHAT_ID else " (FOMO Telegram off: FOMO_TG_CHAT_ID not set)"))
    else:
        logger.info("Outflow watch disabled — LARK_OUTFLOW_WEBHOOK_URL or OUTFLOW_DEST_ADDRESSES not set")

    scheduler.start()

    testnet_status = "enabled" if TESTNET_NOTIFICATIONS_ENABLED else "disabled"
    logger.info(
        "Running. Daily vault check Sun-Fri 16:00 SGT, sweep reminder Mon-Fri 16:00-16:25 every 5 min "
        f"({', '.join(l for l, _ in SWEEP_VAULTS)}), ack check every 5s. Testnet notifications: {testnet_status}."
    )

    try:
        await asyncio.Event().wait()
    except (KeyboardInterrupt, SystemExit):
        logger.info("Shutting down...")
        scheduler.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
