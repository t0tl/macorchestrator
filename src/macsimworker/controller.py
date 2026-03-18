from __future__ import annotations

from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from .build import BuildManager
from .config import WorkerConfig
from .simulator import SimulatorManager
from .state import StateStore


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class WorkerController:
    def __init__(
        self,
        config: WorkerConfig,
        *,
        simulator: Optional[SimulatorManager] = None,
        builder: Optional[BuildManager] = None,
        state_store: Optional[StateStore] = None,
    ):
        self.config = config
        self.config.ensure_directories()
        self.simulator = simulator or SimulatorManager(config)
        self.builder = builder or BuildManager(config)
        self.state_store = state_store or StateStore(config.state_dir)

    def status(self) -> Dict[str, Any]:
        state = self.state_store.read()
        try:
            simulator_status = self.simulator.describe(state.get("sim_udid"))
        except Exception as exc:  # noqa: BLE001
            simulator_status = {
                "exists": False,
                "udid": state.get("sim_udid"),
                "error": str(exc),
            }
        return {
            "host_status": state.get("host_status"),
            "xcode_version": self.config.xcode_version,
            "xcodes_directory": str(self.config.xcodes_directory),
            "build_configured": self.config.has_build_config(),
            "simulator_configured": self.config.has_simulator_config(),
            "simulator": simulator_status,
            "paths": {
                "repo_path": str(self.config.repo_path) if self.config.repo_path else None,
                "derived_data_path": str(self.config.derived_data_path),
                "log_dir": str(self.config.log_dir),
                "artifact_dir": str(self.config.artifact_dir),
            },
            "state": state,
        }

    def build(self) -> Dict[str, Any]:
        def action() -> Dict[str, Any]:
            self.config.require_build_config()
            with self.state_store.action_lock():
                self._update_state(host_status="building", last_error=None, last_error_at=None)
                sim_udid = self._current_valid_sim_udid()
                result = self.builder.build(sim_udid=sim_udid)
                self._update_state(
                    host_status="ready",
                    last_app_path=str(result.app_path),
                    last_build_log=str(result.log_path),
                    last_error=None,
                    last_error_at=None,
                )
                return {
                    "built_at": utc_now(),
                    "app_path": str(result.app_path),
                    "log_path": str(result.log_path),
                    "sim_udid": sim_udid,
                }

        return self._guarded(action)

    def install(self, app_path: Optional[str] = None) -> Dict[str, Any]:
        def action() -> Dict[str, Any]:
            self.config.require_simulator_config()
            with self.state_store.action_lock():
                self._update_state(host_status="installing", last_error=None, last_error_at=None)
                udid = self._ensure_simulator(ignore_existing=False)
                self.simulator.ensure_booted(udid)
                app = Path(app_path) if app_path else self._current_app_path()
                self.simulator.install_app(udid, app)
                self._update_state(host_status="ready", last_app_path=str(app))
                return {"installed_at": utc_now(), "app_path": str(app), "sim_udid": udid}

        return self._guarded(action)

    def launch(self, bundle_id: Optional[str] = None) -> Dict[str, Any]:
        def action() -> Dict[str, Any]:
            self.config.require_simulator_config()
            resolved_bundle_id = self.config.require_bundle_id(bundle_id)
            with self.state_store.action_lock():
                self._update_state(host_status="launching", last_error=None, last_error_at=None)
                udid = self._ensure_simulator(ignore_existing=False)
                self.simulator.ensure_booted(udid)
                launch_output = self.simulator.launch_app(udid, resolved_bundle_id)
                self._update_state(host_status="ready")
                return {
                    "launched_at": utc_now(),
                    "bundle_id": resolved_bundle_id,
                    "sim_udid": udid,
                    "launch_output": launch_output,
                }

        return self._guarded(action)

    def reset(self) -> Dict[str, Any]:
        def action() -> Dict[str, Any]:
            self.config.require_simulator_config()
            with self.state_store.action_lock():
                self._update_state(host_status="resetting", last_error=None, last_error_at=None)
                udid = self._ensure_simulator(ignore_existing=False)
                with suppress(Exception):
                    self.simulator.terminate_app(udid, self.config.require_bundle_id())
                self.simulator.erase(udid)
                sim_state = self.simulator.ensure_booted(udid)
                self._update_state(host_status="ready", last_app_path=None)
                return {"reset_at": utc_now(), "sim_udid": udid, "simulator": sim_state}

        return self._guarded(action)

    def recreate_sim(self, *, ignore_existing: bool = False) -> Dict[str, Any]:
        def action() -> Dict[str, Any]:
            self.config.require_simulator_config()
            with self.state_store.action_lock():
                self._update_state(host_status="creating-sim", last_error=None, last_error_at=None)
                current = self.state_store.read().get("sim_udid")
                if current and not ignore_existing:
                    with suppress(Exception):
                        self.simulator.shutdown(str(current))
                    with suppress(Exception):
                        self.simulator.delete(str(current))
                    self._update_state(sim_udid=None)

                udid, created = self.simulator.create_or_get(ignore_existing=ignore_existing)
                sim_state = self.simulator.ensure_booted(udid)
                self._update_state(host_status="ready", sim_udid=udid)
                return {"sim_udid": udid, "created": created, "simulator": sim_state}

        return self._guarded(action)

    def screenshot(self, output_path: Optional[str] = None) -> Dict[str, Any]:
        def action() -> Dict[str, Any]:
            self.config.require_simulator_config()
            with self.state_store.action_lock():
                udid = self._ensure_simulator(ignore_existing=False)
                self.simulator.ensure_booted(udid)
                destination = (
                    Path(output_path)
                    if output_path
                    else self.config.artifact_dir
                    / f"screenshot-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.png"
                )
                screenshot_path = self.simulator.take_screenshot(udid, destination)
                return {"path": str(screenshot_path), "sim_udid": udid}

        return self._guarded(action)

    def logs(self, limit: int = 10) -> Dict[str, Any]:
        files = sorted(
            self.config.log_dir.glob("*"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )[:limit]
        return {"logs": [str(path) for path in files]}

    def _ensure_simulator(self, ignore_existing: bool) -> str:
        self.config.require_simulator_config()
        current_udid = self._current_valid_sim_udid()
        if current_udid:
            return current_udid
        created_udid, _created = self.simulator.create_or_get(ignore_existing=ignore_existing)
        self._update_state(sim_udid=created_udid)
        return created_udid

    def _current_valid_sim_udid(self) -> Optional[str]:
        state = self.state_store.read()
        udid = state.get("sim_udid")
        if not udid:
            return None
        try:
            if self.simulator.device_status(str(udid)):
                return str(udid)
        except Exception:  # noqa: BLE001
            pass
        return None

    def _current_app_path(self) -> Path:
        state = self.state_store.read()
        app_path = state.get("last_app_path")
        if app_path and Path(str(app_path)).exists():
            return Path(str(app_path))
        return self.builder.find_built_app()

    def _update_state(self, **updates: Any) -> None:
        with self.state_store.transaction() as state:
            state.update(updates)

    def _guarded(self, action: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
        try:
            return action()
        except Exception as exc:  # noqa: BLE001
            self._update_state(host_status="error", last_error=str(exc), last_error_at=utc_now())
            raise
