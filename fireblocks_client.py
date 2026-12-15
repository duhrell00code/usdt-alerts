import logging
import os
from typing import Optional
import requests
from fireblocks_sdk import FireblocksSDK, TRANSACTION_STATUS_COMPLETED

logger = logging.getLogger(__name__)

BSC_RPC_URL = "https://bsc-dataseed.binance.org/"

# bsc-dataseed rejects eth_getLogs ("limit exceeded" even on tiny ranges) — use a
# node that actually serves log queries for the burn-request watch.
BURN_WATCH_RPC_URL = "https://bsc-rpc.publicnode.com"

# keccak256("BurnRequested(uint256,address,uint256)"), derived via the standard
# web3_sha3 JSON-RPC method (no crypto library needed):
#   curl -d '{"jsonrpc":"2.0","method":"web3_sha3","params":[
#     "0x4275726e5265717565737465642875696e743235362c616464726573732c75696e7432353629"
#   ],"id":1}' <rpc_url>
TOPIC0_BURN_REQUESTED = "0xe4bd43c7959b25450ce7ceede4aecc58a2ab721280fce18b00d58f0a6a19834c"


def load_sdk(api_key: str, private_key_path: str, env_var: str = "FIREBLOCKS_PRIVATE_KEY") -> FireblocksSDK:
    # On Railway/cloud: set env_var with key file contents.
    # Locally: falls back to reading from the key file path.
    private_key = os.getenv(env_var)
    if not private_key:
        with open(private_key_path, "r") as f:
            private_key = f.read()
    private_key = private_key.replace("\\n", "\n")
    return FireblocksSDK(private_key, api_key)


def get_vault_balance(sdk: FireblocksSDK, vault_account_id: str, asset_id: str) -> Optional[float]:
    """Return the total balance of asset_id in vault_account_id, or None on error.
    (Used to return 0.0 on error, which made the sweep reminder go quiet during the
    13-14 Dec 2026 API freeze instead of saying it couldn't check.)"""
    try:
        asset = sdk.get_vault_account_asset(vault_account_id, asset_id)
        return float(asset.get("total", 0) or 0)
    except Exception as e:
        logger.error(f"Failed to fetch vault balance for vault {vault_account_id}: {e}")
        return None


# Fireblocks caps one page at 500 transactions.
INCOMING_PAGE_LIMIT = 500


def get_incoming_transactions(
    sdk: FireblocksSDK,
    vault_account_id: str,
    asset_id: str,
    after_ms: int,
    contract_address: Optional[str] = None,
    min_amount: float = 0.0,
) -> Optional[list[dict]]:
    """
    Return completed INCOMING transactions to vault_account_id for asset_id
    that arrived after after_ms (Unix milliseconds), or None if Fireblocks
    could not be reached, so callers can tell "nothing new" from "couldn't check".

    Filtered by destination vault on Fireblocks' side. It used to fetch the latest
    50 transactions workspace-wide and filter here, so on a busy day (100+ bAI
    sweep calls) a real deposit could fall outside those 50 and be missed.
    """
    try:
        txs = sdk.get_transactions(
            after=after_ms,
            status=TRANSACTION_STATUS_COMPLETED,
            dest_type="VAULT_ACCOUNT",
            dest_id=str(vault_account_id),
            limit=INCOMING_PAGE_LIMIT,
        )
    except Exception as e:
        logger.error(f"Fireblocks API error: {e}")
        return None
    if len(txs) >= INCOMING_PAGE_LIMIT:
        logger.warning(f"Vault {vault_account_id}: hit the {INCOMING_PAGE_LIMIT}-tx page limit, older txs in the window may be missed")

    logger.info(f"Fireblocks returned {len(txs)} completed tx(s) after {after_ms}")
    results = []
    for tx in txs:
        tx_asset = tx.get("assetId")
        dest = tx.get("destination", {})
        dest_type = dest.get("type")
        dest_id = dest.get("id")
        if tx_asset != asset_id:
            logger.debug(f"  skip {tx.get('id')}: asset {tx_asset} != {asset_id}")
            continue
        if dest_type != "VAULT_ACCOUNT":
            logger.debug(f"  skip {tx.get('id')}: dest.type {dest_type!r} != VAULT_ACCOUNT")
            continue
        if dest_id != vault_account_id:
            logger.debug(f"  skip {tx.get('id')}: dest.id {dest_id!r} != {vault_account_id!r}")
            continue
        if contract_address:
            extra = tx.get("extraParameters") or {}
            if extra.get("contractAddress", "").lower() != contract_address:
                continue
        if min_amount > 0:
            amount = float(tx.get("amount") or 0)
            if amount < min_amount:
                logger.debug(f"  skip {tx.get('id')}: amount {amount} < min_amount {min_amount}")
                continue
        logger.info(f"  matched tx {tx.get('id')}")
        results.append(tx)

    return results


