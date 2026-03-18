from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any, Mapping


def canonical_payload_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sign_payload(secret: str, payload: Mapping[str, Any], timestamp: int) -> str:
    body = canonical_payload_bytes(payload)
    message = str(timestamp).encode("utf-8") + b":" + body
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def verify_signature(
    secret: str,
    payload: Mapping[str, Any],
    timestamp: str,
    signature: str,
    *,
    allowed_skew_seconds: int = 300,
) -> bool:
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        return False

    if abs(int(time.time()) - ts) > allowed_skew_seconds:
        return False

    expected = sign_payload(secret, payload, ts)
    return hmac.compare_digest(expected, signature or "")
