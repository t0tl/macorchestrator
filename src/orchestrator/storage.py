from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from .models import (
    JobStatus,
    JobSpec,
    Lease,
    LeaseStatus,
    ProviderInstanceProfile,
    NodeProfile,
    NodeStatus,
    JobType,
    ProviderState,
)


class OrchestratorStore:
    def __init__(self, db_path: str):
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._boot()

    def _boot(self) -> None:
        with self.conn:
            self.conn.execute("PRAGMA journal_mode=WAL;")
            self.conn.execute("PRAGMA foreign_keys=ON;")
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                  job_id TEXT PRIMARY KEY,
                  job_type TEXT NOT NULL,
                  duration_minutes INTEGER NOT NULL,
                  xcode_version TEXT,
                  ios_runtime TEXT,
                  sim_device TEXT,
                  required_labels TEXT NOT NULL,
                  need_screen_share INTEGER NOT NULL,
                  pool_preference TEXT,
                  max_cost_per_hour REAL,
                  priority INTEGER NOT NULL,
                  payload TEXT NOT NULL,
                  status TEXT NOT NULL,
                  created_at REAL NOT NULL,
                  updated_at REAL NOT NULL,
                  attempts INTEGER NOT NULL DEFAULT 0,
                  max_retries INTEGER NOT NULL DEFAULT 2,
                  lease_id TEXT,
                  last_error TEXT
                )
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS nodes (
                  node_id TEXT PRIMARY KEY,
                  provider TEXT NOT NULL,
                  region TEXT,
                  zone TEXT,
                  hostname TEXT,
                  agent_url TEXT NOT NULL,
                  provider_instance_id TEXT,
                  status TEXT NOT NULL,
                  labels TEXT NOT NULL,
                  xcode_versions TEXT NOT NULL,
                  runtimes TEXT NOT NULL,
                  memory_mb INTEGER,
                  cpu_cores INTEGER,
                  supports_screen_share INTEGER NOT NULL,
                  static_or_ephemeral INTEGER NOT NULL,
                  available_slots INTEGER NOT NULL DEFAULT 1,
                  cost_per_hour REAL,
                  screen_share_url TEXT,
                  heartbeat_at REAL,
                  heartbeat_fails INTEGER NOT NULL DEFAULT 0,
                  failure_count INTEGER NOT NULL DEFAULT 0,
                  provider_state TEXT NOT NULL DEFAULT 'READY'
                )
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS provider_instances (
                  provider TEXT NOT NULL,
                  provider_instance_id TEXT PRIMARY KEY,
                  node_id TEXT,
                  status TEXT,
                  desired_status TEXT,
                  region TEXT,
                  zone TEXT,
                  hostname TEXT,
                  ip TEXT,
                  agent_url TEXT,
                  created_at REAL NOT NULL,
                  updated_at REAL NOT NULL,
                  metadata_json TEXT NOT NULL
                )
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS leases (
                  lease_id TEXT PRIMARY KEY,
                  job_id TEXT NOT NULL,
                  node_id TEXT NOT NULL,
                  started_at REAL NOT NULL,
                  max_end_at REAL NOT NULL,
                  last_heartbeat_at REAL NOT NULL,
                  heartbeat_timeout_seconds INTEGER NOT NULL,
                  consecutive_misses INTEGER NOT NULL DEFAULT 0,
                  exclusive INTEGER NOT NULL,
                  preemption_allowed INTEGER NOT NULL,
                  status TEXT NOT NULL,
                  completion_reason TEXT,
                  FOREIGN KEY(job_id) REFERENCES jobs(job_id)
                )
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS provider_states (
                  provider_name TEXT PRIMARY KEY,
                  state_json TEXT NOT NULL,
                  updated_at REAL NOT NULL
                )
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS lease_events (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  lease_id TEXT NOT NULL,
                  event_type TEXT NOT NULL,
                  event_at REAL NOT NULL,
                  details TEXT
                )
                """
            )

            nodes_columns = {
                row["name"] for row in self.conn.execute("PRAGMA table_info(nodes)").fetchall()
            }
            if "provider_instance_id" not in nodes_columns:
                self.conn.execute("ALTER TABLE nodes ADD COLUMN provider_instance_id TEXT")

    def close(self) -> None:
        self.conn.close()

    def create_job(self, spec: JobSpec) -> str:
        with self._lock, self.conn:
            now = time.time()
            spec.created_at = now
            spec.updated_at = now
            self.conn.execute(
                """
                INSERT INTO jobs (
                    job_id, job_type, duration_minutes, xcode_version, ios_runtime, sim_device,
                    required_labels, need_screen_share, pool_preference, max_cost_per_hour,
                    priority, payload, status, created_at, updated_at, attempts,
                    max_retries, lease_id, last_error
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    spec.job_id,
                    spec.job_type.value,
                    spec.duration_minutes,
                    spec.xcode_version,
                    spec.ios_runtime,
                    spec.sim_device,
                    json.dumps(spec.required_labels),
                    int(spec.need_screen_share),
                    spec.pool_preference,
                    spec.max_cost_per_hour,
                    spec.priority,
                    json.dumps(spec.payload),
                    spec.status.value,
                    now,
                    now,
                    spec.attempts,
                    spec.max_retries,
                    spec.lease_id,
                    spec.last_error,
                ),
            )
        return spec.job_id

    def list_jobs(self, status: Iterable[str] | None = None, limit: int = 100) -> List[JobSpec]:
        query = "SELECT * FROM jobs"
        params = ()
        if status:
            statuses = tuple(status)
            if len(statuses) == 1:
                query += " WHERE status = ?"
                params = (statuses[0],)
            else:
                query += f" WHERE status IN ({','.join('?' for _ in statuses)})"
                params = statuses
        query += " ORDER BY priority ASC, created_at ASC LIMIT ?"
        params = (*params, limit)
        rows = self.conn.execute(query, params).fetchall()
        return [self._job_from_row(row) for row in rows]

    def get_job(self, job_id: str) -> Optional[JobSpec]:
        row = self.conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return self._job_from_row(row) if row else None

    def set_job_status(
        self,
        job_id: str,
        status: JobStatus,
        *,
        lease_id: Optional[str] = None,
        attempts_delta: int = 0,
        last_error: Optional[str] = None,
    ) -> None:
        with self._lock, self.conn:
            now = time.time()
            job = self.get_job(job_id)
            if not job:
                return
            updates: Dict[str, Any] = {
                "status": status.value,
                "updated_at": now,
                "attempts": job.attempts + attempts_delta,
            }
            if lease_id is not None:
                updates["lease_id"] = lease_id
            if last_error is not None:
                updates["last_error"] = last_error

            sets = []
            values = []
            for key, value in updates.items():
                sets.append(f"{key} = ?")
                values.append(value)
            values.append(job_id)
            self.conn.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE job_id = ?", tuple(values))

    def create_lease(self, lease: Lease) -> str:
        with self._lock, self.conn:
            self.conn.execute(
                """
                INSERT INTO leases (
                    lease_id, job_id, node_id, started_at, max_end_at,
                    last_heartbeat_at, heartbeat_timeout_seconds, consecutive_misses,
                    exclusive, preemption_allowed, status, completion_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lease.lease_id,
                    lease.job_id,
                    lease.node_id,
                    lease.started_at,
                    lease.max_end_at,
                    lease.last_heartbeat_at,
                    lease.heartbeat_timeout_seconds,
                    lease.consecutive_misses,
                    int(lease.exclusive),
                    int(lease.preemption_allowed),
                    lease.status.value,
                    lease.completion_reason,
                ),
            )
            self.conn.execute(
                "INSERT OR REPLACE INTO lease_events (lease_id, event_type, event_at, details) VALUES (?, ?, ?, ?)",
                (lease.lease_id, "created", time.time(), json.dumps({"node_id": lease.node_id})),
            )
        return lease.lease_id

    def get_lease(self, lease_id: str) -> Optional[Lease]:
        row = self.conn.execute("SELECT * FROM leases WHERE lease_id = ?", (lease_id,)).fetchone()
        return self._lease_from_row(row) if row else None

    def list_active_leases(self) -> List[Lease]:
        rows = self.conn.execute(
            "SELECT * FROM leases WHERE status = ? ORDER BY started_at ASC",
            (LeaseStatus.ACTIVE.value,),
        ).fetchall()
        return [self._lease_from_row(row) for row in rows]

    def get_active_lease_for_node(self, node_id: str) -> List[Lease]:
        rows = self.conn.execute(
            "SELECT * FROM leases WHERE node_id = ? AND status = ?",
            (node_id, LeaseStatus.ACTIVE.value),
        ).fetchall()
        return [self._lease_from_row(row) for row in rows]

    def active_lease_count(self, node_id: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM leases WHERE node_id = ? AND status = ?",
            (node_id, LeaseStatus.ACTIVE.value),
        ).fetchone()
        return int(row["c"]) if row else 0

    def heartbeat_lease(
        self,
        lease_id: str,
        *,
        status: Optional[LeaseStatus] = None,
        job_status: Optional[JobStatus] = None,
        status_reason: Optional[str] = None,
    ) -> Optional[Lease]:
        lease = self.get_lease(lease_id)
        if not lease:
            return None

        if status is None:
            status = lease.status
        now = time.time()
        with self._lock, self.conn:
            completion_reason = status_reason
            self.conn.execute(
                """
                UPDATE leases
                SET last_heartbeat_at = ?, consecutive_misses = 0, status = ?, completion_reason = ?
                WHERE lease_id = ?
                """,
                (now, status.value, completion_reason, lease_id),
            )

            lease.last_heartbeat_at = now
            lease.status = status
            lease.consecutive_misses = 0

            self.conn.execute(
                "INSERT INTO lease_events (lease_id, event_type, event_at, details) VALUES (?, ?, ?, ?)",
                (
                    lease_id,
                    "heartbeat",
                    now,
                    json.dumps({"status": status.value, "job_status": job_status.value if job_status else None}),
                ),
            )

        if job_status in {JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELED}:
            self.set_lease_terminal(lease_id, status, job_status, status_reason)

        return self.get_lease(lease_id)

    def set_lease_terminal(
        self,
        lease_id: str,
        lease_status: LeaseStatus,
        job_status: Optional[JobStatus],
        reason: Optional[str] = None,
    ) -> None:
        lease = self.get_lease(lease_id)
        if not lease:
            return

        with self._lock, self.conn:
            now = time.time()
            self.conn.execute(
                """
                UPDATE leases
                SET status = ?, completion_reason = ?
                WHERE lease_id = ?
                """,
                (lease_status.value, reason, lease_id),
            )
            if job_status:
                self.conn.execute(
                    "UPDATE jobs SET status = ?, updated_at = ?, last_error = COALESCE(last_error, ?) WHERE job_id = ?",
                    (job_status.value, now, reason, lease.job_id),
                )

            self.conn.execute(
                "INSERT INTO lease_events (lease_id, event_type, event_at, details) VALUES (?, ?, ?, ?)",
                (
                    lease_id,
                    "terminal",
                    now,
                    json.dumps(
                        {
                            "lease_status": lease_status.value,
                            "job_status": job_status.value if job_status else None,
                            "reason": reason,
                        }
                    ),
                ),
            )

    def record_lease_miss(self, lease_id: str, miss_count: int) -> None:
        now = time.time()
        with self._lock, self.conn:
            self.conn.execute(
                "UPDATE leases SET consecutive_misses = ?, last_heartbeat_at = ? WHERE lease_id = ?",
                (miss_count, now, lease_id),
            )

    def upsert_node(self, node: NodeProfile) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                """
                INSERT INTO nodes (
                    node_id, provider, region, zone, hostname, agent_url, provider_instance_id, status,
                    labels, xcode_versions, runtimes, memory_mb, cpu_cores,
                    supports_screen_share, static_or_ephemeral, available_slots,
                    cost_per_hour, screen_share_url, heartbeat_at, heartbeat_fails,
                    failure_count, provider_state
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(node_id) DO UPDATE SET
                    provider = excluded.provider,
                    region = excluded.region,
                    zone = excluded.zone,
                    hostname = excluded.hostname,
                    agent_url = excluded.agent_url,
                    provider_instance_id = COALESCE(NULLIF(excluded.provider_instance_id, ''), provider_instance_id),
                    status = excluded.status,
                    labels = excluded.labels,
                    xcode_versions = excluded.xcode_versions,
                    runtimes = excluded.runtimes,
                    memory_mb = excluded.memory_mb,
                    cpu_cores = excluded.cpu_cores,
                    supports_screen_share = excluded.supports_screen_share,
                    static_or_ephemeral = excluded.static_or_ephemeral,
                    available_slots = excluded.available_slots,
                    cost_per_hour = excluded.cost_per_hour,
                    screen_share_url = excluded.screen_share_url,
                    heartbeat_at = excluded.heartbeat_at,
                    provider_state = excluded.provider_state
                """,
                (
                    node.node_id,
                    node.provider,
                    node.region,
                    node.zone,
                    node.hostname,
                    node.agent_url,
                    node.provider_instance_id,
                    node.status.value,
                    json.dumps(node.labels),
                    json.dumps(node.xcode_versions),
                    json.dumps(node.runtime_support),
                    node.memory_mb,
                    node.cpu_cores,
                    int(node.supports_screen_share),
                    int(node.static_or_ephemeral),
                    node.available_slots,
                    node.cost_per_hour,
                    node.screen_share_url,
                    node.heartbeat_at,
                    node.heartbeat_fails,
                    node.failure_count,
                    node.provider_state.value,
                ),
            )

    def list_nodes(self, provider: Optional[str] = None, status: Optional[NodeStatus] = None) -> List[NodeProfile]:
        query = "SELECT * FROM nodes"
        params = []
        filters = []
        if provider is not None:
            filters.append("provider = ?")
            params.append(provider)
        if status is not None:
            filters.append("status = ?")
            params.append(status.value)
        if filters:
            query += " WHERE " + " AND ".join(filters)
        query += " ORDER BY provider, node_id"
        rows = self.conn.execute(query, tuple(params)).fetchall()
        return [self._node_from_row(row) for row in rows]

    def get_node(self, node_id: str) -> Optional[NodeProfile]:
        row = self.conn.execute("SELECT * FROM nodes WHERE node_id = ?", (node_id,)).fetchone()
        return self._node_from_row(row) if row else None

    def get_provider_state(self, provider_name: str) -> Dict[str, Any]:
        row = self.conn.execute(
            "SELECT state_json FROM provider_states WHERE provider_name = ?",
            (provider_name,),
        ).fetchone()
        if not row:
            return {}
        return _loads_json(row["state_json"], {})

    def upsert_provider_instance(self, profile: ProviderInstanceProfile) -> None:
        with self._lock, self.conn:
            now = time.time()
            if not profile.created_at:
                profile.created_at = now
            profile.updated_at = now
            self.conn.execute(
                """
                INSERT INTO provider_instances (
                    provider, provider_instance_id, node_id, status, desired_status,
                    region, zone, hostname, ip, agent_url,
                    created_at, updated_at, metadata_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider_instance_id) DO UPDATE SET
                    provider = excluded.provider,
                    node_id = COALESCE(excluded.node_id, node_id),
                    status = COALESCE(excluded.status, status),
                    desired_status = COALESCE(excluded.desired_status, desired_status),
                    region = COALESCE(excluded.region, region),
                    zone = COALESCE(excluded.zone, zone),
                    hostname = COALESCE(excluded.hostname, hostname),
                    ip = COALESCE(excluded.ip, ip),
                    agent_url = COALESCE(excluded.agent_url, agent_url),
                    updated_at = excluded.updated_at,
                    metadata_json = COALESCE(excluded.metadata_json, metadata_json)
                """,
                (
                    profile.provider,
                    profile.provider_instance_id,
                    profile.node_id,
                    profile.status,
                    profile.desired_status,
                    profile.region,
                    profile.zone,
                    profile.hostname,
                    profile.ip,
                    profile.agent_url,
                    profile.created_at,
                    now,
                    json.dumps(profile.metadata or {}),
                ),
            )

    def set_provider_instance_status(
        self,
        provider_instance_id: str,
        *,
        status: Optional[str] = None,
        desired_status: Optional[str] = None,
        node_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        updates = []
        params: List[Any] = []
        if status is not None:
            updates.append("status = ?")
            params.append(status)
        if desired_status is not None:
            updates.append("desired_status = ?")
            params.append(desired_status)
        if node_id is not None:
            updates.append("node_id = ?")
            params.append(node_id)
        if metadata is not None:
            updates.append("metadata_json = ?")
            params.append(json.dumps(metadata))

        updates.append("updated_at = ?")
        params.append(time.time())
        params.append(provider_instance_id)

        if not updates:
            return

        with self._lock, self.conn:
            self.conn.execute(
                f"UPDATE provider_instances SET {', '.join(updates)} WHERE provider_instance_id = ?",
                tuple(params),
            )

    def delete_provider_instance(self, provider_instance_id: str) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "DELETE FROM provider_instances WHERE provider_instance_id = ?",
                (provider_instance_id,),
            )

    def list_provider_instances(
        self,
        provider: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[ProviderInstanceProfile]:
        query = "SELECT * FROM provider_instances"
        params: List[Any] = []
        filters = []
        if provider is not None:
            filters.append("provider = ?")
            params.append(provider)
        if status is not None:
            filters.append("status = ?")
            params.append(status)
        if filters:
            query += " WHERE " + " AND ".join(filters)
        rows = self.conn.execute(query, tuple(params)).fetchall()
        return [self._provider_instance_from_row(row) for row in rows]

    def get_provider_instance(self, provider_instance_id: str) -> Optional[ProviderInstanceProfile]:
        row = self.conn.execute(
            "SELECT * FROM provider_instances WHERE provider_instance_id = ?",
            (provider_instance_id,),
        ).fetchone()
        return self._provider_instance_from_row(row) if row else None

    def get_provider_instance_by_node(self, node_id: str) -> Optional[ProviderInstanceProfile]:
        row = self.conn.execute(
            "SELECT * FROM provider_instances WHERE node_id = ?",
            (node_id,),
        ).fetchone()
        return self._provider_instance_from_row(row) if row else None

    def node_heartbeat(self, node_id: str, *, heartbeat_at: Optional[float] = None) -> None:
        if heartbeat_at is None:
            heartbeat_at = time.time()
        with self._lock, self.conn:
            self.conn.execute(
                "UPDATE nodes SET heartbeat_at = ?, heartbeat_fails = 0 WHERE node_id = ?",
                (heartbeat_at, node_id),
            )

    def set_node_status(self, node_id: str, status: NodeStatus) -> None:
        with self._lock, self.conn:
            self.conn.execute("UPDATE nodes SET status = ? WHERE node_id = ?", (status.value, node_id))

    def increment_node_failures(self, node_id: str) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "UPDATE nodes SET failure_count = failure_count + 1 WHERE node_id = ?",
                (node_id,),
            )

    def increment_node_heartbeat_fail(self, node_id: str) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "UPDATE nodes SET heartbeat_fails = heartbeat_fails + 1 WHERE node_id = ?",
                (node_id,),
            )

    def stale_node_cutoff(self, cutoff_seconds: int) -> List[NodeProfile]:
        cutoff = time.time() - cutoff_seconds
        rows = self.conn.execute(
            "SELECT * FROM nodes WHERE heartbeat_at IS NOT NULL AND heartbeat_at < ? AND status != ?",
            (cutoff, NodeStatus.OFFLINE.value),
        ).fetchall()
        return [self._node_from_row(row) for row in rows]

    def set_provider_state(self, provider_name: str, state_json: Dict[str, Any]) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO provider_states (provider_name, state_json, updated_at) VALUES (?, ?, ?)",
                (provider_name, json.dumps(state_json), time.time()),
            )

    def list_jobs_by_ids(self, job_ids: Iterable[str]) -> List[JobSpec]:
        ids = list(job_ids)
        if not ids:
            return []
        query = "SELECT * FROM jobs WHERE job_id IN (%s)" % ",".join("?" * len(ids))
        rows = self.conn.execute(query, ids).fetchall()
        return [self._job_from_row(row) for row in rows]

    def _job_from_row(self, row: sqlite3.Row) -> JobSpec:
        if not isinstance(row, sqlite3.Row):
            raise TypeError("Expected sqlite row")
        return JobSpec(
            job_id=row["job_id"],
            job_type=JobType(row["job_type"]),
            duration_minutes=int(row["duration_minutes"]),
            xcode_version=row["xcode_version"],
            ios_runtime=row["ios_runtime"],
            sim_device=row["sim_device"],
            required_labels=_loads_json(row["required_labels"], {}),
            need_screen_share=bool(row["need_screen_share"]),
            pool_preference=row["pool_preference"],
            max_cost_per_hour=row["max_cost_per_hour"],
            priority=int(row["priority"]),
            payload=_loads_json(row["payload"], {}),
            status=JobStatus(row["status"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            attempts=int(row["attempts"]),
            max_retries=int(row["max_retries"]),
            lease_id=row["lease_id"],
            last_error=row["last_error"],
        )

    def _lease_from_row(self, row: sqlite3.Row) -> Lease:
        return Lease(
            lease_id=row["lease_id"],
            job_id=row["job_id"],
            node_id=row["node_id"],
            started_at=float(row["started_at"]),
            max_end_at=float(row["max_end_at"]),
            last_heartbeat_at=float(row["last_heartbeat_at"]),
            heartbeat_timeout_seconds=int(row["heartbeat_timeout_seconds"]),
            consecutive_misses=int(row["consecutive_misses"]),
            exclusive=bool(row["exclusive"]),
            preemption_allowed=bool(row["preemption_allowed"]),
            status=LeaseStatus(row["status"]),
            completion_reason=row["completion_reason"],
        )

    def _node_from_row(self, row: sqlite3.Row) -> NodeProfile:
        provider_instance_id = row["provider_instance_id"]
        if isinstance(provider_instance_id, str) and not provider_instance_id.strip():
            provider_instance_id = None
        return NodeProfile(
            node_id=row["node_id"],
            provider=row["provider"],
            region=row["region"],
            zone=row["zone"],
            hostname=row["hostname"],
            agent_url=row["agent_url"],
            provider_instance_id=provider_instance_id,
            status=_safe_enum(row["status"], NodeStatus, NodeStatus.OFFLINE),
            labels=_loads_json(row["labels"], {}),
            xcode_versions=_loads_json(row["xcode_versions"], []),
            runtime_support=_loads_json(row["runtimes"], []),
            memory_mb=row["memory_mb"],
            cpu_cores=row["cpu_cores"],
            supports_screen_share=bool(row["supports_screen_share"]),
            static_or_ephemeral=bool(row["static_or_ephemeral"]),
            available_slots=int(row["available_slots"]),
            cost_per_hour=row["cost_per_hour"],
            screen_share_url=row["screen_share_url"],
            heartbeat_at=row["heartbeat_at"],
            heartbeat_fails=row["heartbeat_fails"],
            failure_count=row["failure_count"],
            provider_state=_safe_enum(row["provider_state"], ProviderState, ProviderState.READY),
        )

    def _provider_instance_from_row(self, row: sqlite3.Row) -> ProviderInstanceProfile:
        metadata = _loads_json(row["metadata_json"], {})
        return ProviderInstanceProfile(
            provider=row["provider"],
            provider_instance_id=row["provider_instance_id"],
            node_id=row["node_id"],
            status=row["status"],
            desired_status=row["desired_status"],
            region=row["region"],
            zone=row["zone"],
            hostname=row["hostname"],
            ip=row["ip"],
            agent_url=row["agent_url"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            metadata=metadata if isinstance(metadata, dict) else {},
        )


def _safe_enum(value: Any, enum_type: Any, default: Any) -> Any:
    if value is None:
        return default
    try:
        return enum_type(value)
    except Exception:
        try:
            return enum_type(default)
        except Exception:
            return default


def _loads_json(raw: str, default: Any) -> Any:
    if raw is None:
        return default
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return default
    return parsed
