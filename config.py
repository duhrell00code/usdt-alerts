import os
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
CHAT_ID = os.getenv("CHAT_ID")

# Mainnet
FIREBLOCKS_API_KEY = os.getenv("FIREBLOCKS_API_KEY")
FIREBLOCKS_PRIVATE_KEY_PATH = os.getenv("FIREBLOCKS_PRIVATE_KEY_PATH")
RAI_VAULT_ACCOUNT_ID = os.getenv("RAI_VAULT_ACCOUNT_ID")
ASSET_ID = os.getenv("ASSET_ID")
CONTRACT_ADDRESS = os.getenv("CONTRACT_ADDRESS", "").lower() or None

# rSTR Vault (mainnet)
RSTR_VAULT_ACCOUNT_ID = os.getenv("RSTR_VAULT_ACCOUNT_ID")
RSTR_CONTRACT_ADDRESS = os.getenv("RSTR_CONTRACT_ADDRESS", "").lower() or None

# rSTR FundController contract — used only by the burn-request watch (no rSTR
# redemption vault-deposit polling exists yet, unlike rAI/rAIX above)
RSTR_REDEMPTION_CONTRACT_ADDRESS = os.getenv("RSTR_REDEMPTION_CONTRACT_ADDRESS", "").lower() or None

# rAI Redemption Vault (mainnet) — receives rAI tokens from investors redeeming
RAI_REDEMPTION_VAULT_ACCOUNT_ID = os.getenv("RAI_REDEMPTION_VAULT_ACCOUNT_ID")
RAI_REDEMPTION_ASSET_ID = os.getenv("RAI_REDEMPTION_ASSET_ID")
RAI_REDEMPTION_CONTRACT_ADDRESS = os.getenv("RAI_REDEMPTION_CONTRACT_ADDRESS", "").lower() or None

# rAIX Subscription Vault (mainnet)
RAIX_VAULT_ACCOUNT_ID = os.getenv("RAIX_VAULT_ACCOUNT_ID")
RAIX_CONTRACT_ADDRESS = os.getenv("RAIX_CONTRACT_ADDRESS", "").lower() or None

# rAIX Redemption Vault (mainnet) — RAIX_REDEMPTION_ASSET_ID optional until token is minted
RAIX_REDEMPTION_VAULT_ACCOUNT_ID = os.getenv("RAIX_REDEMPTION_VAULT_ACCOUNT_ID")
RAIX_REDEMPTION_ASSET_ID = os.getenv("RAIX_REDEMPTION_ASSET_ID")
RAIX_REDEMPTION_CONTRACT_ADDRESS = os.getenv("RAIX_REDEMPTION_CONTRACT_ADDRESS", "").lower() or None

# Mantle chain — USDT0 subscription vaults (rAI and rAIX also collect on Mantle).
# Optional: Mantle is not in use as of 10 Dec 2026; unset = those vaults are skipped.
MANTLE_ASSET_ID = os.getenv("MANTLE_ASSET_ID")
MANTLE_CONTRACT_ADDRESS = os.getenv("MANTLE_CONTRACT_ADDRESS", "").lower() or None
RAI_MANTLE_VAULT_ACCOUNT_ID = os.getenv("RAI_MANTLE_VAULT_ACCOUNT_ID")
RAIX_MANTLE_VAULT_ACCOUNT_ID = os.getenv("RAIX_MANTLE_VAULT_ACCOUNT_ID")

# Dust filter — subscription vaults only (not redemption, which uses rAI tokens)
DUST_THRESHOLD_USDT = float(os.getenv("DUST_THRESHOLD_USDT", "1.0"))

# Burn-request watch — on-chain FundController requestBurn() -> BurnRequested event,
# watched directly via BSC RPC since it never touches a Fireblocks vault. Reuses
# RAI_REDEMPTION_CONTRACT_ADDRESS / RAIX_REDEMPTION_CONTRACT_ADDRESS above as the
# FundController addresses to watch (unset = that asset's watch is skipped).
BURN_WATCH_RPC_URL = os.getenv("BURN_WATCH_RPC_URL", "https://bsc-rpc.publicnode.com")
BURN_REMINDER_DAYS = int(os.getenv("BURN_REMINDER_DAYS", "5"))
BURN_WATCH_LOOKBACK_BLOCKS = int(os.getenv("BURN_WATCH_LOOKBACK_BLOCKS", "1500"))
BURN_WATCH_MAX_RANGE_BLOCKS = int(os.getenv("BURN_WATCH_MAX_RANGE_BLOCKS", "2000"))
BURN_RENOTIFY_SECONDS = int(os.getenv("BURN_RENOTIFY_SECONDS", str(4 * 3600)))

# bAI / bAIX wrapper contracts and receiving vaults (29 / 33). Read by
# ascent_report.py (via env); wrapper_trace.py is for on-demand investigations only.
BAI_WRAPPER_CONTRACT = os.getenv("BAI_WRAPPER_CONTRACT", "").lower() or None
BAI_WRAPPER_VAULT_ACCOUNT_ID = os.getenv("BAI_WRAPPER_VAULT_ACCOUNT_ID")
BAIX_WRAPPER_CONTRACT = os.getenv("BAIX_WRAPPER_CONTRACT", "").lower() or None
BAIX_WRAPPER_VAULT_ACCOUNT_ID = os.getenv("BAIX_WRAPPER_VAULT_ACCOUNT_ID")

