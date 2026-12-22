import json
import os
import time


LOOKBACK_MS = 10 * 60 * 1000  # 10 minutes — covers any transactions missed during restarts


def load_state(path: str) -> dict:
    data = None
    if os.path.exists(path):
        try:
            with open(path) as f:
                data = json.load(f)
        except (OSError, ValueError):
            os.replace(path, f"{path}.corrupt")  # keep it for a look, start clean rather than crash-loop
            data = None
    if data is not None:
        data.setdefault("last_checked_ms", _now_ms() - LOOKBACK_MS)
        data.setdefault("rai_redemption_last_checked_ms", _now_ms() - LOOKBACK_MS)
        data.setdefault("raix_redemption_last_checked_ms", _now_ms() - LOOKBACK_MS)
        data.setdefault("interval_last_checked_ms", _now_ms() - LOOKBACK_MS)
        data.setdefault("testnet_last_checked_ms", _now_ms() - LOOKBACK_MS)
        data.setdefault("update_offset", 0)
        data.setdefault("pending_polls", {})
        data.setdefault("burn_watch_cursors", {})
        data.setdefault("pending_burns", {})
        data.setdefault("outflow_watch_since_ms", _now_ms() - LOOKBACK_MS)
        data.setdefault("outflow_alerted", {})
        data.setdefault("fireblocks_fail_count", 0)
        data.setdefault("fireblocks_fail_alerted", False)
        return data
    now = _now_ms()
    return {
        "last_checked_ms": now - LOOKBACK_MS,
        "rai_redemption_last_checked_ms": now - LOOKBACK_MS,
        "raix_redemption_last_checked_ms": now - LOOKBACK_MS,
        "interval_last_checked_ms": now - LOOKBACK_MS,
        "testnet_last_checked_ms": now - LOOKBACK_MS,
        "update_offset": 0,
        "pending_polls": {},
        "burn_watch_cursors": {},
        "pending_burns": {},
        "outflow_watch_since_ms": now - LOOKBACK_MS,
        "outflow_alerted": {},
        "fireblocks_fail_count": 0,
        "fireblocks_fail_alerted": False,
    }


def save_state(path: str, state: dict) -> None:
    # write-then-rename, so a crash mid-write can't leave a half-written file on the volume
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, default=str)
    os.replace(tmp, path)


def _now_ms() -> int:
    return int(time.time() * 1000)
