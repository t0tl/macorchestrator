from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import time
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

from .config import OrchestratorConfig
from .models import JobSpec, JobType, JobStatus, NodeProfile, NodeStatus, ProviderState
from .security import verify_signature
from .scheduler import Scheduler
from .storage import OrchestratorStore


class ControllerAPI(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        payload = json.loads(raw.decode("utf-8"))
        return payload

    def _json(self, status: int, payload: Dict[str, Any]) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        body = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _require_token(self) -> bool:
        token = self.server.config.api_token
        if not token:
            return True
        incoming = self.headers.get("X-Orchestrator-Token")
        return incoming == token

    def _require_agent_signature(self, payload: Dict[str, Any], route_agent_id: str) -> bool:
        if not self.server.config.agent_shared_secret:
            return True
        if self.headers.get("X-Agent-Id") != route_agent_id:
            return False
        return verify_signature(
            self.server.config.agent_shared_secret,
            payload,
            self.headers.get("X-Agent-Timestamp", ""),
            self.headers.get("X-Agent-Signature", ""),
        )

    def _node_path_and_id(self) -> tuple[str, str]:
        path = self.path
        parsed = urlparse(path)
        parts = [segment for segment in parsed.path.split("/") if segment]
        if not parts:
            return "", ""
        if len(parts) >= 4 and parts[0] == "api" and parts[1] == "v1" and parts[2] == "agents":
            return "agents", parts[3]
        return "", ""

    def do_POST(self) -> None:
        if not self._require_token():
            self._json(401, {"error": "missing or invalid orchestrator token"})
            return

        parsed = urlparse(self.path)
        path = parsed.path
        payload = self._read_json()

        if path == "/api/v1/jobs":
            self._create_job(payload)
            return

        if path.startswith("/api/v1/jobs/") and path.endswith("/cancel"):
            job_id = path.split("/")[-2]
            if not job_id:
                self._json(400, {"error": "job id is required"})
                return
            self._cancel_job(job_id)
            return

        if path.startswith("/api/v1/leases/") and path.endswith("/heartbeat"):
            lease_id = path.split("/")[-2]
            self._heartbeat_lease(lease_id, payload)
            return

        if path.startswith("/api/v1/agents/") and path.endswith("/ack"):
            _, agent_id = self._node_path_and_id()
            self._agent_ack(agent_id, payload)
            return

        if path.startswith("/api/v1/agents/") and path.endswith("/report"):
            _, agent_id = self._node_path_and_id()
            self._agent_report(agent_id, payload)
            return

        self._json(404, {"error": "unknown endpoint"})

    def do_GET(self) -> None:
        if not self._require_token():
            self._json(401, {"error": "missing or invalid orchestrator token"})
            return

        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/v1/nodes":
            self._list_nodes()
            return

        if path == "/api/v1/jobs":
            self._list_jobs(parsed.query)
            return

        if path == "/api/v1/metrics":
            self._metrics()
            return

        if path.startswith("/api/v1/jobs/"):
            job_id = path.split("/")[-1]
            self._job_status(job_id)
            return

        if path == "/api/v1/health":
            self._json(200, {"status": "ok"})
            return

        self._json(404, {"error": "unknown endpoint"})

    def _create_job(self, payload: Dict[str, Any]) -> None:
        try:
            job_type = JobType(str(payload.get("type", "build")))
        except ValueError:
            self._json(400, {"error": "invalid job type"})
            return

        required_labels = payload.get("required_labels", {})
        if not isinstance(required_labels, dict):
            self._json(400, {"error": "required_labels must be an object"})
            return

        try:
            duration = int(payload.get("duration_minutes", 60) or 60)
        except (TypeError, ValueError):
            self._json(400, {"error": "duration_minutes must be an integer"})
            return
        if duration <= 0:
            self._json(400, {"error": "duration_minutes must be greater than 0"})
            return
        need_screen_share = bool(payload.get("need_screen_share", False))
        if need_screen_share and not 10 <= duration <= 600:
            self._json(400, {"error": "interactive or screen-share jobs require duration_minutes between 10 and 600"})
            return
        if job_type == JobType.INTERACTIVE and not need_screen_share:
            self._json(400, {"error": "interactive jobs require need_screen_share=true"})
            return

        pool_preference = payload.get("pool_preference")
        if pool_preference not in {None, "", "auto", "local", "macstadium", "scaleway"}:
            self._json(400, {"error": "invalid pool_preference"})
            return

        try:
            priority = int(payload.get("priority", 100))
        except (TypeError, ValueError):
            self._json(400, {"error": "priority must be an integer"})
            return

        try:
            max_retries = int(payload.get("max_retries", self.server.config.max_job_retries))
        except (TypeError, ValueError):
            self._json(400, {"error": "max_retries must be an integer"})
            return

        max_cost = payload.get("max_cost_per_hour")
        if max_cost is not None:
            try:
                max_cost = float(max_cost)
            except (TypeError, ValueError):
                self._json(400, {"error": "max_cost_per_hour must be a number"})
                return

        job = JobSpec(
            job_type=job_type,
            duration_minutes=duration,
            xcode_version=(payload.get("xcode_version") or None),
            ios_runtime=(payload.get("ios_runtime") or None),
            sim_device=(payload.get("sim_device") or None),
            required_labels=required_labels,
            need_screen_share=need_screen_share,
            pool_preference=payload.get("pool_preference"),
            max_cost_per_hour=max_cost,
            priority=priority,
            max_retries=max_retries,
            payload=dict(payload.get("payload", {})),
            status=JobStatus.QUEUED,
        )

        job_id = self.server.store.create_job(job)
        self._json(201, {"job_id": job_id, "status": "queued"})

    def _list_jobs(self, raw_query: str) -> None:
        params = parse_qs(raw_query or "")

        statuses: list[str] = []
        for raw in params.get("status", []):
            statuses.extend(item.strip() for item in raw.split(",") if item.strip())

        try:
            limit = int(params.get("limit", ["100"])[0])
            if limit <= 0:
                raise ValueError
        except (TypeError, ValueError):
            self._json(400, {"error": "limit must be a positive integer"})
            return

        if statuses:
            jobs = self.server.store.list_jobs(status=statuses, limit=limit)
        else:
            jobs = self.server.store.list_jobs(limit=limit)

        self._json(
            200,
            {
                "jobs": [
                    {
                        "job_id": job.job_id,
                        "type": job.job_type.value,
                        "status": job.status.value,
                        "duration_minutes": job.duration_minutes,
                        "need_screen_share": job.need_screen_share,
                        "pool_preference": job.pool_preference,
                        "priority": job.priority,
                        "created_at": job.created_at,
                        "updated_at": job.updated_at,
                        "attempts": job.attempts,
                        "max_retries": job.max_retries,
                        "lease_id": job.lease_id,
                    }
                    for job in jobs
                ],
                "count": len(jobs),
                "limit": limit,
                "status_filter": statuses or None,
            },
        )

    def _cancel_job(self, job_id: str) -> None:
        ok = self.server.scheduler.cancel_job(job_id)
        self._json(200 if ok else 404, {"job_id": job_id, "canceled": ok})

    def _job_status(self, job_id: str) -> None:
        job = self.server.store.get_job(job_id)
        if not job:
            self._json(404, {"error": "job not found"})
            return

        payload = {
            "job_id": job.job_id,
            "type": job.job_type.value,
            "duration_minutes": job.duration_minutes,
            "status": job.status.value,
            "pool_preference": job.pool_preference,
            "xcode_version": job.xcode_version,
            "need_screen_share": job.need_screen_share,
            "lease_id": job.lease_id,
            "attempts": job.attempts,
            "max_retries": job.max_retries,
            "last_error": job.last_error,
            "created_at": job.created_at,
            "updated_at": job.updated_at,
        }

        if job.lease_id:
            lease = self.server.store.get_lease(job.lease_id)
            if lease:
                payload["lease"] = {
                    "lease_id": lease.lease_id,
                    "node_id": lease.node_id,
                    "started_at": lease.started_at,
                    "max_end_at": lease.max_end_at,
                    "remaining_seconds": max(0, lease.max_end_at - time.time()),
                    "last_heartbeat_at": lease.last_heartbeat_at,
                    "status": lease.status.value,
                    "consecutive_misses": lease.consecutive_misses,
                    "completion_reason": lease.completion_reason,
                }
                node = self.server.store.get_node(lease.node_id)
                if node:
                    payload["lease"]["node_status"] = node.status.value
                    if node.screen_share_url:
                        payload["lease"]["screenshare_url"] = node.screen_share_url

        self._json(200, payload)

    def _heartbeat_lease(self, lease_id: str, payload: Dict[str, Any]) -> None:
        if not payload:
            self._json(400, {"error": "missing heartbeat body"})
            return

        lease = self.server.store.get_lease(lease_id)
        if not lease:
            self._json(404, {"error": "lease not found"})
            return
        node = self.server.store.get_node(lease.node_id)
        expected_agent = node.node_id if node else ""

        if not self._require_agent_signature(payload, expected_agent):
            self._json(401, {"error": "invalid agent signature"})
            return

        status = str(payload.get("status", payload.get("job_status", "")) or "").lower()
        node_status = payload.get("job_status")
        if status in {"completed", "failed", "canceled"}:
            ok = self.server.scheduler.complete_from_heartbeat(
                lease_id,
                status=status,
                result=payload,
            )
            self._json(200 if ok else 404, {"lease_id": lease_id, "completed": ok})
            return

        if status == "running":
            self.server.scheduler.complete_from_heartbeat(lease_id, status="running", result=payload)
            self._json(200, {"lease_id": lease_id, "status": status})
            return

        self._json(400, {"error": "unknown heartbeat status"})

    def _agent_ack(self, agent_id: str, payload: Dict[str, Any]) -> None:
        if not agent_id:
            self._json(400, {"error": "agent id missing"})
            return

        if not self._require_agent_signature(payload, agent_id):
            self._json(401, {"error": "invalid agent signature"})
            return

        node = _node_profile_from_payload(agent_id, payload)
        if node is None:
            self._json(400, {"error": "invalid node payload"})
            return
        self.server.store.upsert_node(node)
        self.server.store.node_heartbeat(agent_id)
        self._json(200, {"agent_id": agent_id, "status": "acknowledged"})

    def _agent_report(self, agent_id: str, payload: Dict[str, Any]) -> None:
        if not agent_id:
            self._json(400, {"error": "agent id missing"})
            return

        if not self._require_agent_signature(payload, agent_id):
            self._json(401, {"error": "invalid agent signature"})
            return

        node = _node_profile_from_payload(agent_id, payload)
        if node is None:
            self._json(400, {"error": "invalid node payload"})
            return
        self.server.store.upsert_node(node)
        self.server.store.node_heartbeat(agent_id)
        self._json(200, {"agent_id": agent_id, "status": "reported"})

    def _list_nodes(self) -> None:
        provider_instances = {
            row.node_id: row.provider_instance_id
            for row in self.server.store.list_provider_instances()
            if row.node_id and row.provider_instance_id
        }
        nodes = [
            {
                "node_id": node.node_id,
                "provider": node.provider,
                "region": node.region,
                "zone": node.zone,
                "hostname": node.hostname,
                "status": node.status.value,
                "agent_url": node.agent_url,
                "labels": node.labels,
                "xcode_versions": node.xcode_versions,
                "runtime_support": node.runtime_support,
                "supports_screen_share": node.supports_screen_share,
                "available_slots": node.available_slots,
                "cost_per_hour": node.cost_per_hour,
                "heartbeat_at": node.heartbeat_at,
                "heartbeat_fails": node.heartbeat_fails,
                "failure_count": node.failure_count,
                "screen_share_url": node.screen_share_url,
                "provider_state": node.provider_state.value if hasattr(node.provider_state, "value") else node.provider_state,
                "provider_instance_id": node.provider_instance_id or provider_instances.get(node.node_id),
                "managed_by_provider": bool(node.provider_instance_id or provider_instances.get(node.node_id)),
            }
            for node in self.server.store.list_nodes()
        ]
        self._json(200, {"nodes": nodes})

    def _metrics(self) -> None:
        jobs = self.server.store.list_jobs(limit=1000)
        leases = self.server.store.list_active_leases()
        nodes = self.server.store.list_nodes()
        provider_names = sorted({node.provider for node in nodes})
        provider_metrics: Dict[str, Any] = {}
        for provider_name in provider_names:
            provider_nodes = [node for node in nodes if node.provider == provider_name]
            provider_instances = self.server.store.list_provider_instances(provider=provider_name)
            provider_state = self.server.store.get_provider_state(provider_name)
            total_slots = sum(int(node.available_slots) for node in provider_nodes if node.status in {NodeStatus.READY, NodeStatus.BUSY})
            running_slots = 0
            provisioned_nodes = 0
            provisioned_instances = len(provider_instances)
            running_instances = 0
            for node in provider_nodes:
                if node.status == NodeStatus.BUSY:
                    running_slots += 1
                if node.provider_instance_id:
                    provisioned_nodes += 1
            for instance in provider_instances:
                if str(instance.status or "").lower() in {"running", "ready", "active"}:
                    running_instances += 1
            active_slots = 0
            for lease in leases:
                lease_node = self.server.store.get_node(lease.node_id)
                if lease_node and lease_node.provider == provider_name:
                    active_slots += 1

            provider_metrics[provider_name] = {
                "total_nodes": len(provider_nodes),
                "running_nodes": sum(1 for node in provider_nodes if node.status == NodeStatus.BUSY),
                "provisioned_nodes": provisioned_nodes,
                "total_slots": total_slots,
                "running_slots": running_slots,
                "provider_instances": provisioned_instances,
                "running_provider_instances": running_instances,
                "active_leases": active_slots,
                "utilization": (active_slots / total_slots) if total_slots else 0.0,
                "last_scale_action": provider_state.get("last_scale_action"),
                "last_scale_error": provider_state.get("last_error"),
                "last_scale_ts": provider_state.get("last_scale_ts"),
                "state": provider_state,
            }
        self._json(
            200,
            {
                "jobs_total": len(jobs),
                "active_leases": len(leases),
                "nodes_total": len(nodes),
                "jobs_by_status": _group_count([job.status.value for job in jobs]),
                "nodes_by_status": _group_count([node.status.value for node in nodes]),
                "providers": provider_metrics,
            },
        )


class OrchestratorHTTPServer(ThreadingHTTPServer):
    def __init__(
        self,
        server_address,
        RequestHandlerClass,
        *,
        store: OrchestratorStore,
        scheduler: Scheduler,
        config: OrchestratorConfig,
    ):
        super().__init__(server_address, RequestHandlerClass)
        self.store = store
        self.scheduler = scheduler
        self.config = config


def _node_profile_from_payload(agent_id: str, payload: Dict[str, Any]) -> Optional[NodeProfile]:
    status_value = str(payload.get("status", "READY"))
    provider_state_value = str(payload.get("provider_state", ProviderState.READY.value))
    provider_instance_id = payload.get("provider_instance_id")
    if isinstance(provider_instance_id, str) and not provider_instance_id.strip():
        provider_instance_id = None

    return NodeProfile(
        node_id=agent_id,
        provider=payload.get("provider", "local"),
        region=payload.get("region"),
        zone=payload.get("zone"),
        hostname=payload.get("hostname"),
        agent_url=payload.get("agent_url", ""),
        status=NodeStatus(status_value) if status_value in {s.value for s in NodeStatus} else NodeStatus.READY,
        labels=dict(payload.get("labels", {})),
        xcode_versions=list(payload.get("xcode_versions", [])),
        runtime_support=list(payload.get("runtime_support", [])),
        memory_mb=payload.get("memory_mb"),
        cpu_cores=payload.get("cpu_cores"),
        supports_screen_share=bool(payload.get("supports_screen_share", False)),
        provider_instance_id=provider_instance_id,
        static_or_ephemeral=bool(payload.get("static_or_ephemeral", True)),
        available_slots=int(payload.get("available_slots", 1)),
        cost_per_hour=payload.get("cost_per_hour"),
        screen_share_url=payload.get("screen_share_url"),
        provider_state=ProviderState(provider_state_value)
        if provider_state_value in {s.value for s in ProviderState}
        else ProviderState.READY,
    )


def _group_count(items: list[str]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for value in items:
        out[value] = out.get(value, 0) + 1
    return out
