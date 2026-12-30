"""
win_perf_tuner worker: JSON in, JSON out, over :mod:`navig.platform.perf_tuner`.

The same settings as ``navig system perf``, for a caller that drives tools by JSON.
"""

from __future__ import annotations

import json
import sys
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "_lib"))
from common import Timer, emit, err, ok  # noqa: E402

TOOL = "win_perf_tuner"


def _answer(command: str, ask) -> dict:  # noqa: ANN001
    from navig.platform.perf_tuner import TuneupError

    t = Timer()
    try:
        rows = [asdict(row) for row in ask()]
    except (TuneupError, OSError) as exc:
        return err(TOOL, command, [str(exc)], ms=t.ms())
    for row in rows:
        if isinstance(row.get("current"), bytes):
            row["current"] = row["current"].hex()
    failed = [f"{row['label']}: {row['detail']}" for row in rows if row.get("status") == "failed"]
    answer = err(TOOL, command, failed, ms=t.ms()) if failed else ok(TOOL, command, ms=t.ms())
    answer["data"] = {"settings": rows}
    return answer


def cmd_scan(args: dict) -> dict:
    from navig.platform import perf_tuner

    return _answer("scan", lambda: perf_tuner.scan(args.get("target") or "all"))


def _change(command: str, args: dict) -> dict:
    from navig.platform import perf_tuner

    act = getattr(perf_tuner, command)
    return _answer(
        command, lambda: act(args.get("target") or "all", dry_run=bool(args.get("dry_run")))
    )


def cmd_apply(args: dict) -> dict:
    return _change("apply", args)


def cmd_revert(args: dict) -> dict:
    return _change("revert", args)


HANDLERS = {"scan": cmd_scan, "apply": cmd_apply, "revert": cmd_revert}


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            handler = HANDLERS.get(req.get("command", ""))
            emit(
                handler(req.get("args", {}))
                if handler
                else err(TOOL, req.get("command", "?"), ["Unknown command"])
            )
        except Exception as exc:
            emit(err(TOOL, "?", [str(exc)]))


if __name__ == "__main__":
    main()
