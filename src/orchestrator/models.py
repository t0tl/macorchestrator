from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


class JobType(str, Enum):
    BUILD = "build"
    SIMULATOR_TEST = "simulator_test"
    INTERACTIVE = "interactive"


class QueueClass(str, Enum):
    INTERACTIVE = "interactive"
    BATCH = "batch"


class JobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"
    REQUEUED = "requeued"


class NodeStatus(str, Enum):
    READY = "READY"
    BUSY = "BUSY"
    OFFLINE = "OFFLINE"
    DEGRADED = "DEGRADED"
    PROVISIONING = "PROVISIONING"
    DRAINING = "DRAINING"

    # Backward-compatible alias for earlier typo-safe references.
    DRY = "DEGRADED"


class LeaseStatus(str, Enum):
    ACTIVE = "ACTIVE"
    COMPLETE = "COMPLETE"
    STALE = "STALE"
    FAILED = "FAILED"
    CANCELED = "CANCELED"


class ProviderState(str, Enum):
    READY = "READY"
    PROVISIONING = "PROVISIONING"
    DEGRADED = "DEGRADED"
    OFFLINE = "OFFLINE"
    DRAINING = "DRAINING"


@dataclass
class ProviderInstanceProfile:
    provider: str
    provider_instance_id: str
    node_id: Optional[str] = None
    status: Optional[str] = None
    desired_status: Optional[str] = None
    region: Optional[str] = None
    zone: Optional[str] = None
    hostname: Optional[str] = None
    ip: Optional[str] = None
    agent_url: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class JobSpec:
    job_id: str = field(default_factory=lambda: _new_id("job"))
    job_type: JobType = JobType.BUILD
    duration_minutes: int = 60
    xcode_version: Optional[str] = None
    ios_runtime: Optional[str] = None
    sim_device: Optional[str] = None
    required_labels: Dict[str, str] = field(default_factory=dict)
    need_screen_share: bool = False
    pool_preference: Optional[str] = None
    max_cost_per_hour: Optional[float] = None
    priority: int = 100
    payload: Dict[str, Any] = field(default_factory=dict)
    status: JobStatus = JobStatus.QUEUED
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    attempts: int = 0
    max_retries: int = 2
    lease_id: Optional[str] = None
    last_error: Optional[str] = None

    @property
    def queue_class(self) -> QueueClass:
        return QueueClass.INTERACTIVE if self.job_type == JobType.INTERACTIVE else QueueClass.BATCH

    @property
    def exclusive(self) -> bool:
        return self.job_type == JobType.INTERACTIVE

    @property
    def estimated_seconds(self) -> int:
        return max(int(self.duration_minutes), 1) * 60


@dataclass
class Lease:
    lease_id: str = field(default_factory=lambda: _new_id("lease"))
    job_id: str = ""
    node_id: str = ""
    started_at: float = field(default_factory=time.time)
    max_end_at: float = 0
    last_heartbeat_at: float = field(default_factory=time.time)
    heartbeat_timeout_seconds: int = 20
    consecutive_misses: int = 0
    exclusive: bool = False
    preemption_allowed: bool = False
    status: LeaseStatus = LeaseStatus.ACTIVE
    completion_reason: Optional[str] = None

    @property
    def expired_by_time(self) -> bool:
        return time.time() > self.max_end_at

    @property
    def heartbeat_expired(self) -> bool:
        return time.time() - self.last_heartbeat_at > (self.heartbeat_timeout_seconds * 2)


@dataclass
class NodeProfile:
    node_id: str
    provider: str
    region: Optional[str] = None
    zone: Optional[str] = None
    hostname: Optional[str] = None
    agent_url: str = ""
    status: NodeStatus = NodeStatus.OFFLINE
    labels: Dict[str, str] = field(default_factory=dict)
    xcode_versions: List[str] = field(default_factory=list)
    runtime_support: List[str] = field(default_factory=list)
    memory_mb: Optional[int] = None
    cpu_cores: Optional[int] = None
    supports_screen_share: bool = False
    provider_instance_id: Optional[str] = None
    static_or_ephemeral: bool = True
    available_slots: int = 1
    cost_per_hour: Optional[float] = None
    screen_share_url: Optional[str] = None
    heartbeat_at: Optional[float] = None
    heartbeat_fails: int = 0
    failure_count: int = 0
    provider_state: ProviderState = ProviderState.READY

    def can_schedule(self, job: JobSpec) -> bool:
        if job.need_screen_share and not self.supports_screen_share:
            return False

        if job.xcode_version:
            if self.xcode_versions and job.xcode_version not in self.xcode_versions:
                return False

        if job.ios_runtime and self.runtime_support:
            if job.ios_runtime not in self.runtime_support:
                return False

        for key, value in job.required_labels.items():
            if self.labels.get(key) != value:
                return False

        return True

    @property
    def has_inventory(self) -> bool:
        return bool(self.agent_url)
