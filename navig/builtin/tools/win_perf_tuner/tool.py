"""tool.py — one call per process for win_perf_tuner. The command is ``navig system perf``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "_lib"))
sys.path.insert(0, str(Path(__file__).parent))
from worker import HANDLERS  # noqa: E402

TARGETS_HELP = "all | power | kernel | gpu | fx"


def main() -> None:
    parser = argparse.ArgumentParser(description="A few Windows speed settings, reversible.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in HANDLERS:
        verb = sub.add_parser(name)
        verb.add_argument("--target", default="all", help=TARGETS_HELP)
        if name != "scan":
            verb.add_argument("--dry-run", action="store_true")
    args = vars(parser.parse_args())
    result = HANDLERS[args.pop("command")](args)
    print(json.dumps(result, indent=2))
    sys.exit(0 if result.get("ok") else 1)


if __name__ == "__main__":
    main()
