"""Two PROCESSES appending to one ledger must keep its hash chain intact.

`OperationRecorder.record()` serialised the tail-read -> append -> rotate sequence with
a per-instance `threading.Lock` only. Two `navig` processes sharing `operations.jsonl`
could both read the same tail hash and write the same `prev`, so the second physical
line failed `navig ledger verify` with a prev-hash mismatch.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from navig.ledger_chain import verify_ledger

_WRITER = """
import sys
import time
from pathlib import Path
from navig.operation_recorder import OperationRecord, OperationRecorder

rec = OperationRecorder(history_dir=sys.argv[1])
rec.max_entries = 10_000
# Start barrier: both writers are imported and waiting before either appends, so the
# appends genuinely interleave instead of running one after the other.
Path(sys.argv[1], "ready-" + sys.argv[3]).touch()
go = Path(sys.argv[1], "go")
deadline = time.monotonic() + 60
while not go.exists() and time.monotonic() < deadline:
    time.sleep(0.005)
for i in range(int(sys.argv[2])):
    rec.record(OperationRecord(command=f"navig host list {sys.argv[3]}-{i}"))
"""

_CORE = Path(__file__).resolve().parents[2]


def test_two_processes_appending_keep_one_chain(tmp_path: Path) -> None:
    per_writer = 200
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(_CORE), env.get("PYTHONPATH", "")])
    env["NAVIG_CONFIG_DIR"] = str(tmp_path / "config")
    env["NAVIG_DATA_DIR"] = str(tmp_path / "data")
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", _WRITER, str(tmp_path), str(per_writer), tag],
            env=env,
        )
        for tag in ("a", "b")
    ]
    deadline = time.monotonic() + 60
    while not all((tmp_path / f"ready-{t}").exists() for t in ("a", "b")):
        assert time.monotonic() < deadline, "writers never became ready"
        assert all(p.poll() is None for p in procs), "a writer exited before the barrier"
        time.sleep(0.01)
    (tmp_path / "go").touch()
    for p in procs:
        assert p.wait(timeout=120) == 0

    result = verify_ledger(tmp_path / "operations.jsonl")
    assert result.chained == 2 * per_writer
    assert result.ok, f"chain broke under concurrent appends: {result.breaks[:3]}"
    assert result.restarts == []
