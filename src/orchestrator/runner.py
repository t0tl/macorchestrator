from __future__ import annotations

import threading
import time
from typing import Optional

from .config import AgentConfig, OrchestratorConfig
from .controller import OrchestratorHTTPServer, ControllerAPI
from .node_agent import MacNodeAgent
from .provider_base import build_provider_instances
from .scheduler import Scheduler
from .storage import OrchestratorStore


class SchedulerLoop:
    def __init__(self, scheduler: Scheduler, interval: int = 5):
        self.scheduler = scheduler
        self.interval = interval
        self.stop_event = threading.Event()
        self.thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=2)

    def _run(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.scheduler.dispatch()
            except Exception:
                pass
            self.stop_event.wait(self.interval)


def run_controller(config_path: Optional[str] = None) -> None:
    config = OrchestratorConfig.load(config_path)
    store = OrchestratorStore(config.db_path)
    providers = build_provider_instances(config.providers, store)
    scheduler = Scheduler(
        store=store,
        providers=providers,
        config=config,
        default_node_secret=config.agent_shared_secret,
    )
    loop = SchedulerLoop(scheduler, interval=config.dispatch_interval_seconds)
    loop.start()

    server = OrchestratorHTTPServer(
        (config.api_host, config.api_port),
        ControllerAPI,
        store=store,
        scheduler=scheduler,
        config=config,
    )

    try:
        server.serve_forever()
    finally:
        loop.stop()
        server.server_close()
        store.close()


def run_agent(config_path: Optional[str] = None) -> None:
    config = AgentConfig.load(config_path)
    if not config.agent_secret:
        raise RuntimeError("MAC_NODE_SECRET / agent_secret is required")
    MacNodeAgent(config).start()
