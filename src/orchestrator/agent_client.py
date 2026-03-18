from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

from .security import sign_payload


def _post(url: str, payload: Dict[str, Any], *, secret: str, agent_id: str, timeout: int = 5) -> Dict[str, Any]:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if not secret:
        req = urllib.request.Request(url, data=raw, method="POST")
        req.add_header("Content-Type", "application/json")
    else:
        import time

        ts = int(time.time())
        sig = sign_payload(secret, payload, ts)
        req = urllib.request.Request(url, data=raw, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("X-Agent-Id", agent_id)
        req.add_header("X-Agent-Timestamp", str(ts))
        req.add_header("X-Agent-Signature", sig)

    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8")
        if not body:
            return {"status": "ok"}
        return json.loads(body)


def _get(url: str, *, headers: Optional[Dict[str, str]] = None, timeout: int = 5):
    req = urllib.request.Request(url)
    if headers:
        for k, v in headers.items():
            req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read().decode("utf-8")
        return json.loads(data) if data else {}


def get_nodes(base_url: str, *, headers: Optional[Dict[str, str]] = None):
    return _get(f"{base_url.rstrip('/')}/api/v1/nodes", headers=headers)


def post_ack(agent_id: str, url: str, payload: Dict[str, Any], secret: str) -> Dict[str, Any]:
    return _post(f"{url.rstrip('/')}/api/v1/agents/{agent_id}/ack", payload, secret=secret, agent_id=agent_id)


def post_report(agent_id: str, url: str, payload: Dict[str, Any], secret: str) -> Dict[str, Any]:
    return _post(f"{url.rstrip('/')}/api/v1/agents/{agent_id}/report", payload, secret=secret, agent_id=agent_id)


def post_lease_heartbeat(agent_id: str, url: str, lease_id: str, payload: Dict[str, Any], secret: str) -> Dict[str, Any]:
    return _post(
        f"{url.rstrip('/')}/api/v1/leases/{lease_id}/heartbeat",
        payload,
        secret=secret,
        agent_id=agent_id,
    )


def assign_job(agent_url: str, payload: Dict[str, Any], secret: str, agent_id: str) -> Dict[str, Any]:
    return _post(f"{agent_url.rstrip('/')}/agent/assign", payload, secret=secret, agent_id=agent_id)


def cancel_job(agent_url: str, payload: Dict[str, Any], secret: str, agent_id: str) -> Dict[str, Any]:
    return _post(f"{agent_url.rstrip('/')}/agent/cancel", payload, secret=secret, agent_id=agent_id)


def is_transport_error(exc: BaseException) -> bool:
    return isinstance(exc, (urllib.error.URLError, OSError))
