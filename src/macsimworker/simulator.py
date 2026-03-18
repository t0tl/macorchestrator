from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Dict, Optional

from .config import WorkerConfig
from .shell import CommandResult, run_command


Runner = Callable[..., CommandResult]


class SimulatorManager:
    def __init__(self, config: WorkerConfig, runner: Runner = run_command):
        self.config = config
        self.runner = runner

    def _run(self, *args: str, check: bool = True) -> CommandResult:
        return self.runner(["xcrun", "simctl", *args], check=check)

    def _json(self, *args: str) -> Dict[str, object]:
        result = self._run(*args, "--json")
        return json.loads(result.stdout or "{}")

    def validate_simctl(self) -> Dict[str, object]:
        return self._json("list", "devices")

    def list_runtimes(self) -> list[dict]:
        payload = self._json("list", "runtimes")
        return payload.get("runtimes", [])

    def list_device_types(self) -> list[dict]:
        payload = self._json("list", "devicetypes")
        return payload.get("devicetypes", [])

    def list_devices(self) -> Dict[str, list[dict]]:
        payload = self._json("list", "devices")
        return payload.get("devices", {})

    def resolve_runtime_identifier(self, runtime_spec: str) -> str:
        needle = runtime_spec.strip().lower()
        available_names: list[str] = []
        for runtime in self.list_runtimes():
            identifier = runtime.get("identifier", "")
            name = runtime.get("name", "")
            version = str(runtime.get("version", ""))
            if runtime.get("isAvailable", True):
                available_names.append(str(name))
            values = {
                identifier.lower(),
                name.lower(),
                version.lower(),
                version.replace("-", ".").lower(),
                version.replace(".", "-").lower(),
            }
            if needle in values or needle == name.lower().removeprefix("ios "):
                if runtime.get("isAvailable", True):
                    return identifier
        if available_names:
            raise RuntimeError(
                f"Unable to resolve iOS runtime {runtime_spec!r}. Available runtimes: {', '.join(sorted(available_names))}"
            )
        raise RuntimeError(f"Unable to resolve iOS runtime {runtime_spec!r}. No iOS simulator runtimes are installed.")

    def resolve_device_type_identifier(self, device_spec: str) -> str:
        needle = device_spec.strip().lower()
        for device_type in self.list_device_types():
            identifier = device_type.get("identifier", "")
            name = device_type.get("name", "")
            if needle in {identifier.lower(), name.lower()}:
                return identifier
        raise RuntimeError(f"Unable to resolve simulator device type {device_spec!r}")

    def find_device(self, name: str, runtime_identifier: Optional[str] = None) -> Optional[dict]:
        devices = self.list_devices()
        runtimes = [runtime_identifier] if runtime_identifier else devices.keys()
        for runtime in runtimes:
            for device in devices.get(runtime, []):
                if device.get("name") == name and device.get("isAvailable", True):
                    match = dict(device)
                    match["runtimeIdentifier"] = runtime
                    return match
        return None

    def device_status(self, udid: str) -> Optional[dict]:
        devices = self.list_devices()
        for runtime_identifier, runtime_devices in devices.items():
            for device in runtime_devices:
                if device.get("udid") == udid:
                    match = dict(device)
                    match["runtimeIdentifier"] = runtime_identifier
                    return match
        return None

    def create_or_get(self, *, ignore_existing: bool = False) -> tuple[str, bool]:
        self.config.require_simulator_config()
        runtime_identifier = self.resolve_runtime_identifier(str(self.config.ios_runtime_version))
        existing = None if ignore_existing else self.find_device(str(self.config.sim_name), runtime_identifier)
        if existing:
            return existing["udid"], False

        device_type_identifier = self.resolve_device_type_identifier(str(self.config.sim_device_type))
        result = self._run(
            "create",
            str(self.config.sim_name),
            device_type_identifier,
            runtime_identifier,
        )
        return result.stdout.strip(), True

    def delete(self, udid: str) -> None:
        self._run("delete", udid)

    def erase(self, udid: str) -> None:
        self._run("erase", udid)

    def shutdown(self, udid: str) -> None:
        self._run("shutdown", udid, check=False)

    def boot(self, udid: str) -> None:
        self._run("boot", udid, check=False)
        self._run("bootstatus", udid, "-b")

    def ensure_booted(self, udid: str) -> dict:
        status = self.device_status(udid)
        if not status:
            raise RuntimeError(f"Simulator {udid} does not exist")
        if status.get("state") != "Booted":
            self.boot(udid)
            status = self.device_status(udid)
        return status or {}

    def install_app(self, udid: str, app_path: Path) -> None:
        self._run("install", udid, str(app_path))

    def launch_app(self, udid: str, bundle_id: str) -> str:
        result = self._run("launch", udid, bundle_id)
        return result.stdout.strip()

    def terminate_app(self, udid: str, bundle_id: str) -> None:
        self._run("terminate", udid, bundle_id, check=False)

    def take_screenshot(self, udid: str, output_path: Path) -> Path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        self._run("io", udid, "screenshot", str(output_path))
        return output_path

    def describe(self, udid: Optional[str]) -> dict:
        if not udid:
            return {"exists": False}
        status = self.device_status(udid)
        if not status:
            return {"exists": False, "udid": udid}
        return {"exists": True, **status}
