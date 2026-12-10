"""
Trace a wrapper sweep back to its investor deposit(s), without Fireblocks or Telegram.

  python test_wrapper_trace.py <bai|baix> <sweep_tx_hash>
      Live trace via eth_getLogs (sweep must be within the RPC node's ~12h log history).

  python test_wrapper_trace.py <bai|baix> <sweep_tx_hash> --deposits <dep_tx_hash> [...]
      Offline check of the matching logic: builds the event list from tx receipts
      instead of eth_getLogs, so it works for sweeps of any age.
"""
import sys

from wrapper_trace import _decode_event, _rpc, match_sweep, trace_sweep

CONTRACTS = {
    "bai": "0x526b11c4978c8467ad94f66f2bd6b11a4c027f8d",
    "baix": "0x52eac0232920fbc993752f660c156344ae4838ee",
}
LOG_RPC = "https://bsc-rpc.publicnode.com"
RECEIPT_RPC = "https://bsc-dataseed.binance.org"


def short(v: str) -> str:
    return f"{v[:6]}...{v[-4:]}"


def show(result: dict) -> None:
    print(f"method: {result['method']}  error: {result.get('error')}")
    for d in result["deposits"]:
        print(f"  {d['amount_raw'] / 1e18:,.4f} USDT  investor {short(d['sender'])}  "
              f"receiver {short(d['receiver'])}  ref {d['ref']}  tx {short(d['tx_hash'])}")


def events_from_receipts(hashes: list[str], contract: str) -> list[dict]:
    events = []
    for h in hashes:
        for log in _rpc(RECEIPT_RPC, "eth_getTransactionReceipt", [h])["logs"]:
            if log["address"].lower() == contract:
                ev = _decode_event(log)
                if ev:
                    events.append(ev)
    return sorted(events, key=lambda e: (e["block"], e["log_index"]))


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1].lower() not in CONTRACTS:
        sys.exit(__doc__)
    contract, sweep = CONTRACTS[sys.argv[1].lower()], sys.argv[2]
    if "--deposits" in sys.argv:
        deps = sys.argv[sys.argv.index("--deposits") + 1:]
        show(match_sweep(events_from_receipts(deps + [sweep], contract), sweep))
    else:
        show(trace_sweep(sweep, contract, LOG_RPC, lookback_blocks=20000, max_range_blocks=5000))