# Ascent daily report (ascent_report.py): Mon-Fri 16:05 SGT, DM'd to this chat.
# Unset = job disabled. Operator vaults (37/38) default inside ascent_report.py.
REPORT_DM_CHAT_ID = os.getenv("REPORT_DM_CHAT_ID")

# Outflow watch (outflow_watch.py): Lark card when funds leave the bAI/bAIX receiving
# vaults for a watched address. Job runs only if both the webhook URL and at least one
# destination address are set.
LARK_OUTFLOW_WEBHOOK_URL = os.getenv("LARK_OUTFLOW_WEBHOOK_URL")
LARK_OUTFLOW_SECRET = os.getenv("LARK_OUTFLOW_SECRET")        # only if signature verification is on
LARK_OUTFLOW_MENTION = os.getenv("LARK_OUTFLOW_MENTION")      # open_id (ou_...), email, or "all"
LARK_OUTFLOW_MESSAGE = os.getenv("LARK_OUTFLOW_MESSAGE", "")  # line shown at the top of each card
_OUTFLOW_VAULT_LABELS = {"29": "bAI vault 29", "33": "bAIX vault 33"}
OUTFLOW_VAULTS = {
    v.strip(): _OUTFLOW_VAULT_LABELS.get(v.strip(), f"vault {v.strip()}")
    for v in os.getenv("OUTFLOW_VAULT_IDS", "29,33").split(",") if v.strip()
}
OUTFLOW_DEST_ADDRESSES = {
    a.strip().lower() for a in os.getenv("OUTFLOW_DEST_ADDRESSES", "").split(",") if a.strip()
}
# Polls run 16:00-16:30 SGT Mon-Fri only (bot.py). 72h lookback spans the weekend, so a
# transfer completed outside the window is still alerted at the next window.
OUTFLOW_LOOKBACK_HOURS = int(os.getenv("OUTFLOW_LOOKBACK_HOURS", "72"))

# NAV submission monitoring — contract call from Vault 3 to each fund's NAV contract
NAV_VAULT_ID = os.getenv("NAV_VAULT_ID")
RAI_NAV_CONTRACT = os.getenv("RAI_NAV_CONTRACT", "").lower() or None
RSTR_NAV_CONTRACT = os.getenv("RSTR_NAV_CONTRACT", "").lower() or None
RAIX_NAV_CONTRACT = os.getenv("RAIX_NAV_CONTRACT", "").lower() or None

# Testnet
TESTNET_API_KEY = os.getenv("TESTNET_API_KEY")
TESTNET_PRIVATE_KEY_PATH = os.getenv("TESTNET_PRIVATE_KEY_PATH")
TESTNET_VAULT_ACCOUNT_ID = os.getenv("TESTNET_VAULT_ACCOUNT_ID")
TESTNET_ASSET_ID = os.getenv("TESTNET_ASSET_ID")

TESTNET_NOTIFICATIONS_ENABLED = os.getenv("TESTNET_NOTIFICATIONS_ENABLED", "true").lower() == "true"

POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL_SECONDS", "60"))
STATE_FILE = os.getenv("STATE_FILE", "state.json")

for name, val in [
    ("BOT_TOKEN", BOT_TOKEN),
    ("CHAT_ID", CHAT_ID),
    ("FIREBLOCKS_API_KEY", FIREBLOCKS_API_KEY),
    ("RAI_VAULT_ACCOUNT_ID", RAI_VAULT_ACCOUNT_ID),
    ("ASSET_ID", ASSET_ID),
    ("RSTR_VAULT_ACCOUNT_ID", RSTR_VAULT_ACCOUNT_ID),
    ("RAI_REDEMPTION_VAULT_ACCOUNT_ID", RAI_REDEMPTION_VAULT_ACCOUNT_ID),
    ("RAI_REDEMPTION_ASSET_ID", RAI_REDEMPTION_ASSET_ID),
    ("RAIX_VAULT_ACCOUNT_ID", RAIX_VAULT_ACCOUNT_ID),
    ("RAIX_REDEMPTION_VAULT_ACCOUNT_ID", RAIX_REDEMPTION_VAULT_ACCOUNT_ID),
    ("TESTNET_API_KEY", TESTNET_API_KEY),
    ("TESTNET_VAULT_ACCOUNT_ID", TESTNET_VAULT_ACCOUNT_ID),
    ("TESTNET_ASSET_ID", TESTNET_ASSET_ID),
]:
    if not val:
        raise ValueError(f"{name} is not set in .env")

# At least one of key file or key content must be available
if not FIREBLOCKS_PRIVATE_KEY_PATH and not os.getenv("FIREBLOCKS_PRIVATE_KEY"):
    raise ValueError("Either FIREBLOCKS_PRIVATE_KEY_PATH or FIREBLOCKS_PRIVATE_KEY must be set")
