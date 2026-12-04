"""Operator entry point for the synthetic extraction runner."""
import argparse
import json
from pathlib import Path

from work import Coordinator, run_once


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("seed-demo")
    run = commands.add_parser("run-once")
    run.add_argument("--worker-id", required=True)
    args = parser.parse_args()
    coordinator = Coordinator(args.workspace, getattr(args, "worker_id", "local-operator"))
    if args.command == "seed-demo":
        result = coordinator.enqueue("synthetic-call-1", "demo-call", "r1",
                                     "Customer: We need search by booking reference.")
    else:
        result = run_once(coordinator)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
