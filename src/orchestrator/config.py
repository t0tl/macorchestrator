from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional


DEFAULT_CONFIG_PATH = Path("config/orchestrator.json")


@dataclass
class OrchestratorConfig:
    api_host: str = "127.0.0.1"
    api_port: int = 8080
    api_token: Optional[str] = None
    agent_shared_secret: str = ""
    heartbeat_interval_seconds: int = 20
    heartbeat_miss_limit: int = 2
    dispatch_interval_seconds: int = 5
    node_offline_after_seconds: int = 90
    max_job_retries: int = 2
    provider_preference: List[str] = field(default_factory=lambda: ["scaleway", "macstadium", "local"])
    providers: List[Dict[str, Any]] = field(default_factory=list)
    db_path: str = "./.mac-orchestrator/db.sqlite"

    @classmethod
    def load(cls, path: Optional[str] = None) -> "OrchestratorConfig":
        if path is None:
            path = os.environ.get("ORCHESTRATOR_CONFIG") or str(DEFAULT_CONFIG_PATH)

        data: Dict[str, Any] = {}
        config_path = Path(path)
        if config_path.exists():
            raw = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = raw

        return cls(
            api_host=os.environ.get("ORCHESTRATOR_API_HOST", data.get("api_host", "127.0.0.1")),
            api_port=int(os.environ.get("ORCHESTRATOR_API_PORT", data.get("api_port", 8080))),
            api_token=os.environ.get("ORCHESTRATOR_API_TOKEN", data.get("api_token")),
            agent_shared_secret=os.environ.get("ORCHESTRATOR_AGENT_SECRET", data.get("agent_shared_secret", "")),
            heartbeat_interval_seconds=int(
                os.environ.get("ORCHESTRATOR_HEARTBEAT_INTERVAL", data.get("heartbeat_interval_seconds", 20))
            ),
            heartbeat_miss_limit=int(
                os.environ.get("ORCHESTRATOR_HEARTBEAT_MISS_LIMIT", data.get("heartbeat_miss_limit", 2))
            ),
            dispatch_interval_seconds=int(
                os.environ.get("ORCHESTRATOR_DISPATCH_INTERVAL", data.get("dispatch_interval_seconds", 5))
            ),
            node_offline_after_seconds=int(
                os.environ.get("ORCHESTRATOR_NODE_OFFLINE_SECONDS", data.get("node_offline_after_seconds", 90))
            ),
            max_job_retries=int(os.environ.get("ORCHESTRATOR_MAX_JOB_RETRIES", data.get("max_job_retries", 2))),
            provider_preference=list(data.get("provider_preference", ["scaleway", "macstadium", "local"])),
            providers=list(data.get("providers", [])),
            db_path=os.environ.get("ORCHESTRATOR_DB", data.get("db_path", "./.mac-orchestrator/db.sqlite")),
        )


@dataclass
class AgentConfig:
    agent_id: str
    orchestrator_url: str = "http://127.0.0.1:8080"
    agent_secret: str = ""
    worker_env_file: str = "config/worker.env"
    host: str = "0.0.0.0"
    port: int = 9001
    provider: str = "local"
    provider_instance_id: str | None = None
    region: str | None = None
    zone: str | None = None
    hostname: str | None = None
    labels: Dict[str, str] = field(default_factory=dict)
    xcode_versions: List[str] = field(default_factory=list)
    runtime_support: List[str] = field(default_factory=list)
    supports_screen_share: bool = True
    available_slots: int = 1
    report_interval_seconds: int = 10
    screen_share_url: str | None = None

    @classmethod
    def load(cls, path: Optional[str] = None) -> "AgentConfig":
        defaults: Dict[str, Any] = {}
        if path:
            cfg = Path(path)
            if cfg.exists():
                loaded = _load_agent_config_file(cfg)
                if isinstance(loaded, dict):
                    defaults = loaded

        provider = os.environ.get("MAC_NODE_PROVIDER", defaults.get("provider", "local"))
        provider_instance_id = os.environ.get("MAC_NODE_PROVIDER_INSTANCE_ID", defaults.get("provider_instance_id"))

        return cls(
            agent_id=(
                os.environ.get("MAC_NODE_ID")
                or (provider_instance_id if provider == "scaleway" else None)
                or defaults.get("agent_id")
                or defaults.get("agent-id")
                or defaults.get("agent_id_fallback")
                or "agent-1"
            ),
            orchestrator_url=os.environ.get("ORCHESTRATOR_URL", defaults.get("orchestrator_url", "http://127.0.0.1:8080")),
            agent_secret=os.environ.get("MAC_NODE_SECRET", defaults.get("agent_secret", defaults.get("agent-shared-secret", ""))),
            worker_env_file=os.environ.get("WORKER_ENV_FILE", defaults.get("worker_env_file", "config/worker.env")),
            host=os.environ.get("MAC_NODE_HOST", defaults.get("host", "0.0.0.0")),
            port=int(os.environ.get("MAC_NODE_PORT", defaults.get("port", 9001))),
            provider=provider,
            provider_instance_id=provider_instance_id,
            region=os.environ.get("MAC_NODE_REGION", defaults.get("region")),
            zone=os.environ.get("MAC_NODE_ZONE", defaults.get("zone")),
            hostname=os.environ.get("MAC_NODE_HOSTNAME", defaults.get("hostname")),
            labels=defaults.get("labels", {}),
            xcode_versions=defaults.get("xcode_versions", []),
            runtime_support=defaults.get("runtime_support", []),
            supports_screen_share=_to_bool(os.environ.get("MAC_NODE_SCREEN_SHARE", defaults.get("supports_screen_share", True))),
            available_slots=int(os.environ.get("MAC_NODE_AVAILABLE_SLOTS", defaults.get("available_slots", 1))),
            report_interval_seconds=int(os.environ.get("MAC_NODE_REPORT_INTERVAL", defaults.get("report_interval_seconds", 10))),
            screen_share_url=os.environ.get("MAC_NODE_SCREEN_SHARE_URL", defaults.get("screen_share_url")),
        )


def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value in {None, "", 0, "0", "false", "False", "FALSE"}:
        return False
    return True


def _load_agent_config_file(cfg: Path) -> Dict[str, Any]:
    raw = cfg.read_text(encoding="utf-8")
    try:
        loaded = json.loads(raw)
        if isinstance(loaded, dict):
            return loaded
    except json.JSONDecodeError:
        pass

    values: Dict[str, str] = {}
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and (
            (value.startswith('"') and value.endswith('"'))
            or (value.startswith("'") and value.endswith("'"))
        ):
            value = value[1:-1]
        values[key] = value
    return values
