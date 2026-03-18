import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from macsimworker.build import BuildResult  # noqa: E402
from macsimworker.config import ConfigError, WorkerConfig  # noqa: E402
from macsimworker.controller import WorkerController  # noqa: E402
from macsimworker.state import StateStore  # noqa: E402


class FakeSimulator:
    def __init__(self, sim_name: str):
        self.sim_name = sim_name
        self.booted = False
        self.installs = []
        self.launches = []
        self.erases = 0
        self.terminated = 0
        self.devices = {}

    def describe(self, udid):
        if not udid or udid not in self.devices:
            return {"exists": False, "udid": udid}
        return self.device_status(udid)

    def device_status(self, udid):
        if udid not in self.devices:
            return None
        return {
            "udid": udid,
            "name": self.sim_name,
            "state": "Booted" if self.booted else "Shutdown",
            "isAvailable": True,
            "runtimeIdentifier": "com.apple.CoreSimulator.SimRuntime.iOS-26-2",
        }

    def create_or_get(self, ignore_existing=False):
        udid = "SIM-1"
        self.devices[udid] = True
        return udid, True

    def ensure_booted(self, udid):
        self.devices[udid] = True
        self.booted = True
        return self.device_status(udid)

    def install_app(self, udid, app_path):
        self.installs.append((udid, str(app_path)))

    def launch_app(self, udid, bundle_id):
        self.launches.append((udid, bundle_id))
        return "launched"

    def terminate_app(self, udid, bundle_id):
        self.terminated += 1

    def erase(self, udid):
        self.erases += 1

    def shutdown(self, udid):
        self.booted = False

    def delete(self, udid):
        self.devices.pop(udid, None)

    def take_screenshot(self, udid, output_path):
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"png")
        return output_path


class FakeBuilder:
    def __init__(self, app_path: Path, log_path: Path, derived_data_path: Path):
        self.app_path = app_path
        self.log_path = log_path
        self.derived_data_path = derived_data_path
        self.calls = []

    def build(self, sim_udid=None):
        self.calls.append(sim_udid)
        self.app_path.mkdir(parents=True, exist_ok=True)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_path.write_text("ok")
        return BuildResult(self.app_path, self.log_path, self.derived_data_path)

    def find_built_app(self):
        return self.app_path


class WorkerControllerTests(unittest.TestCase):
    def make_config(self, root: Path, *, include_simulator: bool) -> WorkerConfig:
        repo_path = root / "repo"
        repo_path.mkdir()
        lines = [
            "XCODE_VERSION=26.3",
            f"WORKER_ROOT={root / 'worker'}",
            f"REPO_PATH={repo_path}",
            f"XCODE_PROJECT={repo_path / 'App.xcodeproj'}",
            "XCODE_SCHEME=App",
            "CONFIGURATION=Debug",
            "BUNDLE_ID=com.example.app",
            f"DERIVED_DATA_PATH={root / 'worker/derived-data'}",
        ]
        if include_simulator:
            lines.extend(
                [
                    "IOS_RUNTIME_VERSION=26.2",
                    "SIM_DEVICE_TYPE=iPhone 17",
                    "SIM_NAME=primary-ios26",
                ]
            )
        env = root / "worker.env"
        env.write_text("\n".join(lines))
        return WorkerConfig.from_env_file(str(env))

    def test_build_works_without_simulator_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self.make_config(root, include_simulator=False)
            builder = FakeBuilder(
                app_path=config.derived_data_path / "Build/Products/Debug-iphonesimulator/App.app",
                log_path=config.log_dir / "xcodebuild.log",
                derived_data_path=config.derived_data_path,
            )
            controller = WorkerController(
                config,
                simulator=FakeSimulator("unused"),
                builder=builder,
                state_store=StateStore(config.state_dir),
            )

            payload = controller.build()
            state = controller.state_store.read()
            self.assertEqual(payload["sim_udid"], None)
            self.assertEqual(builder.calls, [None])
            self.assertEqual(state["host_status"], "ready")

    def test_recreate_sim_fails_clearly_without_simulator_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self.make_config(root, include_simulator=False)
            controller = WorkerController(
                config,
                simulator=FakeSimulator("unused"),
                builder=FakeBuilder(
                    app_path=config.derived_data_path / "Build/Products/Debug-iphonesimulator/App.app",
                    log_path=config.log_dir / "xcodebuild.log",
                    derived_data_path=config.derived_data_path,
                ),
                state_store=StateStore(config.state_dir),
            )

            with self.assertRaises(ConfigError):
                controller.recreate_sim()
            state = controller.state_store.read()
            self.assertEqual(state["host_status"], "error")
            self.assertIn("IOS_RUNTIME_VERSION", str(state["last_error"]))

    def test_local_simulator_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self.make_config(root, include_simulator=True)
            simulator = FakeSimulator(config.sim_name or "primary-ios26")
            builder = FakeBuilder(
                app_path=config.derived_data_path / "Build/Products/Debug-iphonesimulator/App.app",
                log_path=config.log_dir / "xcodebuild.log",
                derived_data_path=config.derived_data_path,
            )
            controller = WorkerController(
                config,
                simulator=simulator,
                builder=builder,
                state_store=StateStore(config.state_dir),
            )

            created = controller.recreate_sim()
            controller.install()
            launched = controller.launch()
            reset = controller.reset()

            self.assertEqual(created["sim_udid"], "SIM-1")
            self.assertEqual(simulator.installs[0][0], "SIM-1")
            self.assertEqual(launched["bundle_id"], "com.example.app")
            self.assertEqual(reset["sim_udid"], "SIM-1")
            self.assertEqual(simulator.erases, 1)


if __name__ == "__main__":
    unittest.main()
