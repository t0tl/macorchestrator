import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from macsimworker.config import ConfigError, WorkerConfig  # noqa: E402


class WorkerConfigTests(unittest.TestCase):
    def write_env(self, directory: Path, lines: list[str]) -> Path:
        env = directory / "worker.env"
        env.write_text("\n".join(lines))
        return env

    def test_loads_minimal_xcode_bootstrap_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.write_env(
                root,
                [
                    "XCODE_VERSION=26.3",
                    f"WORKER_ROOT={root / 'worker'}",
                    "XCODES_DIRECTORY=/Applications",
                ],
            )
            config = WorkerConfig.from_env_file(str(env))
            self.assertEqual(config.xcode_version, "26.3")
            self.assertEqual(config.worker_root, root / "worker")
            self.assertFalse(config.has_build_config())
            self.assertFalse(config.has_simulator_config())

    def test_build_validation_is_staged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.write_env(
                root,
                [
                    "XCODE_VERSION=26.3",
                    f"WORKER_ROOT={root / 'worker'}",
                ],
            )
            config = WorkerConfig.from_env_file(str(env))
            with self.assertRaises(ConfigError):
                config.require_build_config()

    def test_simulator_validation_is_staged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.write_env(
                root,
                [
                    "XCODE_VERSION=26.3",
                    f"WORKER_ROOT={root / 'worker'}",
                ],
            )
            config = WorkerConfig.from_env_file(str(env))
            with self.assertRaises(ConfigError):
                config.require_simulator_config()

    def test_build_config_accepts_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            env = self.write_env(
                root,
                [
                    "XCODE_VERSION=26.3",
                    f"WORKER_ROOT={root / 'worker'}",
                    f"REPO_PATH={repo}",
                    f"XCODE_PROJECT={repo / 'App.xcodeproj'}",
                    "XCODE_SCHEME=App",
                    "CONFIGURATION=Debug",
                ],
            )
            config = WorkerConfig.from_env_file(str(env))
            config.require_build_config()

    def test_simulator_config_accepts_quoted_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.write_env(
                root,
                [
                    "XCODE_VERSION=26.3",
                    f"WORKER_ROOT={root / 'worker'}",
                    "IOS_RUNTIME_VERSION=26.2",
                    'SIM_DEVICE_TYPE="iPhone 17"',
                    "SIM_NAME=primary-ios26",
                ],
            )
            config = WorkerConfig.from_env_file(str(env))
            self.assertEqual(config.sim_device_type, "iPhone 17")
            config.require_simulator_config()


if __name__ == "__main__":
    unittest.main()
