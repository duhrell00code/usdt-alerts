import sys
import time

from config import (
    RAI_REDEMPTION_CONTRACT_ADDRESS,
    RSTR_REDEMPTION_CONTRACT_ADDRESS,
    RAIX_REDEMPTION_CONTRACT_ADDRESS,
    BURN_WATCH_RPC_URL,
    BURN_WATCH_LOOKBACK_BLOCKS,
    BURN_WATCH_MAX_RANGE_BLOCKS,
)
from fireblocks_client import get_current_block_number, get_burn_requests

CONTRACTS = {
    "rAI": RAI_REDEMPTION_CONTRACT_ADDRESS,
    "rSTR": RSTR_REDEMPTION_CONTRACT_ADDRESS,
    "rAIX": RAIX_REDEMPTION_CONTRACT_ADDRESS,
}

lookback_blocks = int(sys.argv[1]) if len(sys.argv) > 1 else BURN_WATCH_LOOKBACK_BLOCKS

head = get_current_block_number(BURN_WATCH_RPC_URL)
print(f"Current BSC block: {head}")

for label, contract in CONTRACTS.items():
    if not contract:
        print(f"{label}: skipped (no contract address configured)")
        continue
    from_block = max(head - lookback_blocks, 0)
    print(f"\n{label} ({contract}) — scanning blocks {from_block}..{head}")
    burns = get_burn_requests(
        contract, from_block, to_block=head,
        rpc_url=BURN_WATCH_RPC_URL, max_range_blocks=BURN_WATCH_MAX_RANGE_BLOCKS,
    )
    if burns is None:
        print("  RPC error — scan failed (see log)")
        continue
    if not burns:
        print("  no BurnRequested events in range")
    for b in burns:
        age_days = (int(time.time() * 1000) - b["requested_at_ms"]) / 86_400_000
        print(f"  requestId={b['request_id']} user={b['user']} amount={b['amount']} "
              f"tx={b['tx_hash']} block={b['block_number']} age={age_days:.2f}d")
