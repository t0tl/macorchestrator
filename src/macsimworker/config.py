from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional


class ConfigError(ValueError):
    """Raised when the worker configuration is invalid."""


def _strip_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def load_env_file(path: Path) -> Dict[str, str]:
    data: Dict[str, str] = {}
    if not path.exists():
        return data

    for raw_line in path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ConfigError(f"Invalid env line: {raw_line!r}")
        key, value = line.split("=", 1)
        data[key.strip()] = _strip_quotes(value.strip())
    return data


def _optional_path(value: Optional[str]) -> Optional[Path]:
    if not value:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    return Path(stripped).expanduser()


@dataclass(frozen=True)
class WorkerConfig:
    env_file: Path
    worker_root: Path
    xcode_version: Optional[str]
    xcodes_directory: Path
    service_user: Optional[str]
    service_user_password: Optional[str]
    repo_path: Optional[Path]
    xcode_workspace: Optional[Path]
    xcode_project: Optional[Path]
    xcode_scheme: Optional[str]
    configuration: Optional[str]
    bundle_id: Optional[str]
    derived_data_path: Path
    ios_runtime_version: Optional[str]
    sim_device_type: Optional[str]
    sim_name: Optional[str]
    xcodes_username: Optional[str]
    xcodes_password: Optional[str]
    prebuild_hook: Optional[Path]
    postbuild_hook: Optional[Path]
    log_dir: Path
    state_dir: Path
    artifact_dir: Path
    run_dir: Path

    @classmethod
    def from_env_file(cls, env_file: Optional[str] = None) -> "WorkerConfig":
        repo_root = Path(__file__).resolve().parents[2]
        resolved_env = Path(env_file).expanduser() if env_file else repo_root / "config/worker.env"
        file_data = load_env_file(resolved_env)
        merged = dict(file_data)
        merged.update({key: value for key, value in os.environ.items() if value is not None})

        worker_root = Path(merged.get("WORKER_ROOT", str(repo_root))).expanduser()
        return cls(
            env_file=resolved_env,
            worker_root=worker_root,
            xcode_version=(merged.get("XCODE_VERSION") or "").strip() or None,
            xcodes_directory=Path(merged.get("XCODES_DIRECTORY", "/Applications")).expanduser(),
            service_user=(merged.get("SERVICE_USER") or "").strip() or None,
            service_user_password=(merged.get("SERVICE_USER_PASSWORD") or "").strip() or None,
            repo_path=_optional_path(merged.get("REPO_PATH")),
            xcode_workspace=_optional_path(merged.get("XCODE_WORKSPACE")),
            xcode_project=_optional_path(merged.get("XCODE_PROJECT")),
            xcode_scheme=(merged.get("XCODE_SCHEME") or "").strip() or None,
            configuration=(merged.get("CONFIGURATION") or "").strip() or None,
            bundle_id=(merged.get("BUNDLE_ID") or "").strip() or None,
            derived_data_path=Path(
                merged.get("DERIVED_DATA_PATH", str(worker_root / "derived-data"))
            ).expanduser(),
            ios_runtime_version=(merged.get("IOS_RUNTIME_VERSION") or "").strip() or None,
            sim_device_type=(merged.get("SIM_DEVICE_TYPE") or "").strip() or None,
            sim_name=(merged.get("SIM_NAME") or "").strip() or None,
            xcodes_username=(merged.get("XCODES_USERNAME") or "").strip() or None,
            xcodes_password=(merged.get("XCODES_PASSWORD") or "").strip() or None,
            prebuild_hook=_optional_path(merged.get("PREBUILD_HOOK")),
            postbuild_hook=_optional_path(merged.get("POSTBUILD_HOOK")),
            log_dir=Path(merged.get("LOG_DIR", str(worker_root / "logs"))).expanduser(),
            state_dir=Path(merged.get("STATE_DIR", str(worker_root / "state"))).expanduser(),
            artifact_dir=Path(
                merged.get("ARTIFACT_DIR", str(worker_root / "artifacts"))
            ).expanduser(),
            run_dir=Path(merged.get("RUN_DIR", str(worker_root / "run"))).expanduser(),
        )

    def ensure_directories(self) -> None:
        for path in (
            self.worker_root,
            self.run_dir,
            self.log_dir,
            self.state_dir,
            self.artifact_dir,
            self.derived_data_path,
        ):
            path.mkdir(parents=True, exist_ok=True)

    def require_xcode_install_config(self) -> None:
        missing = []
        if not self.xcode_version:
            missing.append("XCODE_VERSION")
        if missing:
            raise ConfigError(f"Missing required configuration: {', '.join(missing)}")

    def has_build_config(self) -> bool:
        has_container = bool(self.xcode_workspace or self.xcode_project)
        return bool(self.repo_path and has_container and self.xcode_scheme and self.configuration)

    def require_build_config(self) -> None:
        missing = []
        if not self.repo_path:
            missing.append("REPO_PATH")
        if not (self.xcode_workspace or self.xcode_project):
            missing.append("XCODE_WORKSPACE or XCODE_PROJECT")
        if not self.xcode_scheme:
            missing.append("XCODE_SCHEME")
        if not self.configuration:
            missing.append("CONFIGURATION")
        if missing:
            raise ConfigError(f"Missing required configuration: {', '.join(missing)}")

    def require_build_output_config(self) -> None:
        if not self.configuration:
            raise ConfigError("Missing required configuration: CONFIGURATION")

    def has_simulator_config(self) -> bool:
        return bool(self.ios_runtime_version and self.sim_device_type and self.sim_name)

    def require_simulator_config(self) -> None:
        missing = []
        if not self.ios_runtime_version:
            missing.append("IOS_RUNTIME_VERSION")
        if not self.sim_device_type:
            missing.append("SIM_DEVICE_TYPE")
        if not self.sim_name:
            missing.append("SIM_NAME")
        if missing:
            raise ConfigError(f"Missing required configuration: {', '.join(missing)}")

    def require_bundle_id(self, bundle_id: Optional[str] = None) -> str:
        resolved = (bundle_id or self.bundle_id or "").strip()
        if not resolved:
            raise ConfigError("Missing required configuration: BUNDLE_ID")
        return resolved

    def xcode_container_args(self) -> list[str]:
        self.require_build_config()
        if self.xcode_workspace:
            return ["-workspace", str(self.xcode_workspace)]
        return ["-project", str(self.xcode_project)]
