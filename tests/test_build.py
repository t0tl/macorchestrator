import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from macsimworker.build import BuildManager  # noqa: E402
from macsimworker.config import WorkerConfig  # noqa: E402
from macsimworker.shell import CommandResult  # noqa: E402


class BuildManagerTests(unittest.TestCase):
    def make_config(self, root: Path) -> WorkerConfig:
        repo_path = root / "repo"
        repo_path.mkdir()
        env = root / "worker.env"
        env.write_text(
            "\n".join(
                [
                    "XCODE_VERSION=26.3",
                    f"WORKER_ROOT={root / 'worker'}",
                    f"REPO_PATH={repo_path}",
                    f"XCODE_PROJECT={repo_path / 'App.xcodeproj'}",
                    "XCODE_SCHEME=App",
                    "CONFIGURATION=Debug",
                    "BUNDLE_ID=com.example.app",
                    f"DERIVED_DATA_PATH={root / 'worker/derived-data'}",
                ]
            )
        )
        return WorkerConfig.from_env_file(str(env))

    def test_build_without_simulator_config_uses_generic_destination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self.make_config(root)
            products = config.derived_data_path / "Build/Products/Debug-iphonesimulator"
            first_app = products / "Old.app"
            second_app = products / "New.app"
            first_app.mkdir(parents=True)
            second_app.mkdir(parents=True)
            os.utime(first_app, (1, 1))
            os.utime(second_app, None)

            commands = []

            def fake_runner(command, **_kwargs):
                commands.append(command)
                return CommandResult(command=command, returncode=0, stdout="build ok\n", stderr="")

            manager = BuildManager(config, runner=fake_runner)
            result = manager.build()
            self.assertEqual(result.app_path, second_app)
            self.assertTrue(result.log_path.exists())
            self.assertEqual(commands[0][commands[0].index("-destination") + 1], "generic/platform=iOS Simulator")

    def test_build_with_simulator_udid_uses_specific_destination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self.make_config(root)
            app = config.derived_data_path / "Build/Products/Debug-iphonesimulator/App.app"
            app.mkdir(parents=True)

            commands = []

            def fake_runner(command, **_kwargs):
                commands.append(command)
                return CommandResult(command=command, returncode=0, stdout="build ok\n", stderr="")

            manager = BuildManager(config, runner=fake_runner)
            manager.build("SIM-UDID")
            destination = commands[0][commands[0].index("-destination") + 1]
            self.assertEqual(destination, "platform=iOS Simulator,id=SIM-UDID")


if __name__ == "__main__":
    unittest.main()
