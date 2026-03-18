from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Optional

from .config import WorkerConfig
from .shell import CommandError, CommandResult, run_command


Runner = Callable[..., CommandResult]


@dataclass
class BuildResult:
    app_path: Path
    log_path: Path
    derived_data_path: Path


class BuildManager:
    def __init__(self, config: WorkerConfig, runner: Runner = run_command):
        self.config = config
        self.runner = runner

    def _run_hook(self, hook: Optional[Path], extra_env: Dict[str, str]) -> None:
        if not hook:
            return
        self.config.require_build_config()
        repo_path = self.config.repo_path
        assert repo_path is not None
        env = dict(extra_env)
        env.update(
            {
                "REPO_PATH": str(repo_path),
                "DERIVED_DATA_PATH": str(self.config.derived_data_path),
            }
        )
        self.runner(["/bin/bash", str(hook)], cwd=repo_path, env=env)

    def build(self, sim_udid: Optional[str] = None) -> BuildResult:
        self.config.require_build_config()
        self.config.ensure_directories()
        repo_path = self.config.repo_path
        assert repo_path is not None

        self.config.derived_data_path.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        log_path = self.config.log_dir / f"xcodebuild-{timestamp}.log"
        env: Dict[str, str] = {}
        if sim_udid:
            env["SIMULATOR_UDID"] = sim_udid
        self._run_hook(self.config.prebuild_hook, env)

        destination = (
            f"platform=iOS Simulator,id={sim_udid}"
            if sim_udid
            else "generic/platform=iOS Simulator"
        )
        command = [
            "xcodebuild",
            *self.config.xcode_container_args(),
            "-scheme",
            str(self.config.xcode_scheme),
            "-configuration",
            str(self.config.configuration),
            "-sdk",
            "iphonesimulator",
            "-destination",
            destination,
            "-derivedDataPath",
            str(self.config.derived_data_path),
            "build",
        ]
        result = self.runner(command, cwd=repo_path, check=False)
        log_path.write_text(result.stdout + result.stderr)
        if result.returncode != 0:
            raise CommandError("xcodebuild failed", result)

        app_path = self.find_built_app()
        env["APP_PATH"] = str(app_path)
        self._run_hook(self.config.postbuild_hook, env)
        return BuildResult(
            app_path=app_path,
            log_path=log_path,
            derived_data_path=self.config.derived_data_path,
        )

    def find_built_app(self) -> Path:
        self.config.require_build_output_config()
        configuration = str(self.config.configuration)
        products_root = self.config.derived_data_path / "Build" / "Products"
        candidates = sorted(
            products_root.glob(f"{configuration}-iphonesimulator/*.app"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        if not candidates:
            candidates = sorted(
                products_root.glob("**/*.app"),
                key=lambda path: path.stat().st_mtime,
                reverse=True,
            )
        if not candidates:
            raise RuntimeError(f"No built .app found in {products_root}")
        return candidates[0]
