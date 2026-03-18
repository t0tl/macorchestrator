from __future__ import annotations

from typing import Any, Dict, List

from ..models import NodeProfile, NodeStatus, ProviderState
from ..provider_base import ProviderAdapter


class LocalProvider(ProviderAdapter):
    provider_type = "local"

    def describe_nodes(self) -> List[NodeProfile]:
        nodes: List[NodeProfile] = []
        for node_cfg in self.provider_config.get("nodes", []):
            if not isinstance(node_cfg, dict):
                continue
            node_id = str(node_cfg.get("node_id") or node_cfg.get("id") or "")
            if not node_id:
                continue
            nodes.append(
                NodeProfile(
                    node_id=node_id,
                    provider=self.provider_name,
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
                static_or_ephemeral=True,
                available_slots=int(node_cfg.get("available_slots", 1)),
                cost_per_hour=node_cfg.get("cost_per_hour"),
                provider_state=_normalize_provider_state(node_cfg.get("provider_state")),
                screen_share_url=node_cfg.get("screen_share_url"),
            )
            )
        return nodes


def _normalize_provider_state(raw_value: object) -> ProviderState:
    if raw_value in {s.value for s in ProviderState}:
        return ProviderState(raw_value)
    return ProviderState.READY

    def sync_nodes(self) -> None:
        for node in self.describe_nodes():
            self.store.upsert_node(node)
