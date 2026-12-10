"""
Trace wrapper-contract sweeps back to the investor deposits they carry.

bAI / bAIX subscriptions arrive in two hops, in two separate BSC transactions:

  1. Deposit — the investor calls the wrapper contract, which pulls USDT from
     their wallet and emits a deposit event carrying the investor address and
     a platform reference (bytes32 ASCII, e.g. "SUB-1796351883429-0e932b").
  2. Sweep  — Fireblocks calls the wrapper, which sends USDT on to the vault
     and emits a sweep event (own bytes32 id, a uint "10", amount).

Fireblocks only sees hop 2 (contract -> vault), so the investor address has to
be recovered from hop 1. The sweep does not reference the deposit's id, so the
pairing is done by replaying the contract's deposit/sweep events in block order
and matching amounts (exact single deposit first, then a contiguous batch of the
oldest unswept deposits). Every match carries a `method` so the alert can say
how confident it is.

Event topic0 values were taken from real txs (deposit 0x9b2b...de4f, sweep
0x7184...f50b on the bAIX wrapper), not from an ABI — the event names are
unknown. Verified on bAIX only; bAI is assumed to run the same contract code.
"""
import logging
from typing import Optional

import requests

logger = logging.getLogger(__name__)

TOPIC0_TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
# Deposit: topics [sig, bytes32 ref, address sender, address receiver], data [amount, amount]
TOPIC0_WRAPPER_DEPOSIT = "0x049f60abdf33917f0c57f40559f6263f7851c2821ce2a8620999ebb1e7195d4e"
# Sweep: topics [sig, bytes32 sweepId, uint id], data [amount, 0, amount]
TOPIC0_WRAPPER_SWEEP = "0xcf225f89d4b73e35a8487581f5049655d95e2c8ebfac67fead42b5ce8361e6ba"

# Free BSC nodes keep ~100k blocks (~12.5h at 0.45s blocks) of log history and
# return an EMPTY result, not an error, for older ranges. Stay well inside that.
SAFE_HISTORY_BLOCKS = 90_000

# publicnode answers 403 "Archive requests require a paid plan" for receipts older
# than its window, while bsc-dataseed serves receipts of any age (but rejects
# eth_getLogs). So: receipts from dataseed, log scans from the configured rpc_url.
RECEIPT_RPC_URL = "https://bsc-dataseed.binance.org"


def _rpc(rpc_url: str, method: str, params: list):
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


def _addr(topic: str) -> str:
    return "0x" + topic[-40:].lower()


def _word(data: str, i: int) -> int:
    h = data[2:] if data.startswith("0x") else data
    return int(h[i * 64:(i + 1) * 64] or "0", 16)


def _bytes32_text(topic: str) -> str:
    try:
        return bytes.fromhex(topic[2:]).strip(b"\x00").decode("ascii")
    except (ValueError, UnicodeDecodeError):
        return topic


def _decode_event(log: dict) -> Optional[dict]:
    t = log.get("topics", [])
    if not t:
        return None
    base = {
        "tx_hash": log["transactionHash"].lower(),
        "block": int(log["blockNumber"], 16),
        "log_index": int(log["logIndex"], 16),
    }
    if t[0] == TOPIC0_WRAPPER_DEPOSIT and len(t) >= 4:
        return {**base, "kind": "deposit", "ref": _bytes32_text(t[1]),
                "sender": _addr(t[2]), "receiver": _addr(t[3]),
                "amount_raw": _word(log["data"], 0)}
    if t[0] == TOPIC0_WRAPPER_SWEEP and len(t) >= 3:
        return {**base, "kind": "sweep", "sweep_id": t[1],
                "amount_raw": _word(log["data"], 0)}
    return None


def get_sweep_from_receipt(tx_hash: str, contract: str, rpc_url: str = RECEIPT_RPC_URL) -> Optional[dict]:
    """Return the decoded sweep event if tx_hash is a sweep by `contract`, else None."""
    receipt = _rpc(rpc_url, "eth_getTransactionReceipt", [tx_hash])
    if not receipt:
        return None
    for log in receipt.get("logs", []):
        if log.get("address", "").lower() == contract:
            ev = _decode_event(log)
            if ev and ev["kind"] == "sweep":
                return ev
    return None


