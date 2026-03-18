from __future__ import annotations

import subprocess
from typing import Any, Dict, List

from ..models import NodeProfile, NodeStatus, ProviderState
from ..provider_base import ProviderAdapter


class MacStadiumProvider(ProviderAdapter):
    provider_type = "macstadium"

    def describe_nodes(self) -> List[NodeProfile]:
        return list(_iter_nodes_from_config(self.provider_name, self.provider_config))

    def sync_nodes(self) -> None:
        nodes = self.describe_nodes()
        for node in nodes:
            self.store.upsert_node(node)

        min_nodes = int(self.provider_config.get("min_warm_nodes", 0))
        if min_nodes > 0 and len([node for node in nodes if node.status == NodeStatus.READY]) < min_nodes:
            command = self.provider_config.get("warm_pool_command")
            if isinstance(command, str) and command.strip():
                # Intentionally best-effort: operators can wire a script that talks to MacStadium API.
                subprocess.run(command, shell=True, check=False)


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
