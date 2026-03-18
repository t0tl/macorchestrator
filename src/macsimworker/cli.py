from __future__ import annotations

import argparse
import json
from typing import Any, Dict

from .config import WorkerConfig
from .controller import WorkerController


def _print(payload: Dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Control the local Mac Xcode toolkit")
    parser.add_argument("--env-file", default=None)
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("status")
    subparsers.add_parser("build")
    install = subparsers.add_parser("install")
    install.add_argument("--app-path", default=None)
    launch = subparsers.add_parser("launch")
    launch.add_argument("--bundle-id", default=None)
    subparsers.add_parser("reset")
    recreate = subparsers.add_parser("recreate-sim")
    recreate.add_argument("--ignore-existing", action="store_true")
    screenshot = subparsers.add_parser("screenshot")
    screenshot.add_argument("--output", default=None)
    logs = subparsers.add_parser("logs")
    logs.add_argument("--limit", type=int, default=10)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    config = WorkerConfig.from_env_file(args.env_file)
    controller = WorkerController(config)

    try:
        if args.command == "status":
            payload = controller.status()
        elif args.command == "build":
            payload = controller.build()
        elif args.command == "install":
            payload = controller.install(args.app_path)
        elif args.command == "launch":
            payload = controller.launch(args.bundle_id)
        elif args.command == "reset":
            payload = controller.reset()
        elif args.command == "recreate-sim":
            payload = controller.recreate_sim(ignore_existing=args.ignore_existing)
        elif args.command == "screenshot":
            payload = controller.screenshot(args.output)
        elif args.command == "logs":
            payload = controller.logs(args.limit)
        else:
            parser.error(f"Unsupported command {args.command}")
            return 2
    except Exception as exc:  # noqa: BLE001
        _print({"error": str(exc)})
        return 1

    _print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
