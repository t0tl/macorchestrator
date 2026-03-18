from __future__ import annotations

import json
import os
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


class MacStadiumProvider(ProviderAdapter):
    provider_type = "macstadium"

    def __init__(self, provider_name: str, provider_config: Dict[str, Any], store):
        super().__init__(provider_name, provider_config, store)
        self.api_mode = str(provider_config.get("api_mode", "orka3")).strip().lower()
        self.api_base_url = str(provider_config.get("api_base_url", "")).strip()
        self.api_token = str(
            provider_config.get("api_token", os.environ.get("MACSTADIUM_API_TOKEN", "")).strip()
        )
        self.api_namespace = str(provider_config.get("namespace", "")).strip()
        self.template_id = str(provider_config.get("template_id", "")).strip()
        self.instance_prefix = str(provider_config.get("instance_prefix", self.provider_name)).strip() or self.provider_name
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
        self.labels = dict(provider_config.get("labels", {}))
        self.supports_screen_share = bool(provider_config.get("supports_screen_share", True))
        self.cost_per_hour = provider_config.get("cost_per_hour", None)
        self.region = provider_config.get("region")
        self.zone = provider_config.get("zone")
        self._api_client = _MacStadiumAPIClient(
            self.api_base_url,
            self.api_token,
            self.api_namespace,
            template_id=self.template_id,
            api_mode=self.api_mode,
        )

    def describe_nodes(self) -> List[NodeProfile]:
        return list(_iter_nodes_from_config(self.provider_name, self.provider_config))

    def sync_nodes(self) -> None:
        # Keep static node registration for compatibility.
        static_nodes = self.describe_nodes()
        for node in static_nodes:
            self.store.upsert_node(node)

        if not self._api_managed:
            min_nodes = int(self.provider_config.get("min_warm_nodes", 0))
            if min_nodes > 0 and len([node for node in static_nodes if node.status == NodeStatus.READY]) < min_nodes:
                command = self.provider_config.get("warm_pool_command")
                if isinstance(command, str) and command.strip():
                    import subprocess

                    subprocess.run(command, shell=True, check=False)
            return

        self._sync_provider_instances()

    def reconcile_capacity(self, metrics: Dict[str, Any]) -> None:
        if not self._api_managed:
            return

        provider_name = metrics.get("provider_name")
        if provider_name != self.provider_name:
            return

        now = time.time()
        current_nodes = int(metrics.get("managed_node_count", 0) or 0)
        active_slots = int(metrics.get("managed_active_slots", 0) or 0)
        available_slots = int(metrics.get("managed_total_slots", 0) or 0)
        utilization = float(metrics.get("utilization", 0.0) or 0.0)

        state = self.store.get_provider_state(self.provider_name)
        last_scale_ts = float(state.get("last_scale_ts", 0.0) or 0.0)
        if now - last_scale_ts < self.scale_cooldown_seconds:
            return

        action = None
        desired_count = None
        try:
            if current_nodes < self.min_nodes:
                desired_count = self.min_nodes
                action = "scale_up"
            elif available_slots > 0 and utilization > self.scale_threshold_up:
                desired_count = min(self.max_nodes, current_nodes + self.scale_up_step)
                action = "scale_up"
            elif available_slots > 0 and utilization < self.scale_threshold_down:
                desired_count = max(self.min_nodes, current_nodes - self.scale_down_step)
                action = "scale_down"
        except Exception:
            desired_count = None
            action = None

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
                    "utilization": utilization,
                },
            )

    @property
    def _api_managed(self) -> bool:
        return bool(self.api_base_url and self.api_token and self.template_id)

    def _sync_provider_instances(self) -> None:
        if not self._api_managed:
            return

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

            if not (existing_node and existing_node.heartbeat_at and existing_node.provider_instance_id == instance_id):
                status = NodeStatus.PROVISIONING
                provider_state = ProviderState.PROVISIONING

            node = NodeProfile(
                node_id=node_id,
                provider=self.provider_name,
                region=self.region,
                zone=self.zone,
                hostname=self._instance_hostname(instance),
                agent_url=self._agent_url_for_instance(instance, node_id=node_id),
                provider_instance_id=instance_id,
                status=status,
                labels=self._instance_labels(instance),
                xcode_versions=list(self.xcode_versions),
                runtime_support=list(self.runtimes),
                memory_mb=instance.get("memory_mb"),
                cpu_cores=instance.get("cpu_cores"),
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
                    region=self.region or instance.get("region"),
                    zone=self.zone or instance.get("zone"),
                    hostname=self._instance_hostname(instance),
                    ip=instance.get("ip"),
                    agent_url=self._agent_url_for_instance(instance, node_id=node_id),
                    metadata=self._instance_metadata(instance),
                )
            )

        # Clean up provider-instance records that are explicitly marked as deleting but no longer exist.
        for instance_profile in self.store.list_provider_instances(provider=self.provider_name):
            if (
                instance_profile.provider_instance_id in live_ids
                or instance_profile.desired_status not in {"deleting", "deleted"}
            ):
                continue
            if instance_profile.node_id:
                self.store.set_node_status(instance_profile.node_id, NodeStatus.OFFLINE)
            self.store.delete_provider_instance(instance_profile.provider_instance_id)

    def _scale_up(self, count: int) -> None:
        count = int(count or 0)
        if count <= 0:
            return

        provisioned = self._safe_provision_instances(count, self._scale_labels())
        for instance in provisioned:
            if not isinstance(instance, dict):
                continue

            instance_name = self._instance_id_for_fallback(instance)
            instance_id = self._instance_id(instance) or self._instance_id_fallback(instance_name)
            self.store.upsert_provider_instance(
                ProviderInstanceProfile(
                    provider=self.provider_name,
                    provider_instance_id=instance_id,
                    node_id=self._derive_node_id(instance) or instance_name,
                    status="provisioning",
                    desired_status="running",
                    region=self.region,
                    zone=self.zone,
                    metadata={
                        "requested_at": time.time(),
                        "instance_name": instance_name,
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
            if not node.provider_instance_id:
                continue
            if not self.store.get_active_lease_for_node(node.node_id):
                self.store.set_node_status(node.node_id, NodeStatus.DRAINING)
                self.store.set_provider_instance_status(
                    node.provider_instance_id,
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
                    self._safe_delete(node.provider_instance_id)
                    with self.store._lock:
                        self.store.conn.execute(
                            "UPDATE nodes SET status = ?, provider_state = ? WHERE node_id = ?",
                            (NodeStatus.OFFLINE.value, ProviderState.OFFLINE.value, node.node_id),
                        )
                        self.store.conn.execute("DELETE FROM nodes WHERE node_id = ?", (node.node_id,))
                    self.store.conn.commit()
                    self.store.delete_provider_instance(node.provider_instance_id)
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
                    self.store.set_provider_instance_status(
                        node.provider_instance_id,
                        desired_status="running",
                        status="error",
                    )

    def _scale_labels(self) -> Dict[str, str]:
        labels = dict(self.labels)
        labels.setdefault("provider", self.provider_name)
        labels.setdefault("orchestrator-managed", "true")
        return labels

    def _instance_labels(self, instance: Dict[str, Any]) -> Dict[str, str]:
        labels = dict(self.labels)
        for key, value in instance.get("labels", {}).items():
            if isinstance(key, str) and isinstance(value, str):
                labels.setdefault(key, value)
        return labels

    def _instance_metadata(self, instance: Dict[str, Any]) -> Dict[str, Any]:
        metadata = dict(instance.get("metadata", {}))
        metadata.update(
            {
                "provider": self.provider_name,
                "instance_id": self._instance_id(instance),
            }
        )
        return metadata

    def _instance_id(self, instance: Dict[str, Any]) -> Optional[str]:
        for key in ("id", "instance_id", "name"):
            raw = instance.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
        return None

    def _derive_node_id(self, instance: Dict[str, Any]) -> str:
        node_id = self._instance_id(instance)
        return node_id or str(instance.get("name") or f"{self.instance_prefix}-{uuid.uuid4().hex[:8]}")

    def _instance_hostname(self, instance: Dict[str, Any]) -> str:
        return str(
            instance.get("hostname")
            or instance.get("name")
            or self._instance_id(instance)
            or self.instance_prefix
        )

    def _instance_status(self, instance: Dict[str, Any]) -> NodeStatus:
        state = str(instance.get("state", "") or "").lower()
        if state in {"running", "ready", "active", "online"}:
            return NodeStatus.READY
        if state in {"provisioning", "creating", "booting"}:
            return NodeStatus.PROVISIONING
        if state in {"draining", "deleting"}:
            return NodeStatus.DRAINING
        return NodeStatus.READY

    def _api_state(self, instance: Dict[str, Any]) -> str:
        state = str(instance.get("state", "") or "")
        return state or "provisioning"

    def _agent_url_for_instance(self, instance: Dict[str, Any], *, node_id: str) -> str:
        candidate = str(instance.get("agent_url", "") or "")
        if candidate:
            return candidate
        ip = instance.get("ip") or instance.get("public_ip") or instance.get("private_ip")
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

    def _instance_id_fallback(self, instance_name: str) -> str:
        return f"{instance_name}-{uuid.uuid4().hex[:6]}"

    def _scalable_nodes_for_termination(self) -> List[NodeProfile]:
        now = time.time()
        nodes = self.store.list_nodes(provider=self.provider_name)
        candidates: List[NodeProfile] = []
        for node in nodes:
            if not node.provider_instance_id:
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

    def _safe_list_instances(self) -> List[Dict[str, Any]]:
        try:
            instances = self._get_api_client().list_instances()
        except Exception:
            return []
        if isinstance(instances, list):
            return [inst for inst in instances if isinstance(inst, dict)]
        if isinstance(instances, dict):
            for key in ("instances", "vms", "items", "data"):
                value = instances.get(key)
                if isinstance(value, list):
                    return [inst for inst in value if isinstance(inst, dict)]
        return []

    def _safe_provision(self, instance_name: str, labels: Dict[str, str]) -> Optional[Dict[str, Any]]:
        responses = self._safe_provision_instances(1, labels)
        if not responses:
            return None
        first = responses[0]
        return first if isinstance(first, dict) else None

    def _safe_provision_instances(
        self,
        count: int,
        labels: Dict[str, str],
    ) -> List[Dict[str, Any]]:
        try:
            return self._get_api_client().provision_instances(count, labels)
        except Exception:
            return []

    def _instance_id_for_fallback(self, instance: Dict[str, Any]) -> str:
        return self._instance_id(instance) or f"{self.instance_prefix}-{int(time.time())}-{uuid.uuid4().hex[:6]}"

    def _safe_delete(self, instance_id: str) -> bool:
        self._get_api_client().delete_instance(instance_id)
        return True

    def _get_api_client(self) -> "_MacStadiumAPIClient":
        return self._api_client


class _MacStadiumAPIClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        namespace: str = "",
        *,
        template_id: str = "",
        api_mode: str = "orka3",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.namespace = namespace.strip()
        self.template_id = template_id
        self.api_mode = api_mode

    def list_instances(self) -> List[Dict[str, Any]]:
        payload = self._request("GET", self._instances_path())
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            for key in ("items", "instances", "vms", "data"):
                candidates = payload.get(key)
                if isinstance(candidates, list):
                    return candidates
        return []

    def provision_instance(self, instance_name: str, template_id: str, labels: Dict[str, str]) -> Dict[str, Any]:
        payload = {
            "name": instance_name,
            "template": template_id,
            "labels": labels,
        }
        return self._request("POST", self._instances_path(), payload)

    def provision_instances(
        self,
        count: int,
        labels: Dict[str, str],
        template_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        template_id = template_id or self.template_id
        if not template_id:
            return []

        responses: List[Dict[str, Any]] = []
        for _ in range(int(count)):
            instance_name = f"{self.template_id or 'instance'}-{int(time.time())}-{uuid.uuid4().hex[:6]}"
            payload = {
                "name": instance_name,
                "template": template_id,
                "labels": labels,
            }
            instance = self._request("POST", self._instances_path(), payload)
            if isinstance(instance, dict):
                responses.append(instance)
        return responses

    def delete_instance(self, instance_id: str) -> bool:
        self._request("DELETE", self._instance_path(instance_id))
        return True

    def _instances_path(self) -> str:
        if self.namespace:
            return f"/namespaces/{self.namespace}/instances"
        if self.api_mode == "orka3":
            return "/v1/instances"
        return "/instances"

    def _instance_path(self, instance_id: str) -> str:
        if self.namespace:
            return f"/namespaces/{self.namespace}/instances/{instance_id}"
        if self.api_mode == "orka3":
            return f"/v1/instances/{instance_id}"
        return f"/instances/{instance_id}"

    def _request(self, method: str, path: str, payload: Optional[Dict[str, Any]] = None) -> Any:
        url = self.base_url + path
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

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
            supports_screen_share=bool(node_cfg.get("supports_screen_share", False)),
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
