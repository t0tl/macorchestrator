from __future__ import annotations

import time
from collections import defaultdict
from typing import Dict, List, Optional

from .agent_client import assign_job, cancel_job, is_transport_error
from .config import OrchestratorConfig
from .models import JobStatus, Lease, LeaseStatus, NodeStatus, QueueClass, JobSpec, ProviderState
from .provider_base import ProviderAdapter
from .storage import OrchestratorStore


class Scheduler:
    def __init__(
        self,
        *,
        store: OrchestratorStore,
        providers: List[ProviderAdapter],
        config: OrchestratorConfig,
        default_node_secret: str,
    ) -> None:
        self.store = store
        self.providers = providers
        self.config = config
        self.default_node_secret = default_node_secret

    def sync_providers(self) -> None:
        for provider in self.providers:
            provider.sync_nodes()

    def dispatch(self) -> Dict[str, int]:
        self.sync_providers()
        self._refresh_node_health()
        self._reconcile_provider_capacity()

        pending = self.store.list_jobs(status=[JobStatus.QUEUED.value], limit=100)
        dispatched = 0
        for job in pending:
            if self._dispatch_job(job):
                dispatched += 1

        stale = self._expire_leases()
        return {"dispatched": dispatched, "stale": stale}

    def _dispatch_job(self, job: JobSpec) -> bool:
        nodes = self.store.list_nodes()
        if not nodes:
            return False

        candidate_nodes = [
            node
            for node in nodes
            if node.status == NodeStatus.READY
            and node.provider_state == ProviderState.READY
            and node.has_inventory
            and node.available_slots > 0
        ]

        if job.need_screen_share:
            candidate_nodes = [node for node in candidate_nodes if node.supports_screen_share]

        ordered = self._ordered_nodes(candidate_nodes, job)
        best: Optional[object] = None

        for node in ordered:
            if not node.can_schedule(job):
                continue

            if job.max_cost_per_hour is not None and node.cost_per_hour is not None and node.cost_per_hour > job.max_cost_per_hour:
                continue

            active = self.store.get_active_lease_for_node(node.node_id)
            if job.exclusive and active:
                continue
            if len(active) >= node.available_slots:
                continue
            best = node
            break

        if best is None:
            return False

        lease = Lease(
            job_id=job.job_id,
            node_id=best.node_id,
            started_at=time.time(),
            max_end_at=time.time() + job.estimated_seconds,
            last_heartbeat_at=time.time(),
            heartbeat_timeout_seconds=self.config.heartbeat_interval_seconds,
            exclusive=job.exclusive,
            preemption_allowed=False,
            status=LeaseStatus.ACTIVE,
        )

        self.store.create_lease(lease)
        self.store.set_job_status(job.job_id, JobStatus.RUNNING, lease_id=lease.lease_id)

        assign_payload = {
            "job_id": job.job_id,
            "lease_id": lease.lease_id,
            "type": job.job_type.value,
            "duration_minutes": job.duration_minutes,
            "xcode_version": job.xcode_version,
            "ios_runtime": job.ios_runtime,
            "sim_device": job.sim_device,
            "need_screen_share": job.need_screen_share,
            "required_labels": job.required_labels,
            "payload": job.payload,
        }
        try:
            assign_result = assign_job(
                best.agent_url,
                assign_payload,
                secret=self.default_node_secret,
                agent_id=best.node_id,
            )
        except Exception as exc:
            if is_transport_error(exc):
                self._handle_dispatch_error(job, lease, best.node_id, str(exc))
                return False
            self._handle_dispatch_error(job, lease, best.node_id, str(exc))
            return False

        active_count = len(self.store.get_active_lease_for_node(best.node_id))
        if active_count >= best.available_slots:
            self.store.set_node_status(best.node_id, NodeStatus.BUSY)
        self._record_lease_event(lease.lease_id, {"node_id": best.node_id, "agent_response": assign_result})
        return True

    def _handle_dispatch_error(self, job: JobSpec, lease: Lease, node_id: str, reason: str) -> None:
        self.store.set_lease_terminal(
            lease.lease_id,
            LeaseStatus.FAILED,
            None,
            reason,
        )
        self.store.increment_node_failures(node_id)
        max_retries = min(self.config.max_job_retries, job.max_retries)
        if job.attempts < max_retries:
            self.store.set_job_status(job.job_id, JobStatus.QUEUED, attempts_delta=1, last_error=reason)
        else:
            self.store.set_job_status(job.job_id, JobStatus.FAILED, last_error=reason)

    def _ordered_nodes(self, nodes: List[object], job: JobSpec) -> List[object]:
        preference = list(self.config.provider_preference)
        if job.pool_preference == "local":
            preference = ["local", "macstadium"]
        elif job.pool_preference == "macstadium":
            preference = ["macstadium", "local"]
        elif job.pool_preference == "scaleway":
            preference = ["scaleway", "macstadium", "local"]

        def sort_key(node):
            n = node
            provider_index = 0
            if n.provider in preference:
                provider_index = preference.index(n.provider)
            else:
                provider_index = len(preference)

            if job.max_cost_per_hour is not None and n.cost_per_hour is not None:
                if n.cost_per_hour > job.max_cost_per_hour:
                    provider_index += 500

            cost = n.cost_per_hour or 0
            return (provider_index, cost)

        return sorted(nodes, key=sort_key)

    def _reconcile_provider_capacity(self) -> None:
        active_leases = self.store.list_active_leases()
        active_by_node = defaultdict(int)
        for lease in active_leases:
            active_by_node[lease.node_id] += 1

        for provider in self.providers:
            total_slots = 0
            active_slots = 0
            managed_nodes = 0
            for node in self.store.list_nodes(provider=provider.provider_name):
                if not node.provider_instance_id:
                    continue
                if node.status in {NodeStatus.READY, NodeStatus.BUSY, NodeStatus.PROVISIONING}:
                    total_slots += int(node.available_slots)
                    managed_nodes += 1
                    active_slots += min(int(node.available_slots), active_by_node.get(node.node_id, 0))

            utilization = 0.0
            if total_slots > 0:
                utilization = active_slots / float(total_slots)

            provider.reconcile_capacity(
                {
                    "provider_name": provider.provider_name,
                    "managed_node_count": managed_nodes,
                    "managed_active_slots": active_slots,
                    "managed_total_slots": total_slots,
                    "utilization": utilization,
                    "provider_type": provider.provider_type,
                    "sampled_at": time.time(),
                }
            )

    def _refresh_node_health(self) -> int:
        stale_nodes = self.store.stale_node_cutoff(self.config.node_offline_after_seconds)
        count = 0
        for node in stale_nodes:
            self.store.set_node_status(node.node_id, NodeStatus.OFFLINE)
            with self.store._lock:
                self.store.conn.execute(
                    "UPDATE nodes SET provider_state = ? WHERE node_id = ?",
                    (ProviderState.OFFLINE.value, node.node_id),
                )
            self.store.conn.commit()
            self.store.increment_node_heartbeat_fail(node.node_id)
            count += 1
        return count

    def _expire_leases(self) -> int:
        expired_count = 0
        now = time.time()
        for lease in self.store.list_active_leases():
            if lease.status != LeaseStatus.ACTIVE:
                continue

            if lease.expired_by_time:
                self._complete_lease(lease, LeaseStatus.COMPLETE, JobStatus.COMPLETED, "duration_limit")
                expired_count += 1
                continue

            heartbeat_limit = lease.heartbeat_timeout_seconds * max(1, self.config.heartbeat_miss_limit)
            if now - lease.last_heartbeat_at > heartbeat_limit:
                self._fail_lease_for_missed_heartbeat(lease)
                expired_count += 1
                continue

            if now - lease.last_heartbeat_at > lease.heartbeat_timeout_seconds:
                miss = lease.consecutive_misses + 1
                if miss >= self.config.heartbeat_miss_limit:
                    self.store.record_lease_miss(lease.lease_id, miss)
                    self._fail_lease_for_missed_heartbeat(lease)
                    expired_count += 1
                else:
                    self.store.record_lease_miss(lease.lease_id, miss)

        return expired_count

    def _fail_lease_for_missed_heartbeat(self, lease: Lease) -> None:
        job = self.store.get_job(lease.job_id)
        if not job:
            self.store.set_lease_terminal(lease.lease_id, LeaseStatus.STALE, JobStatus.FAILED, "heartbeat_missed")
            self._release_node(lease.node_id)
            return

        if job.queue_class == QueueClass.INTERACTIVE:
            self.store.set_lease_terminal(lease.lease_id, LeaseStatus.STALE, JobStatus.CANCELED, "heartbeat_missed")
            self.store.set_job_status(job.job_id, JobStatus.CANCELED, last_error="heartbeat_missed")
            self._release_node(lease.node_id)
            return

        max_retries = min(self.config.max_job_retries, job.max_retries)
        if job.attempts < max_retries:
            self.store.set_lease_terminal(lease.lease_id, LeaseStatus.STALE, None, "heartbeat_missed")
            self.store.set_job_status(job.job_id, JobStatus.QUEUED, attempts_delta=1, last_error="heartbeat_missed")
            self._release_node(lease.node_id)
            return

        self.store.set_lease_terminal(lease.lease_id, LeaseStatus.STALE, JobStatus.FAILED, "heartbeat_missed")
        self.store.set_job_status(job.job_id, JobStatus.FAILED, last_error="heartbeat_missed")
        self._release_node(lease.node_id)

    def _complete_lease(self, lease: Lease, lease_status: LeaseStatus, job_status: JobStatus, reason: str) -> None:
        self.store.set_lease_terminal(lease.lease_id, lease_status, job_status, reason)
        self._release_node(lease.node_id)

    def complete_from_heartbeat(
        self,
        lease_id: str,
        *,
        status: str,
        result: Optional[Dict[str, str]] = None,
    ) -> bool:
        status_value = str(status or "").lower()
        try:
            parsed_status = JobStatus(status_value)
        except ValueError:
            parsed_status = None

        if parsed_status is None:
            return False

        lease = self.store.get_lease(lease_id)
        if not lease:
            return False

        if parsed_status in {JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELED}:
            lease_status = LeaseStatus.COMPLETE if parsed_status == JobStatus.COMPLETED else LeaseStatus.FAILED
            if parsed_status == JobStatus.CANCELED:
                lease_status = LeaseStatus.CANCELED
            self.store.set_lease_terminal(
                lease.lease_id,
                lease_status,
                parsed_status,
                result.get("reason") if result else None,
            )
            self._release_node(lease.node_id)
            return True

        if status_value == "running":
            self.store.heartbeat_lease(lease_id, status=LeaseStatus.ACTIVE, status_reason=result.get("reason") if result else None)
            return True

        if status_value == "stale":
            self.store.record_lease_miss(lease_id, lease.consecutive_misses + 1)
            return True

        return False

    def cancel_job(self, job_id: str) -> bool:
        job = self.store.get_job(job_id)
        if not job:
            return False

        if job.lease_id:
            lease = self.store.get_lease(job.lease_id)
            if lease:
                self._send_cancel_to_node(lease)
                self.store.set_lease_terminal(lease.lease_id, LeaseStatus.CANCELED, JobStatus.CANCELED, "manual_cancel")
                self._release_node(lease.node_id)

        self.store.set_job_status(job_id, JobStatus.CANCELED)
        return True

    def _send_cancel_to_node(self, lease: Lease) -> None:
        node = self.store.get_node(lease.node_id)
        if not node:
            return
        if not node.agent_url:
            return
        try:
            cancel_job(node.agent_url, {"lease_id": lease.lease_id}, secret=self.default_node_secret, agent_id=node.node_id)
        except Exception:
            pass

    def _release_node(self, node_id: str) -> None:
        node = self.store.get_node(node_id)
        if not node:
            return
        if node.provider_state == ProviderState.DRAINING:
            return

        self.store.set_node_status(node_id, NodeStatus.READY)
        with self.store._lock:
            self.store.conn.execute(
                "UPDATE nodes SET provider_state = ? WHERE node_id = ?",
                (ProviderState.READY.value, node_id),
            )
        self.store.conn.commit()

    def _record_lease_event(self, lease_id: str, details: Dict[str, object]) -> None:
        self.store.conn.execute(
            "INSERT INTO lease_events (lease_id, event_type, event_at, details) VALUES (?, ?, ?, ?)",
            (lease_id, "assign", time.time(), __import__("json").dumps(details)),
        )
        self.store.conn.commit()
