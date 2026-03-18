import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


class BootstrapScriptTests(unittest.TestCase):
    def test_bootstrap_host_is_xcode_only(self) -> None:
        content = (ROOT / "bin/bootstrap-host").read_text()
        self.assertIn("brew_exec install jq python", content)
        self.assertIn('run_root softwareupdate --install "${clt_label}"', content)
        self.assertIn('brew_exec uninstall --formula xcodesorg/made/xcodes >/dev/null 2>&1 || true', content)
        self.assertIn('brew_exec untap xcodesorg/made || true', content)
        self.assertIn("brew_exec install homebrew/core/xcodes", content)
        self.assertIn("ensure_service_user_home", content)
        self.assertIn("run_as_invoking_user", content)
        self.assertNotIn("bootstrap-host must run as root", content)
        self.assertNotIn("autossh", content)
        self.assertNotIn("systemsetup -setremotelogin", content)
        self.assertNotIn("kickstart", content)
        self.assertNotIn("Remote Management", content)
        self.assertNotIn("Screen Sharing", content)
        self.assertNotIn("Disable it for unattended bootstrap on a server, then rerun bootstrap-host.", content)

    def test_bootstrap_user_has_no_vnc_or_launchd_setup(self) -> None:
        content = (ROOT / "bin/bootstrap-user").read_text()
        self.assertIn("xcodebuild -downloadPlatform iOS", content)
        self.assertIn("bootstrap-user must run as ${expected_user}", content)
        self.assertIn("Cannot create ${path}. Run ${ROOT_DIR}/bin/bootstrap-host first", content)
        self.assertIn("xcodes failed during Apple account authentication.", content)
        self.assertIn("XCODE_XIP_PATH", content)
        self.assertIn("XCODE_APP_PATH", content)
        self.assertIn('for candidate in "${XCODES_DIRECTORY}"/Xcode-"${XCODE_VERSION}"*.app; do', content)
        self.assertNotIn("websockify", content)
        self.assertNotIn("noVNC", content)
        self.assertNotIn("kickstart", content)
        self.assertNotIn("launchctl bootstrap", content)
        self.assertNotIn("VNC", content)


if __name__ == "__main__":
    unittest.main()
