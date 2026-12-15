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
    RSTR_VAULT_ACCOUNT_ID,
    RSTR_CONTRACT_ADDRESS,
    RSTR_REDEMPTION_CONTRACT_ADDRESS,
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
    BURN_WATCH_RPC_URL,
    BURN_REMINDER_DAYS,
    BURN_WATCH_LOOKBACK_BLOCKS,
    BURN_WATCH_MAX_RANGE_BLOCKS,
    BURN_RENOTIFY_SECONDS,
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
    get_current_block_number,
    get_burn_requests,
)
from state import load_state, save_state
from ascent_report import send_report as send_ascent_report
from outflow_watch import poll_outflows

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(message)s",
    level=logging.DEBUG,
)
# httpx logs full request URLs, which contain the Telegram bot token
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

RENOTIFY_SECONDS = 1800  # 30 minutes
BURN_WATCH_HEAD_LAG_BLOCKS = 200  # ~90s; publicnode backends were seen 77 blocks apart (10 Dec 2026)
SWEEP_RENOTIFY_SECONDS = 300  # 5-minute nag — sweep window is 16:00–16:25 SGT

# Every subscription vault polled by both poll_mainnet_interval and daily_mainnet_check.
# Adding a new chain/vault is a one-line addition here — nothing else needs touching.
# Rows with no vault ID or asset ID are dropped (Mantle is optional and currently unused).
SUBSCRIPTION_VAULTS = [
    row for row in [
        ("rAI",           RAI_VAULT_ACCOUNT_ID,         ASSET_ID,        CONTRACT_ADDRESS),
        ("rSTR",          RSTR_VAULT_ACCOUNT_ID,        ASSET_ID,        RSTR_CONTRACT_ADDRESS),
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
POLL_OPTIONS_SWEEP = ["✅ Transferred", "⏰ Delay"]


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


FIREBLOCKS_FAIL_ALERT_CYCLES = 3  # 3 failed 5-min interval polls = 15 min before warning


async def note_fireblocks_health(bot: Bot, state: dict, ok: bool) -> None:
    """Warn the alert chat once when the mainnet interval poll has failed
    FIREBLOCKS_FAIL_ALERT_CYCLES times in a row, and say so when it recovers.
    Added after the 13-14 Dec 2026 API freeze, which went unnoticed for a day."""
    if ok:
        if state.get("fireblocks_fail_alerted"):
            try:
                await bot.send_message(chat_id=CHAT_ID, text="Fireblocks API is reachable again. Alerts are back to normal.\n@daryllty")
            except TelegramError as e:
                logger.error(f"Failed to send Fireblocks recovery notice: {e}")
                return
        state["fireblocks_fail_count"] = 0
        state["fireblocks_fail_alerted"] = False
        return
    state["fireblocks_fail_count"] = state.get("fireblocks_fail_count", 0) + 1
    if state["fireblocks_fail_count"] >= FIREBLOCKS_FAIL_ALERT_CYCLES and not state.get("fireblocks_fail_alerted"):
        try:
            await bot.send_message(
                chat_id=CHAT_ID,
                text=(
                    f"Fireblocks API calls have been failing for {state['fireblocks_fail_count'] * 5} min. "
                    "Deposit/redemption alerts, the daily check and the sweep reminder can't run. "
                    "Check the API user (status, IP allowlist) and the Railway logs. "
                    "Nothing is lost: missed transactions are picked up once the API is back.\n@daryllty"
                ),
            )
            state["fireblocks_fail_alerted"] = True
        except TelegramError as e:
            logger.error(f"Failed to send Fireblocks failure warning: {e}")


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


async def poll_mainnet_interval(bot: Bot, sdk, state: dict) -> None:
    now_ms = int(time.time() * 1000)
    after_ms = state["interval_last_checked_ms"]

    vault_checks = [
        (vault_id, asset_id, contract_addr, "SUBSCRIPTIONS")
        for _, vault_id, asset_id, contract_addr in SUBSCRIPTION_VAULTS
    ] + [
        (RAI_REDEMPTION_VAULT_ACCOUNT_ID, RAI_REDEMPTION_ASSET_ID, RAI_REDEMPTION_CONTRACT_ADDRESS, "REDEMPTIONS"),
    ]
    if RAIX_REDEMPTION_ASSET_ID:
        vault_checks.append(
            (RAIX_REDEMPTION_VAULT_ACCOUNT_ID, RAIX_REDEMPTION_ASSET_ID, RAIX_REDEMPTION_CONTRACT_ADDRESS, "REDEMPTIONS")
        )

    # Fetch every vault first. If any call fails, alert nothing and keep the cursor,
    # so the whole window is retried next cycle (no duplicates, nothing skipped).
    fetched = []
    for vault_id, asset_id, contract_addr, category in vault_checks:
        min_amt = DUST_THRESHOLD_USDT if category == "SUBSCRIPTIONS" else 0.0
        txs = get_incoming_transactions(sdk, vault_id, asset_id, after_ms, contract_addr, min_amount=min_amt)
        if txs is None:
            logger.warning(f"Interval poll: Fireblocks call failed for vault {vault_id}; cursor kept at {after_ms}")
            await note_fireblocks_health(bot, state, ok=False)
            save_state(STATE_FILE, state)
            return
        fetched.append((category, txs))
    await note_fireblocks_health(bot, state, ok=True)

    for category, txs in fetched:
        for tx in txs:
            try:
                await send_alert_with_poll(bot, format_alert(tx, category=category), state)
            except TelegramError as e:
                logger.error(f"Interval poll alert error for {tx.get('id')}: {e}")

    state["interval_last_checked_ms"] = now_ms
    save_state(STATE_FILE, state)


async def check_unacknowledged_polls(bot: Bot, state: dict) -> None:
    try:
        updates = await bot.get_updates(
            offset=state["update_offset"],
            allowed_updates=["poll_answer"],
        )
    except TelegramError as e:
        logger.error(f"Failed to fetch updates: {e}")
        return

    for update in updates:
        state["update_offset"] = update.update_id + 1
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


async def daily_mainnet_check(bot: Bot, sdk, state: dict) -> None:
    now_ms = int(time.time() * 1000)
    sub_after_ms = state["last_checked_ms"]

    subscription_results = []  # (label, txs), one entry per SUBSCRIPTION_VAULTS row
    for label, vault_id, asset_id, contract_addr in SUBSCRIPTION_VAULTS:
        logger.info(f"Daily mainnet check — polling {label} subscription vault after {sub_after_ms} ...")
        txs = get_incoming_transactions(sdk, vault_id, asset_id, sub_after_ms, contract_addr, min_amount=DUST_THRESHOLD_USDT)
        subscription_results.append((label, txs))

    logger.info(f"Daily mainnet check — polling rAI redemption vault after {state['rai_redemption_last_checked_ms']} ...")
    rai_redemption_txs = get_incoming_transactions(
        sdk, RAI_REDEMPTION_VAULT_ACCOUNT_ID, RAI_REDEMPTION_ASSET_ID,
        state["rai_redemption_last_checked_ms"], RAI_REDEMPTION_CONTRACT_ADDRESS,
    )

    raix_redemption_txs = []
    if RAIX_REDEMPTION_ASSET_ID:
        logger.info(f"Daily mainnet check — polling rAIX redemption vault after {state['raix_redemption_last_checked_ms']} ...")
        raix_redemption_txs = get_incoming_transactions(
            sdk, RAIX_REDEMPTION_VAULT_ACCOUNT_ID, RAIX_REDEMPTION_ASSET_ID,
            state["raix_redemption_last_checked_ms"], RAIX_REDEMPTION_CONTRACT_ADDRESS,
        )
    else:
        logger.info("Daily mainnet check — skipping rAIX redemption vault (RAIX_REDEMPTION_ASSET_ID not set)")

    # Never send "all clear" when a vault couldn't be checked (13-14 Dec 2026 freeze
    # produced a false all-clear). Cursors stay put so the next check covers the gap.
    failed = [label for label, txs in subscription_results if txs is None]
    if rai_redemption_txs is None:
        failed.append("rAI redemption")
    if raix_redemption_txs is None:
        failed.append("rAIX redemption")
    if failed:
        logger.error(f"Daily mainnet check: Fireblocks failed for {failed}; no summary sent, cursors kept")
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

    state["last_checked_ms"] = now_ms
    state["rai_redemption_last_checked_ms"] = now_ms
    state["raix_redemption_last_checked_ms"] = now_ms
    save_state(STATE_FILE, state)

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


async def send_sweep_reminder(bot: Bot, sdk, state: dict) -> None:
    rai_balance, rstr_balance, raix_balance = await asyncio.gather(
        asyncio.to_thread(get_vault_balance, sdk, RAI_VAULT_ACCOUNT_ID, ASSET_ID),
        asyncio.to_thread(get_vault_balance, sdk, RSTR_VAULT_ACCOUNT_ID, ASSET_ID),
        asyncio.to_thread(get_vault_balance, sdk, RAIX_VAULT_ACCOUNT_ID, ASSET_ID),
    )
    unread = [label for label, bal in [("rAI", rai_balance), ("rSTR", rstr_balance), ("rAIX", raix_balance)] if bal is None]
    if unread:
        logger.error(f"Sweep reminder: couldn't read balances for {unread}")
        try:
            await bot.send_message(
                chat_id=CHAT_ID,
                text=f"@daryllty Sweep reminder couldn't read the {', '.join(unread)} vault balance(s) from Fireblocks. Check them in the console before 16:25.",
            )
        except TelegramError as e:
            logger.error(f"Failed to send sweep reminder failure notice: {e}")
        return
    if rai_balance < 99 and rstr_balance < 99 and raix_balance < 99:
        logger.info(f"Sweep reminder skipped — rAI={rai_balance}, rSTR={rstr_balance}, rAIX={raix_balance}")
        return
    lines = ["@daryllty Sweep funds -> FOMO", ""]
    if rai_balance >= 99:
        lines.append(f"rAI Vault:  {rai_balance} {ASSET_ID}")
    if rstr_balance >= 99:
        lines.append(f"rSTR Vault: {rstr_balance} {ASSET_ID}")
    if raix_balance >= 99:
        lines.append(f"rAIX Vault: {raix_balance} {ASSET_ID}")
    try:
        await send_alert_with_poll(bot, "\n".join(lines), state, renotify_seconds=SWEEP_RENOTIFY_SECONDS, options=POLL_OPTIONS_SWEEP)
        logger.info(f"Sweep reminder sent (rAI={rai_balance}, rSTR={rstr_balance}, rAIX={raix_balance})")
    except TelegramError as e:
        logger.error(f"Failed to send sweep reminder: {e}")


async def send_daily_ascent_report(bot: Bot, sdk) -> None:
    """Mon–Fri 16:05 SGT: DM the bAI/bAIX FOMO total + Ascent/main CSVs for the window
    that closed at 16:00 (see ascent_report.py). Files are written to a temp dir;
    the DM is the record."""
    import tempfile
    today = datetime.datetime.now(pytz.timezone("Asia/Singapore")).date()
    try:
        with tempfile.TemporaryDirectory() as out_dir:
            await send_ascent_report(bot, sdk, today, REPORT_DM_CHAT_ID, out_dir)
        logger.info(f"Ascent report sent for window ending {today} 16:00")
    except Exception as e:
        logger.error(f"Ascent report failed for {today}: {e}")
        try:
            await bot.send_message(chat_id=REPORT_DM_CHAT_ID, text=f"Ascent report FAILED for {today}: {str(e)[:300]}\nRun ascent_report.py manually.")  # plain text: no html.escape (it showed &quot; on 14 Dec)
        except TelegramError:
            pass


# Redemptions start with an investor calling requestBurn() directly on the asset's
# FundController contract on BSC — never touches a Fireblocks vault, so it has to be
# watched on-chain rather than via Fireblocks. Unset addresses are skipped, so adding
# another asset later is a config-only change.
BURN_WATCH_CONTRACTS = {
    label: addr for label, addr in [
        ("rAI", RAI_REDEMPTION_CONTRACT_ADDRESS),
        ("rSTR", RSTR_REDEMPTION_CONTRACT_ADDRESS),
        ("rAIX", RAIX_REDEMPTION_CONTRACT_ADDRESS),
    ] if addr
}


def format_burn_reminder(burn: dict, asset_label: str) -> str:
    request_id = html.escape(str(burn.get("request_id", "")))
    user = html.escape(burn.get("user", ""))
    amount = html.escape(f"{burn.get('amount', 0):,.4f}")
    tx_hash = html.escape(burn.get("tx_hash") or "")
    days_elapsed = (int(time.time() * 1000) - burn["requested_at_ms"]) / 86_400_000

    lines = [
        f"⏳ {html.escape(asset_label)} redemption payout due — requested {days_elapsed:.1f} days ago",
        f"Request ID: {request_id}",
        f"Investor:   {user}",
        f"Amount:     {amount} {html.escape(asset_label)}",
    ]
    if tx_hash:
        lines.append(f'Tx hash: <a href="https://bscscan.com/tx/{tx_hash}">{tx_hash}</a>')
    lines.append("@daryllty")
    return "\n".join(lines)


async def poll_burn_requests(bot: Bot, state: dict) -> None:
    now_ms = int(time.time() * 1000)
    deadline_ms = BURN_REMINDER_DAYS * 86_400_000

    head = get_current_block_number(BURN_WATCH_RPC_URL)
    if head is None:
        logger.error("Burn watch: could not reach BSC RPC, skipping this cycle")
        return
    # The RPC URL load-balances across nodes that can trail each other by a few
    # blocks; scanning up to the reported head can hit "beyond current head".
    safe_head = head - BURN_WATCH_HEAD_LAG_BLOCKS

    for asset_label, contract in BURN_WATCH_CONTRACTS.items():
        cursor = state["burn_watch_cursors"].get(contract)
        if cursor is None:
            cursor = max(safe_head - BURN_WATCH_LOOKBACK_BLOCKS, 0)
        if cursor > safe_head:
            continue  # nothing new yet

        burns = get_burn_requests(
            contract, cursor, to_block=safe_head,
            rpc_url=BURN_WATCH_RPC_URL, max_range_blocks=BURN_WATCH_MAX_RANGE_BLOCKS,
        )
        if burns is None:
            # Scan failed: keep (or seed) the cursor so the same range is retried next cycle.
            state["burn_watch_cursors"][contract] = cursor
            logger.warning(f"Burn watch: {asset_label} scan failed, will retry from block {cursor}")
            continue
        for burn in burns:
            key = f"{contract}:{burn['request_id']}"
            if key not in state["pending_burns"]:
                state["pending_burns"][key] = {
                    **burn, "contract": contract, "asset_label": asset_label, "alerted": False,
                }
                logger.info(f"Burn watch: new requestBurn detected — {asset_label} request {burn['request_id']}")

        state["burn_watch_cursors"][contract] = safe_head + 1

    for key, burn in list(state["pending_burns"].items()):
        if burn.get("alerted"):
            continue
        if now_ms - burn["requested_at_ms"] >= deadline_ms:
            try:
                await send_alert_with_poll(
                    bot, format_burn_reminder(burn, burn["asset_label"]), state,
                    renotify_seconds=BURN_RENOTIFY_SECONDS,
                )
                burn["alerted"] = True
                logger.info(f"Burn watch: T+{BURN_REMINDER_DAYS}d reminder sent for {key}")
            except TelegramError as e:
                logger.error(f"Failed to send burn reminder for {key}: {e}")

    save_state(STATE_FILE, state)


async def main():
    bot = Bot(token=BOT_TOKEN)
    me = await bot.get_me()
    logger.info(f"Bot started: @{me.username}")

    sdk = load_sdk(FIREBLOCKS_API_KEY, FIREBLOCKS_PRIVATE_KEY_PATH)
    logger.info("Fireblocks mainnet SDK initialised")


    testnet_sdk = load_sdk(TESTNET_API_KEY, TESTNET_PRIVATE_KEY_PATH, env_var="TESTNET_FIREBLOCKS_PRIVATE_KEY")
    logger.info("Fireblocks testnet SDK initialised")

    state = load_state(STATE_FILE)
    logger.info(f"Resuming from last_checked_ms={state['last_checked_ms']}, pending polls={len(state['pending_polls'])}")

    scheduler = AsyncIOScheduler(job_defaults={"misfire_grace_time": 60})

    sgt = pytz.timezone("Asia/Singapore")
    scheduler.add_job(
        poll_mainnet_interval,
        "interval",
        seconds=300,
        kwargs={"bot": bot, "sdk": sdk, "state": state},
        id="mainnet_interval_poll",
        next_run_time=datetime.datetime.now() + datetime.timedelta(seconds=10),
    )
    scheduler.add_job(
        daily_mainnet_check,
        CronTrigger(day_of_week="mon-fri", hour=15, minute=30, timezone=sgt),
        kwargs={"bot": bot, "sdk": sdk, "state": state},
        id="fireblocks_poll_mainnet",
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
        kwargs={"bot": bot, "state": state},
        id="poll_check",
        next_run_time=datetime.datetime.now(),
    )

    scheduler.add_job(
        send_sweep_reminder,
        CronTrigger(day_of_week="mon-fri", hour=16, minute=0, timezone=sgt),
        kwargs={"bot": bot, "sdk": sdk, "state": state},
        id="sweep_reminder",
    )

    if REPORT_DM_CHAT_ID:
        scheduler.add_job(
            send_daily_ascent_report,
            CronTrigger(day_of_week="mon-fri", hour=16, minute=5, timezone=sgt),
            kwargs={"bot": bot, "sdk": sdk},
            id="ascent_daily_report",
            misfire_grace_time=1800,
        )
        logger.info("Ascent daily report: Mon-Fri 16:05 SGT -> DM")
    else:
        logger.info("Ascent daily report disabled — REPORT_DM_CHAT_ID not set")

    if BURN_WATCH_CONTRACTS:
        scheduler.add_job(
            poll_burn_requests,
            "interval",
            seconds=300,
            kwargs={"bot": bot, "state": state},
            id="burn_watch_poll",
            next_run_time=datetime.datetime.now() + datetime.timedelta(seconds=20),
        )
    else:
        logger.info("Burn-request watch disabled — no FundController contract addresses configured")

    if LARK_OUTFLOW_WEBHOOK_URL and OUTFLOW_DEST_ADDRESSES:
        # Sweep window only: every minute 16:00-16:30 SGT, Mon-Fri (holidays not skipped).
        scheduler.add_job(
            poll_outflows,
            CronTrigger(day_of_week="mon-fri", hour=16, minute="0-30", timezone=sgt),
            kwargs={"sdk": sdk, "state": state},
            id="outflow_watch_poll",
        )
        logger.info(f"Outflow watch: vaults {', '.join(OUTFLOW_VAULTS)} -> {len(OUTFLOW_DEST_ADDRESSES)} address(es), every minute 16:00-16:30 SGT Mon-Fri, Lark")
    else:
        logger.info("Outflow watch disabled — LARK_OUTFLOW_WEBHOOK_URL or OUTFLOW_DEST_ADDRESSES not set")

    scheduler.start()

    testnet_status = "enabled" if TESTNET_NOTIFICATIONS_ENABLED else "disabled"
    burn_watch_status = f"watching {', '.join(BURN_WATCH_CONTRACTS)}" if BURN_WATCH_CONTRACTS else "disabled"
    logger.info(f"Running. Mainnet interval poll every 5min, daily check Mon-Fri 15:30 SGT, sweep reminder Mon-Fri 16:00 SGT, ack check every 5s, burn-request watch every 5min ({burn_watch_status}). Testnet notifications: {testnet_status}.")

    try:
        await asyncio.Event().wait()
    except (KeyboardInterrupt, SystemExit):
        logger.info("Shutting down...")
        scheduler.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
