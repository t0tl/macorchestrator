import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from macsimworker.cli import build_parser  # noqa: E402


class CliParserTests(unittest.TestCase):
    def test_supported_commands_exist(self) -> None:
        parser = build_parser()
        commands = parser._subparsers._group_actions[0].choices.keys()
        self.assertEqual(
            set(commands),
            {"status", "build", "install", "launch", "reset", "recreate-sim", "screenshot", "logs"},
        )
        self.assertNotIn("lease-start", commands)
        self.assertNotIn("lease-stop", commands)


if __name__ == "__main__":
    unittest.main()
