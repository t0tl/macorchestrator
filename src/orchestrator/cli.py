from __future__ import annotations

import argparse

from .runner import run_agent, run_controller


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="MacOS multicloud orchestrator")
    sub = parser.add_subparsers(dest="mode", required=True)

    control = sub.add_parser("controller", help="Run orchestration API + scheduler")
    control.add_argument("--config", dest="controller_config", default=None, help="Orchestrator config path")

    agent = sub.add_parser("agent", help="Run mac node agent")
    agent.add_argument("--config", dest="agent_config", default=None, help="Agent config path")

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.mode == "controller":
        run_controller(config_path=getattr(args, "controller_config", None))
        return 0

    if args.mode == "agent":
        run_agent(config_path=getattr(args, "agent_config", None))
        return 0

    parser.error("unknown mode")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
