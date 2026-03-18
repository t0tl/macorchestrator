from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, List

from .models import NodeProfile
from .storage import OrchestratorStore


class ProviderAdapter(ABC):
    provider_name: str
    provider_type: str

    def __init__(self, provider_name: str, provider_config: Dict[str, Any], store: OrchestratorStore):
        self.provider_name = provider_name
        self.provider_config = provider_config
        self.store = store

    @abstractmethod
    def sync_nodes(self) -> None:
        raise NotImplementedError

    @abstractmethod
    def describe_nodes(self) -> List[NodeProfile]:
        raise NotImplementedError

    def reconcile_capacity(self, metrics: Dict[str, Any]) -> None:
        return


def build_provider_instances(configs: List[Dict[str, Any]], store: OrchestratorStore):
    from .providers.macstadium import MacStadiumProvider
    from .providers.scaleway import ScalewayProvider
    from .providers.local import LocalProvider

    providers = []
    for idx, cfg in enumerate(configs):
        ptype = str(cfg.get("type", "")).strip().lower()
        name = str(cfg.get("name", f"{ptype}-{idx}"))

        if ptype == "macstadium":
            providers.append(MacStadiumProvider(name, cfg, store))
        elif ptype == "scaleway":
            providers.append(ScalewayProvider(name, cfg, store))
        elif ptype == "local":
            providers.append(LocalProvider(name, cfg, store))
        else:
            raise ValueError(f"unsupported provider type: {ptype}")
    return providers