def get_nav_submissions(
    sdk: FireblocksSDK,
    vault_id: str,
    contract_addresses: list[str],
    after_ms: int,
) -> list[dict]:
    """
    Return completed CONTRACT_CALL transactions from vault_id to any of the
    given contract_addresses, after after_ms (Unix milliseconds).
    """
    try:
        txs = sdk.get_transactions(
            after=after_ms,
            status=TRANSACTION_STATUS_COMPLETED,
            limit=50,
        )
    except Exception as e:
        logger.error(f"Fireblocks API error (NAV watch): {e}")
        return []

    contract_set = {addr.lower() for addr in contract_addresses if addr}
    results = []
    logger.info(f"NAV watch: checking {len(txs)} completed tx(s) from Fireblocks")
    for tx in txs:
        tx_op = tx.get("operation") or tx.get("txType", "")
        logger.debug(f"  tx {tx.get('id')} op={tx_op!r} source={tx.get('source')} dest={tx.get('destination')}")
        if tx_op != "CONTRACT_CALL":
            continue
        source = tx.get("source", {})
        if source.get("type") != "VAULT_ACCOUNT" or str(source.get("id")) != str(vault_id):
            continue
        dest_addr = tx.get("destinationAddress", "")
        if not dest_addr:
            dest = tx.get("destination", {})
            if dest.get("type") == "ONE_TIME_ADDRESS":
                dest_addr = dest.get("oneTimeAddress", {}).get("address", "")
        if not dest_addr:
            dest_addr = (tx.get("extraParameters") or {}).get("contractAddress", "")
        note = (tx.get("note") or "").lower()
        logger.info(f"  CONTRACT_CALL from vault {vault_id} → {dest_addr!r} note={note!r}")
        if dest_addr.lower() not in contract_set:
            continue
        if "nav" not in note:
            logger.info(f"  skipping — note does not contain 'nav'")
            continue
        results.append(tx)

    return results


def get_nav_value(tx_hash: str) -> Optional[float]:
    """
    Fetch the raw input data for tx_hash from a public BSC RPC node and decode
    the single uint256 NAV parameter (18 decimals). Returns None on any failure
    so callers can degrade gracefully (e.g. skip the NAV line in an alert).
    """
    if not tx_hash:
        return None
    try:
        resp = requests.post(
            BSC_RPC_URL,
            json={
                "jsonrpc": "2.0",
                "method": "eth_getTransactionByHash",
                "params": [tx_hash],
                "id": 1,
            },
            timeout=10,
        )
        resp.raise_for_status()
        result = resp.json().get("result")
        if not result:
            return None
        input_data = result.get("input", "")
        hex_data = input_data[2:] if input_data.startswith("0x") else input_data
        param_hex = hex_data[8:8 + 64]
        if len(param_hex) != 64:
            return None
        return int(param_hex, 16) / 1e18
    except Exception as e:
        logger.error(f"Failed to fetch/decode NAV value for tx {tx_hash}: {e}")
        return None


def get_current_block_number(rpc_url: str = BURN_WATCH_RPC_URL) -> Optional[int]:
    """Return the current BSC block height, or None on any RPC error."""
    try:
        resp = requests.post(
            rpc_url,
            json={"jsonrpc": "2.0", "method": "eth_blockNumber", "params": [], "id": 1},
            timeout=10,
        )
        resp.raise_for_status()
        result = resp.json().get("result")
        return int(result, 16) if result else None
    except Exception as e:
        logger.error(f"Failed to fetch current BSC block number: {e}")
        return None


def _rpc_call(rpc_url: str, method: str, params: list) -> Optional[dict]:
    resp = requests.post(
        rpc_url,
        json={"jsonrpc": "2.0", "method": method, "params": params, "id": 1},
        timeout=15,
    )
    resp.raise_for_status()
    body = resp.json()
    if "error" in body:
        raise RuntimeError(f"{method} RPC error: {body['error']}")
    return body.get("result")


def get_burn_requests(
    contract_address: str,
    from_block: int,
    to_block: Optional[int] = None,
    rpc_url: str = BURN_WATCH_RPC_URL,
    max_range_blocks: int = 2000,
) -> Optional[list[dict]]:
    """
    Return BurnRequested(uint256 indexed requestId, address indexed user,
    uint256 burnAmount) events emitted by contract_address between from_block
    and to_block (inclusive; to_block defaults to the current head), chunked
    into windows of max_range_blocks since public RPC nodes reject wide
    eth_getLogs ranges. Returns None (and logs) on any RPC error, so the caller
    can tell "no events" ([]) from "couldn't check" (None) and must not advance
    its cursor past a range it never scanned.
    """
    try:
        if to_block is None:
            to_block = get_current_block_number(rpc_url)
            if to_block is None:
                return None

        block_timestamps: dict[int, int] = {}
        results = []
        start = from_block
        while start <= to_block:
            end = min(start + max_range_blocks - 1, to_block)
            logs = _rpc_call(
                rpc_url,
                "eth_getLogs",
                [{
                    "address": contract_address,
                    "topics": [TOPIC0_BURN_REQUESTED],
                    "fromBlock": hex(start),
                    "toBlock": hex(end),
                }],
            ) or []
            for log in logs:
                topics = log.get("topics", [])
                if len(topics) < 3:
                    continue
                request_id = int(topics[1], 16)
                user = "0x" + topics[2][-40:]
                data = log.get("data", "0x")
                amount = int(data, 16) / 1e18 if data and data != "0x" else 0.0
                block_number = int(log["blockNumber"], 16)
                if block_number not in block_timestamps:
                    block = _rpc_call(rpc_url, "eth_getBlockByNumber", [hex(block_number), False])
                    block_timestamps[block_number] = int(block["timestamp"], 16) * 1000 if block else None
                requested_at_ms = block_timestamps[block_number]
                if requested_at_ms is None:
                    continue
                results.append({
                    "request_id": request_id,
                    "user": user,
                    "amount": amount,
                    "tx_hash": log.get("transactionHash"),
                    "block_number": block_number,
                    "requested_at_ms": requested_at_ms,
                })
            start = end + 1

        return results
    except Exception as e:
        logger.error(f"Failed to fetch burn requests for {contract_address}: {e}")
        return None
