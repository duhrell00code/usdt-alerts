"""Send messages to a Lark group through a custom bot webhook.

Setup (in Lark): group settings -> Bots -> Add bot -> Custom Bot. Copy the webhook
URL into LARK_OUTFLOW_WEBHOOK_URL. If "Signature verification" is switched on in
the bot's security settings, copy that secret into LARK_OUTFLOW_SECRET as well.
"""
import base64
import hashlib
import hmac
import logging
import time
from typing import Optional

import requests

logger = logging.getLogger(__name__)


def _sign(timestamp: int, secret: str) -> str:
    # Lark's custom-bot signature: HMAC-SHA256 keyed with "timestamp\nsecret" over an
    # empty message, base64-encoded.
    string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
    digest = hmac.new(string_to_sign, digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def mention_tag(target: Optional[str]) -> str:
    """Card-markdown @mention. Accepts an open_id (ou_...), a user_id, an email, or 'all'."""
    if not target:
        return ""
    target = target.strip()
    if "@" in target:
        return f"<at email={target}></at>"
    return f"<at id={target}></at>"


def send_card(webhook_url: str, card: dict, secret: Optional[str] = None) -> None:
    """POST an interactive card. Raises on HTTP error or a non-zero Lark response code."""
    payload: dict = {"msg_type": "interactive", "card": card}
    if secret:
        ts = int(time.time())
        payload["timestamp"] = str(ts)
        payload["sign"] = _sign(ts, secret)
    resp = requests.post(webhook_url, json=payload, timeout=15)
    resp.raise_for_status()
    body = resp.json()
    code = body.get("code", body.get("StatusCode", 0))
    if code != 0:
        raise RuntimeError(f"Lark webhook rejected the message: code={code} msg={body.get('msg') or body.get('StatusMessage')}")
