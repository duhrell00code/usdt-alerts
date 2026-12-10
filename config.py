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

# Mantle chain — USDT0 subscription vaults (rAI and rAIX also collect on Mantle)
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

# Wrapper-contract subscription vaults (bAI / bAIX). Investors deposit USDT into
# the wrapper contract; Fireblocks then calls it to sweep the USDT into the vault.
# The poller watches the vault via Fireblocks and traces each sweep back to the
# investor deposit on-chain (see wrapper_trace.py). A token is skipped unless both
# its contract and vault ID are set. Both tokens may share one vault.
BAI_WRAPPER_CONTRACT = os.getenv("BAI_WRAPPER_CONTRACT", "").lower() or None
BAI_WRAPPER_VAULT_ACCOUNT_ID = os.getenv("BAI_WRAPPER_VAULT_ACCOUNT_ID")
BAIX_WRAPPER_CONTRACT = os.getenv("BAIX_WRAPPER_CONTRACT", "").lower() or None
BAIX_WRAPPER_VAULT_ACCOUNT_ID = os.getenv("BAIX_WRAPPER_VAULT_ACCOUNT_ID")
WRAPPER_RPC_URL = os.getenv("WRAPPER_RPC_URL", BURN_WATCH_RPC_URL)
WRAPPER_TRACE_LOOKBACK_BLOCKS = int(os.getenv("WRAPPER_TRACE_LOOKBACK_BLOCKS", "20000"))  # ~2.5h on BSC
WRAPPER_MAX_RANGE_BLOCKS = int(os.getenv("WRAPPER_MAX_RANGE_BLOCKS", "5000"))  # publicnode caps eth_getLogs at 10k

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
    ("MANTLE_ASSET_ID", MANTLE_ASSET_ID),
    ("RAI_MANTLE_VAULT_ACCOUNT_ID", RAI_MANTLE_VAULT_ACCOUNT_ID),
    ("RAIX_MANTLE_VAULT_ACCOUNT_ID", RAIX_MANTLE_VAULT_ACCOUNT_ID),
    ("TESTNET_API_KEY", TESTNET_API_KEY),
    ("TESTNET_VAULT_ACCOUNT_ID", TESTNET_VAULT_ACCOUNT_ID),
    ("TESTNET_ASSET_ID", TESTNET_ASSET_ID),
]:
    if not val:
        raise ValueError(f"{name} is not set in .env")

# At least one of key file or key content must be available
if not FIREBLOCKS_PRIVATE_KEY_PATH and not os.getenv("FIREBLOCKS_PRIVATE_KEY"):
    raise ValueError("Either FIREBLOCKS_PRIVATE_KEY_PATH or FIREBLOCKS_PRIVATE_KEY must be set")