def get_wrapper_events(contract: str, from_block: int, to_block: int,
                       rpc_url: str, max_range_blocks: int) -> list[dict]:
    """Deposit + sweep events for `contract` in [from_block, to_block], in chain order."""
    events = []
    start = from_block
    while start <= to_block:
        end = min(start + max_range_blocks - 1, to_block)
        logs = _rpc(rpc_url, "eth_getLogs", [{
            "address": contract,
            "topics": [[TOPIC0_WRAPPER_DEPOSIT, TOPIC0_WRAPPER_SWEEP]],
            "fromBlock": hex(start), "toBlock": hex(end),
        }]) or []
        for log in logs:
            ev = _decode_event(log)
            if ev:
                events.append(ev)
        start = end + 1
    events.sort(key=lambda e: (e["block"], e["log_index"]))
    return events


def match_sweep(events: list[dict], sweep_tx_hash: str) -> dict:
    """
    Replay events in order, pairing each sweep with the deposits it most likely
    carries, and return the result for the sweep in `sweep_tx_hash`:
      {"deposits": [...], "method": "exact" | "batch" | "unmatched"}
    """
    pending: list[dict] = []  # deposits not yet claimed by a sweep, oldest first
    target = sweep_tx_hash.lower()
    for ev in events:
        if ev["kind"] == "deposit":
            pending.append(ev)
            continue

        amount = ev["amount_raw"]
        claimed, method = [], "unmatched"
        exact = next((d for d in pending if d["amount_raw"] == amount), None)
        if exact:
            claimed, method = [exact], "exact"
        else:
            running = 0
            for i, d in enumerate(pending):
                running += d["amount_raw"]
                if running == amount:
                    claimed, method = pending[:i + 1], "batch"
                    break
                if running > amount:
                    break
        for d in claimed:
            pending.remove(d)

        if ev["tx_hash"] == target:
            return {"deposits": claimed, "method": method, "sweep": ev}

    return {"deposits": [], "method": "unmatched", "sweep": None}


def trace_sweep(tx_hash: str, contract: str, rpc_url: str,
                lookback_blocks: int, max_range_blocks: int) -> dict:
    """
    Full trace for one Fireblocks inflow. Never raises; returns
      {"is_sweep": bool, "deposits": [...], "method": str, "error": str|None}
    `is_sweep` False means the tx is not a sweep by this wrapper (skip it).
    """
    contract = contract.lower()
    try:
        sweep = get_sweep_from_receipt(tx_hash, contract)
        if not sweep:
            return {"is_sweep": False, "deposits": [], "method": "unmatched", "error": None}

        head = int(_rpc(rpc_url, "eth_blockNumber", []), 16)
        from_block = max(sweep["block"] - lookback_blocks, 0)
        if head - from_block > SAFE_HISTORY_BLOCKS:
            return {"is_sweep": True, "deposits": [], "method": "unmatched",
                    "error": "sweep is too old for the RPC node's log history"}

        events = get_wrapper_events(contract, from_block, sweep["block"], rpc_url, max_range_blocks)
        # Self-check: the sweep we already hold must be in the scan. If it isn't,
        # the node silently served no history, so any "no deposit" result is false.
        if not any(e["tx_hash"] == sweep["tx_hash"] and e["kind"] == "sweep" for e in events):
            return {"is_sweep": True, "deposits": [], "method": "unmatched",
                    "error": "RPC node returned no log history for this window"}

        result = match_sweep(events, tx_hash)
        return {"is_sweep": True, "deposits": result["deposits"],
                "method": result["method"], "error": None}
    except Exception as e:
        logger.error(f"Wrapper trace failed for {tx_hash}: {e}")
        return {"is_sweep": True, "deposits": [], "method": "unmatched", "error": f"trace failed: {e}"}
