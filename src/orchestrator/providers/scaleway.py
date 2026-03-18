from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import time
import uuid
from typing import Any, Dict, List, Optional
from urllib import error as urllib_error
from urllib import request as urllib_request

from ..models import NodeProfile, NodeStatus, ProviderInstanceProfile, ProviderState
from ..provider_base import ProviderAdapter


def _cfg_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _cfg_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _cfg_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _cfg_text(*values: Any) -> str:
    for value in values:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def _shell_double_quote(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")


class ScalewayProvider(ProviderAdapter):
    provider_type = "scaleway"

    def __init__(self, provider_name: str, provider_config: Dict[str, Any], store):
        super().__init__(provider_name, provider_config, store)
        self.api_base_url = str(provider_config.get("api_base_url", "https://api.scaleway.com")).strip()
        self.api_token = _cfg_text(
            provider_config.get("api_token"),
            os.environ.get("SCW_SECRET_KEY"),
            os.environ.get("SCW_TOKEN"),
        )
        self.project_id = _cfg_text(
            provider_config.get("project_id"),
            os.environ.get("SCW_PROJECT_ID"),
            os.environ.get("SCW_DEFAULT_PROJECT_ID"),
        )
        self.zone = _cfg_text(
            provider_config.get("zone"),
            os.environ.get("SCW_DEFAULT_ZONE"),
        )
        self.region = provider_config.get("region") or (self.zone.split("-")[0] if self.zone else None)

        self.instance_prefix = str(provider_config.get("instance_prefix", self.provider_name)).strip() or self.provider_name
        self.server_type = str(provider_config.get("server_type", provider_config.get("commercial_type", ""))).strip()
        self.os_id = str(provider_config.get("os_id", provider_config.get("image_id", ""))).strip()
        self.boot_volume_gb = _cfg_int(provider_config.get("boot_volume_gb", 0), 0)
        self.user_data = str(provider_config.get("user_data", "")).strip()
        self.auto_bootstrap_agent = _cfg_bool(provider_config.get("auto_bootstrap_agent", not bool(self.user_data)), True)
        template_default = Path(__file__).resolve().parents[2] / "bin" / "scaleway-agent-bootstrap.sh"
        self.bootstrap_template_path = str(
            provider_config.get("bootstrap_template", str(template_default))
        ).strip()
        self.controller_url = str(provider_config.get("controller_url", os.environ.get("ORCHESTRATOR_URL", "")).strip())
        if not self.controller_url:
            host = os.environ.get("ORCHESTRATOR_API_HOST", "127.0.0.1")
            port = os.environ.get("ORCHESTRATOR_API_PORT", "8080")
            self.controller_url = f"http://{host}:{int(port)}"
        self.agent_secret = str(
            provider_config.get("agent_secret", os.environ.get("ORCHESTRATOR_AGENT_SECRET", ""))
        ).strip()
        self.bootstrap_repo_dir = str(provider_config.get("bootstrap_repo_dir", "/opt/mac-orchestrator")).strip()
        self.bootstrap_repo_url = str(provider_config.get("bootstrap_repo_url", "")).strip()
        self.bootstrap_repo_ref = str(provider_config.get("bootstrap_repo_ref", "")).strip()
        self.bootstrap_worker_env_file = str(
            provider_config.get("worker_env_file", "/opt/mac-orchestrator/config/worker.env")
        ).strip()
        self.bootstrap_plist_label = str(
            provider_config.get("bootstrap_plist_label", "com.mac-orchestrator.agent")
        ).strip() or "com.mac-orchestrator.agent"
        self.bootstrap_log_file = str(
            provider_config.get("bootstrap_log_file", "/var/log/mac-orchestrator-agent.log")
        ).strip()
        self.tags = dict(provider_config.get("tags", {}))
        self.agent_url_template = str(provider_config.get("agent_url_template", "http://{ip}:9001")).strip()

        self.min_nodes = max(0, _cfg_int(provider_config.get("min_nodes", 1), 1))
        self.max_nodes = max(self.min_nodes, _cfg_int(provider_config.get("max_nodes", 8), 8))
        self.scale_up_step = max(1, _cfg_int(provider_config.get("scale_up_step", 1), 1))
        self.scale_down_step = max(1, _cfg_int(provider_config.get("scale_down_step", 1), 1))
        self.scale_cooldown_seconds = max(0, _cfg_int(provider_config.get("scale_cooldown_seconds", 300), 300))
        self.scale_idle_grace_seconds = max(0, _cfg_int(provider_config.get("scale_idle_grace_seconds", 180), 180))
        self.scale_threshold_up = _cfg_float(provider_config.get("scale_threshold_up", 0.80), 0.80)
        self.scale_threshold_down = _cfg_float(provider_config.get("scale_threshold_down", 0.30), 0.30)
        self.available_slots = max(1, _cfg_int(provider_config.get("available_slots", 1), 1))
        self.xcode_versions = list(provider_config.get("xcode_versions", []))
        self.runtimes = list(provider_config.get("runtimes", []))
        self.label_overrides = dict(provider_config.get("labels", {}))
        self.supports_screen_share = bool(provider_config.get("supports_screen_share", True))
        self.cost_per_hour = provider_config.get("cost_per_hour", None)
        self.bootstrap_script = self._load_bootstrap_script(self.bootstrap_template_path)

        self._api_client = _ScalewayAPIClient(
            base_url=self.api_base_url,
            token=self.api_token,
            project_id=self.project_id,
            zone=self.zone,
            server_type=self.server_type,
            os_id=self.os_id,
            boot_volume_gb=self.boot_volume_gb,
            user_data=self.user_data,
        )

    @property
    def _api_managed(self) -> bool:
        return bool(self.api_token and self.project_id and self.zone and self.api_base_url)

    def describe_nodes(self) -> List[NodeProfile]:
        return list(_iter_nodes_from_config(self.provider_name, self.provider_config))

    def sync_nodes(self) -> None:
        static_nodes = self.describe_nodes()
        for node in static_nodes:
            self.store.upsert_node(node)

        if not self._api_managed:
            return

        self._sync_provider_instances()

    def reconcile_capacity(self, metrics: Dict[str, Any]) -> None:
        if not self._api_managed:
            return

        provider_name = metrics.get("provider_name")
        if provider_name != self.provider_name:
            return

        now = time.time()
        state = self.store.get_provider_state(self.provider_name)
        last_scale_ts = float(state.get("last_scale_ts", 0.0) or 0.0)
        if now - last_scale_ts < self.scale_cooldown_seconds:
            return

        current_nodes = int(metrics.get("managed_node_count", 0) or 0)
        active_slots = int(metrics.get("managed_active_slots", 0) or 0)
        available_slots = int(metrics.get("managed_total_slots", 0) or 0)
        utilization = float(metrics.get("utilization", 0.0) or 0.0)

        action = None
        desired_count = None
        if current_nodes < self.min_nodes:
            desired_count = self.min_nodes
            action = "scale_up"
        elif available_slots > 0 and utilization > self.scale_threshold_up:
            desired_count = min(self.max_nodes, current_nodes + self.scale_up_step)
            action = "scale_up"
        elif available_slots > 0 and utilization < self.scale_threshold_down:
            desired_count = max(self.min_nodes, current_nodes - self.scale_down_step)
            action = "scale_down"

        if action not in {"scale_up", "scale_down"} or desired_count is None:
            return

        desired_count = int(desired_count)
        if desired_count == current_nodes:
            return

        try:
            if action == "scale_up":
                count = max(0, desired_count - current_nodes)
                if count > 0:
                    self._scale_up(count)
            else:
                count = max(0, current_nodes - desired_count)
                if count > 0:
                    self._scale_down(count)

            self.store.set_provider_state(
                self.provider_name,
                {
                    "provider": self.provider_name,
                    "last_scale_action": action,
                    "last_scale_ts": now,
                    "last_scale_desired_count": desired_count,
                    "managed_node_count": current_nodes,
                    "managed_total_slots": available_slots,
                    "utilization": utilization,
                    "active_slots": active_slots,
                    "last_error": None,
                },
            )
        except Exception as exc:
            self.store.set_provider_state(
                self.provider_name,
                {
                    "provider": self.provider_name,
                    "last_scale_action": action,
                    "last_error": str(exc),
                    "last_error_at": now,
                    "managed_node_count": current_nodes,
                    "managed_total_slots": available_slots,
                    "utilization": utilization,
                    "active_slots": active_slots,
                },
            )

    def _scale_up(self, count: int) -> None:
        count = int(count or 0)
        if count <= 0:
            return

        for _ in range(count):
            node_id = self._fallback_instance_name()
            labels = self._scale_labels()
            labels["orchestrator_node_id"] = node_id
            user_data = self._bootstrap_user_data(node_id=node_id)

            instance = self._safe_provision_instance(
                1,
                tags=labels,
                user_data=user_data,
                name=node_id,
            )
            if not isinstance(instance, dict):
                continue

            instance_id = self._instance_id(instance) or self._fallback_instance_id()
            self.store.upsert_provider_instance(
                ProviderInstanceProfile(
                    provider=self.provider_name,
                    provider_instance_id=instance_id,
                    node_id=node_id,
                    status="provisioning",
                    desired_status="running",
                    region=str(self.region or "") if self.region else None,
                    zone=self.zone or None,
                    hostname=self._instance_hostname(instance) or node_id,
                    ip=self._extract_ip(instance, public=True),
                    agent_url=self._agent_url_for_instance(instance, node_id=node_id),
                    metadata={
                        "requested_at": time.time(),
                        "requested_by": self.provider_name,
                        "node_id": node_id,
                        "requested_server_name": node_id,
                    },
                )
            )

    def _scale_down(self, count: int) -> None:
        count = int(count or 0)
        if count <= 0:
            return

        now = time.time()
        candidates = self._scalable_nodes_for_termination()
        drained = 0
        for node in candidates:
            if drained >= count:
                break

            instance_id, provider_profile = self._resolve_scale_instance(node)
            if not instance_id:
                continue

            self.store.set_node_status(node.node_id, NodeStatus.DRAINING)
            if provider_profile:
                self.store.set_provider_instance_status(
                    provider_profile.provider_instance_id,
                    desired_status="deleting",
                    status="deprovisioning",
                    node_id=node.node_id,
                )
            with self.store._lock:
                self.store.conn.execute(
                    "UPDATE nodes SET provider_state = ? WHERE node_id = ?",
                    (ProviderState.DRAINING.value, node.node_id),
                )
            self.store.conn.commit()
            try:
                self._safe_delete(instance_id)
                with self.store._lock:
                    self.store.conn.execute(
                        "UPDATE nodes SET status = ?, provider_state = ? WHERE node_id = ?",
                        (NodeStatus.OFFLINE.value, ProviderState.OFFLINE.value, node.node_id),
                    )
                self.store.conn.commit()
                self.store.delete_provider_instance(instance_id)
                with self.store._lock:
                    self.store.conn.execute("DELETE FROM nodes WHERE node_id = ?", (node.node_id,))
                self.store.conn.commit()
                drained += 1
            except Exception as exc:
                self.store.set_provider_state(
                    self.provider_name,
                    {
                        "provider": self.provider_name,
                        "last_error": str(exc),
                        "last_error_at": now,
                        "last_error_action": "scale_down",
                    },
                )
                self.store.set_node_status(node.node_id, NodeStatus.READY)
                with self.store._lock:
                    self.store.conn.execute(
                        "UPDATE nodes SET provider_state = ? WHERE node_id = ?",
                        (ProviderState.READY.value, node.node_id),
                    )
                self.store.conn.commit()
                if provider_profile:
                    self.store.set_provider_instance_status(
                        provider_profile.provider_instance_id,
                        desired_status="running",
                        status="error",
                    )

    def _sync_provider_instances(self) -> None:
        known_instances = self._safe_list_instances()
        live_ids = set()

        for instance in known_instances:
            instance_id = self._instance_id(instance)
            if not instance_id:
                continue

            live_ids.add(instance_id)
            node_id = self._derive_node_id(instance)
            status = self._instance_status(instance)
            provider_state = ProviderState.READY if status == NodeStatus.READY else ProviderState.PROVISIONING

            existing_node = self.store.get_node(node_id)
            if not (
                existing_node
                and existing_node.heartbeat_at
                and (
                    not existing_node.provider_instance_id
                    or existing_node.provider_instance_id in {node_id, instance_id}
                )
            ):
                status = NodeStatus.PROVISIONING
                provider_state = ProviderState.PROVISIONING

            node = NodeProfile(
                node_id=node_id,
                provider=self.provider_name,
                region=self.region or self._extract_region(instance),
                zone=self.zone or self._extract_zone(instance),
                hostname=self._instance_hostname(instance),
                agent_url=self._agent_url_for_instance(instance, node_id=node_id),
                provider_instance_id=instance_id,
                status=status,
                labels=self._instance_labels(instance),
                xcode_versions=list(self.xcode_versions),
                runtime_support=list(self.runtimes),
                memory_mb=instance.get("memory") or instance.get("memory_mb"),
                cpu_cores=instance.get("vcpus") or instance.get("cpu_cores"),
                supports_screen_share=self.supports_screen_share,
                static_or_ephemeral=False,
                available_slots=self.available_slots,
                cost_per_hour=self.cost_per_hour,
                screen_share_url=instance.get("screen_share_url"),
                provider_state=provider_state,
            )
            self.store.upsert_node(node)

            self.store.upsert_provider_instance(
                ProviderInstanceProfile(
                    provider=self.provider_name,
                    provider_instance_id=instance_id,
                    node_id=node_id,
                    status=str(self._api_state(instance)),
                    desired_status="running",
                    region=self.region or self._extract_region(instance),
                    zone=self.zone or self._extract_zone(instance),
                    hostname=self._instance_hostname(instance),
                    ip=self._extract_ip(instance, public=True),
                    agent_url=self._agent_url_for_instance(instance, node_id=node_id),
                    metadata=self._instance_metadata(instance),
                )
            )

        for profile in self.store.list_provider_instances(provider=self.provider_name):
            if profile.provider_instance_id in live_ids:
                continue
            if profile.desired_status not in {"deleting", "deleted"}:
                continue

            if profile.node_id:
                self.store.set_node_status(profile.node_id, NodeStatus.OFFLINE)
            self.store.delete_provider_instance(profile.provider_instance_id)

    def _scalable_nodes_for_termination(self) -> List[NodeProfile]:
        now = time.time()
        nodes = self.store.list_nodes(provider=self.provider_name)
        candidates: List[NodeProfile] = []

        for node in nodes:
            if not self._resolve_scale_instance(node)[0]:
                continue
            if node.status != NodeStatus.READY:
                continue
            if node.provider_state != ProviderState.READY:
                continue
            if node.heartbeat_at is None:
                continue
            if now - float(node.heartbeat_at) < self.scale_idle_grace_seconds:
                continue
            if self.store.get_active_lease_for_node(node.node_id):
                continue

            candidates.append(node)

        candidates.sort(key=lambda item: item.heartbeat_at or 0)
        return candidates

    def _scale_labels(self) -> Dict[str, str]:
        labels = dict(self.label_overrides)
        labels.setdefault("provider", self.provider_name)
        labels.setdefault("orchestrator-managed", "true")
        labels.setdefault("orchestrator-provider", "scaleway")
        return labels

    def _node_scale_labels(self, node_id: str) -> Dict[str, str]:
        labels = self._scale_labels()
        labels["orchestrator_node_id"] = node_id
        return labels

    def _resolve_scale_instance(self, node: NodeProfile) -> tuple[Optional[str], Optional[ProviderInstanceProfile]]:
        if node.provider_instance_id:
            profile = self.store.get_provider_instance(node.provider_instance_id)
            if profile:
                return profile.provider_instance_id, profile

        profile = self.store.get_provider_instance_by_node(node.node_id)
        if profile:
            return profile.provider_instance_id, profile

        if node.provider_instance_id:
            return node.provider_instance_id, None

        return None, None

    def _bootstrap_user_data(self, node_id: str) -> str:
        if self.user_data:
            return self.user_data
        if not self.auto_bootstrap_agent:
            return ""
        if not self.bootstrap_script:
            return ""
        return self._render_bootstrap_script(node_id=node_id)

    def _safe_provision_instance(
        self,
        count: int,
        tags: Dict[str, str],
        *,
        user_data: str = "",
        name: str,
    ) -> Optional[Dict[str, Any]]:
        instances = self._safe_provision_instances(
            count,
            tags=tags,
            name=name,
            user_data=user_data,
            server_type=self.server_type,
            os_id=self.os_id,
        )
        if not instances:
            return None
        first = instances[0]
        return first if isinstance(first, dict) else None

    def _load_bootstrap_script(self, path: str) -> str:
        if not path:
            return ""
        script_path = Path(path).expanduser()
        if not script_path.exists():
            return ""
        try:
            return script_path.read_text(encoding="utf-8")
        except OSError:
            return ""

    def _render_bootstrap_script(self, node_id: str) -> str:
        script_template = self.bootstrap_script or ""
        if not script_template:
            return ""

        agent_config = {
            "agent_id": node_id,
            "orchestrator_url": self.controller_url,
            "agent_secret": self.agent_secret,
            "worker_env_file": self.bootstrap_worker_env_file,
            "provider": self.provider_name,
            "provider_instance_id": node_id,
            "region": self.region,
            "zone": self.zone,
            "hostname": node_id,
            "host": "0.0.0.0",
            "port": 9001,
            "labels": self._scale_labels(),
            "xcode_versions": list(self.xcode_versions),
            "runtime_support": list(self.runtimes),
            "supports_screen_share": bool(self.supports_screen_share),
            "available_slots": self.available_slots,
        }

        rendered = {
            "__REPO_DIR__": str(self.bootstrap_repo_dir),
            "__WORKER_ENV_FILE__": self.bootstrap_worker_env_file,
            "__REPO_URL__": self.bootstrap_repo_url,
            "__REPO_REF__": self.bootstrap_repo_ref,
            "__NODE_ID__": _shell_double_quote(node_id),
            "__NODE_PROVIDER__": _shell_double_quote(self.provider_name),
            "__NODE_REGION__": _shell_double_quote(self.region or ""),
            "__NODE_ZONE__": _shell_double_quote(self.zone or ""),
            "__CONTROLLER_URL__": _shell_double_quote(self.controller_url),
            "__AGENT_SECRET__": _shell_double_quote(self.agent_secret),
            "__AGENT_CONFIG_B64__": _shell_double_quote(
                base64.b64encode(json.dumps(agent_config, sort_keys=True).encode("utf-8")).decode("utf-8")
            ),
            "__LOG_FILE__": _shell_double_quote(self.bootstrap_log_file),
            "__PLIST_LABEL__": _shell_double_quote(self.bootstrap_plist_label),
        }

        rendered_script = script_template
        for key, value in rendered.items():
            rendered_script = rendered_script.replace(key, value)
        return rendered_script

    def _instance_labels(self, instance: Dict[str, Any]) -> Dict[str, str]:
        labels = dict(self.label_overrides)
        raw_labels = instance.get("tags")
        if isinstance(raw_labels, dict):
            for key, value in raw_labels.items():
                if isinstance(key, str) and isinstance(value, str):
                    labels.setdefault(key, value)
        return labels

    def _instance_metadata(self, instance: Dict[str, Any]) -> Dict[str, Any]:
        metadata = dict(instance.get("metadata", {}))
        if not metadata:
            metadata = {}
        metadata.update(
            {
                "provider": self.provider_name,
                "instance_id": self._instance_id(instance),
                "node_id": self._derive_node_id(instance),
            }
        )
        return metadata

    def _instance_id(self, instance: Dict[str, Any]) -> Optional[str]:
        for key in ("id", "instance_id", "uuid", "name"):
            raw = instance.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
        return None

    def _instance_tag(self, instance: Dict[str, Any], key: str) -> Optional[str]:
        raw_tags = instance.get("tags")
        if not isinstance(raw_tags, dict):
            return None
        value = raw_tags.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None

    def _derive_node_id(self, instance: Dict[str, Any]) -> str:
        node_id = self._instance_tag(instance, "orchestrator_node_id")
        if node_id:
            return node_id
        node_id = self._instance_id(instance)
        if node_id:
            return node_id
        return f"{self.instance_prefix}-{uuid.uuid4().hex[:12]}"

    def _fallback_node_id(self, instance_id: str) -> str:
        if instance_id.startswith(self.instance_prefix):
            return instance_id
        return f"{self.instance_prefix}-{instance_id}"

    def _fallback_instance_name(self) -> str:
        return f"{self.instance_prefix}-{int(time.time())}-{uuid.uuid4().hex[:6]}"

    def _fallback_instance_id(self) -> str:
        return self._fallback_instance_name()

    def _instance_hostname(self, instance: Dict[str, Any]) -> str:
        return str(
            instance.get("name")
            or instance.get("hostname")
            or self._instance_id(instance)
            or self.instance_prefix
        )

    def _instance_status(self, instance: Dict[str, Any]) -> NodeStatus:
        state = str(instance.get("status", instance.get("state", "")) or "").lower()
        if state in {"running", "ready", "active", "online", "booted", "started"}:
            return NodeStatus.READY
        if state in {
            "provisioning",
            "starting",
            "booting",
            "creating",
            "stopping",
            "stopped",
            "reinstalling",
            "unknown_status",
        }:
            return NodeStatus.PROVISIONING
        if state in {"error", "failed", "deleting", "deleted"}:
            return NodeStatus.DRAINING
        return NodeStatus.PROVISIONING

    def _api_state(self, instance: Dict[str, Any]) -> str:
        return str(instance.get("status", instance.get("state", "provisioning")) or "provisioning")

    def _extract_region(self, instance: Dict[str, Any]) -> Optional[str]:
        return str(instance.get("region") or self.region or "") or None

    def _extract_zone(self, instance: Dict[str, Any]) -> Optional[str]:
        return str(instance.get("zone") or self.zone or "") or None

    def _extract_ip(self, instance: Dict[str, Any], *, public: bool = True) -> Optional[str]:
        direct = instance.get("ip") or instance.get("public_ip")
        if isinstance(direct, str) and direct.strip():
            return direct.strip()
        if isinstance(direct, dict):
            value = direct.get("address")
            if isinstance(value, str) and value.strip():
                return value.strip()
        if public:
            return None
        private = instance.get("private_ip")
        if isinstance(private, str) and private.strip():
            return private.strip()
        if isinstance(private, dict):
            value = private.get("address")
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    def _agent_url_for_instance(self, instance: Dict[str, Any], *, node_id: str) -> str:
        ip = self._extract_ip(instance, public=True)
        if not ip:
            ip = self._extract_ip(instance, public=False)
            if not ip:
                return ""
        try:
            return self.agent_url_template.format(
                ip=ip,
                hostname=instance.get("hostname") or "",
                node_id=node_id,
                provider=self.provider_name,
            )
        except Exception:
            return f"http://{ip}:9001"

    def _safe_list_instances(self) -> List[Dict[str, Any]]:
        try:
            instances = self._get_api_client().list_instances()
        except Exception:
            return []

        if isinstance(instances, list):
            return [inst for inst in instances if isinstance(inst, dict)]
        if isinstance(instances, dict):
            for key in ("servers", "instances", "items", "vms", "data"):
                value = instances.get(key)
                if isinstance(value, list):
                    return [inst for inst in value if isinstance(inst, dict)]
        return []

    def _safe_provision_instances(
        self,
        count: int,
        labels: Dict[str, str],
        *,
        server_type: Optional[str] = None,
        os_id: Optional[str] = None,
        user_data: str = "",
        name: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        try:
            return self._get_api_client().provision_instances(
                count,
                tags=labels,
                server_type=server_type,
                os_id=os_id,
                user_data=user_data,
                name=name,
            )
        except Exception:
            return []

    def _safe_delete(self, instance_id: str) -> bool:
        self._get_api_client().delete_instance(instance_id)
        return True

    def _get_api_client(self) -> "_ScalewayAPIClient":
        return self._api_client


class _ScalewayAPIClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        project_id: str,
        zone: str,
        *,
        server_type: str = "",
        os_id: str = "",
        boot_volume_gb: int = 0,
        user_data: str = "",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.project_id = project_id
        self.zone = zone
        self.server_type = server_type
        self.os_id = os_id
        self.boot_volume_gb = boot_volume_gb
        self.user_data = user_data

    def list_instances(self) -> List[Dict[str, Any]]:
        payload = self._request("GET", self._servers_path())
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            for key in ("servers", "instances", "items", "data"):
                values = payload.get(key)
                if isinstance(values, list):
                    return values
        return []

    def provision_instances(
        self,
        count: int,
        tags: Dict[str, str],
        *,
        server_type: Optional[str] = None,
        os_id: Optional[str] = None,
        user_data: str = "",
        name: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        if not self.project_id:
            raise RuntimeError("project_id is required for Scaleway managed mode")

        responses: List[Dict[str, Any]] = []
        server_type = (server_type or self.server_type or "").strip()
        if not server_type:
            raise RuntimeError("server_type (or commercial_type) is required for Scaleway managed mode")

        payload_fields = {
            "project_id": self.project_id,
            "zone": self.zone,
            "type": server_type,
        }
        if tags:
            payload_fields["tags"] = tags
        if os_id:
            payload_fields["os_id"] = os_id
        if self.boot_volume_gb > 0:
            payload_fields["boot_volume_gb"] = self.boot_volume_gb

        requested_name = str(name).strip() if name else ""
        for _ in range(int(count)):
            payload_fields["name"] = requested_name if requested_name else self._instance_name()
            if user_data:
                payload_fields["user_data"] = user_data
            elif self.user_data:
                payload_fields["user_data"] = self.user_data

            instance = self._request("POST", self._servers_path(), dict(payload_fields))
            if isinstance(instance, dict):
                responses.append(instance)
        return responses

    def delete_instance(self, instance_id: str) -> bool:
        self._request("DELETE", self._server_path(instance_id))
        return True

    def _instance_name(self) -> str:
        return f"{int(time.time())}-{uuid.uuid4().hex[:8]}"

    def _servers_path(self) -> str:
        return f"/apple-silicon/v1alpha1/zones/{self.zone}/servers"

    def _server_path(self, instance_id: str) -> str:
        return f"/apple-silicon/v1alpha1/zones/{self.zone}/servers/{instance_id}"

    def _request(self, method: str, path: str, payload: Optional[Dict[str, Any]] = None) -> Any:
        url = self.base_url + path
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-Auth-Token": self.token,
        }

        req = urllib_request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib_request.urlopen(req, timeout=30) as response:
                raw = response.read()
        except urllib_error.HTTPError as exc:
            raw = exc.read()
            text = raw.decode("utf-8", errors="replace") if raw else ""
            raise RuntimeError(f"{method} {path} failed: {exc.code} {text}") from exc
        except Exception as exc:
            raise RuntimeError(f"{method} {path} failed: {exc}") from exc

        if not raw:
            return {}
        text = raw.decode("utf-8")
        if not text:
            return {}
        return json.loads(text)


def _iter_nodes_from_config(provider_name: str, cfg: Dict[str, Any]):
    for node_cfg in cfg.get("nodes", []):
        if not isinstance(node_cfg, dict):
            continue

        node_id = str(node_cfg.get("node_id") or node_cfg.get("id") or "")
        if not node_id:
            continue

        yield NodeProfile(
            node_id=node_id,
            provider=provider_name,
            region=node_cfg.get("region"),
            zone=node_cfg.get("zone"),
            hostname=node_cfg.get("hostname") or node_id,
            agent_url=node_cfg.get("agent_url", ""),
            status=NodeStatus.READY,
            labels=dict(node_cfg.get("labels", {})),
            xcode_versions=list(node_cfg.get("xcode_versions", [])),
            runtime_support=list(node_cfg.get("runtimes", [])),
            memory_mb=node_cfg.get("memory_mb"),
            cpu_cores=node_cfg.get("cpu_cores"),
            supports_screen_share=bool(node_cfg.get("supports_screen_share", True)),
            static_or_ephemeral=False,
            available_slots=int(node_cfg.get("available_slots", 1)),
            cost_per_hour=node_cfg.get("cost_per_hour"),
            provider_state=_normalize_provider_state(node_cfg.get("provider_state")),
            screen_share_url=node_cfg.get("screen_share_url"),
        )


def _normalize_provider_state(raw_value: object) -> ProviderState:
    if raw_value in {s.value for s in ProviderState}:
        return ProviderState(raw_value)
    return ProviderState.READY
