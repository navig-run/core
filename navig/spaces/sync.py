"""Two-way sync of one space between this machine and the machine that owns it.

The owner (the *host*, normally the always-on brain) is where Telegram cards and scheduled
jobs write; this machine is where the operator edits. Before this existed the two copies of a
space drifted for two months without anybody noticing.

Rules:

* Three-way: the last synced hashes are the base, so "changed here", "changed there" and
  "deleted" are facts rather than guesses from timestamps.
* Both sides changed one file: trackers (:data:`ROW_KEYS`) merge row by row; for anything else
  the host wins and the losing version is kept under ``.backup/sync/<stamp>/``.
* A deletion moves the other copy into ``.backup/sync/<stamp>/``. An unusually large batch of
  deletions stops the run instead (:func:`too_many_deletes`).
* The first run has no base, so differing files are only reported until the caller says which
  side to prefer. The base belongs to one pair of folders: pointing either end somewhere else
  is a first run again, never "everything was deleted".
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import subprocess
import tarfile
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from navig.spaces import sync_agent as agent

#: Append-mostly trackers written on both machines → the columns that identify a row.
ROW_KEYS: dict[str, tuple[str, ...]] = {"habits.csv": ("date", "habit"), "metrics.csv": ("date",)}

PREFER = ("host", "local", "newest")
_WINDOWS_BAD = set('<>:"|?*')
_WINDOWS_RESERVED = {"con", "prn", "aux", "nul", *(f"{p}{i}" for p in ("com", "lpt") for i in range(1, 10))}


class SyncError(Exception):
    """The sync could not run, or stopped before changing anything."""


@dataclass
class Plan:
    push: list[str] = field(default_factory=list)
    pull: list[str] = field(default_factory=list)
    merge: list[str] = field(default_factory=list)
    retire_local: list[str] = field(default_factory=list)
    retire_host: list[str] = field(default_factory=list)
    #: Changed on both sides and settled by preference; the loser is kept aside.
    conflicts: list[str] = field(default_factory=list)
    #: Differs and nobody said which side wins — left untouched.
    unresolved: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    @property
    def changes(self) -> int:
        return sum(map(len, (self.push, self.pull, self.merge, self.retire_local, self.retire_host)))


def unportable(rel: str) -> bool:
    """True when Windows cannot store *rel* under that exact name."""
    for part in rel.split("/"):
        if set(part) & _WINDOWS_BAD or part != part.rstrip(" .") or any(ord(c) < 32 for c in part):
            return True
        if part.split(".")[0].lower() in _WINDOWS_RESERVED:
            return True
    return "\\" in rel


def build_plan(
    base: dict[str, str], local: dict[str, Any], host: dict[str, Any], *, prefer: str | None = None
) -> Plan:
    plan = Plan()
    here, there = local["files"], host["files"]
    blocked = [*local["skipped"], *host["skipped"]]
    everything = sorted(set(here) | set(there) | set(base))
    folded: dict[str, int] = {}
    for rel in set(here) | set(there):
        folded[rel.casefold()] = folded.get(rel.casefold(), 0) + 1

    for rel in everything:
        if (
            unportable(rel)
            or folded.get(rel.casefold(), 0) > 1  # two names one Windows folder cannot hold
            or any(b == "." or rel == b or rel.startswith(b + "/") for b in blocked)
        ):
            plan.skipped.append(rel)
            continue
        mine = here[rel][0] if rel in here else None
        theirs = there[rel][0] if rel in there else None
        was = base.get(rel)
        if mine == theirs:
            continue
        if mine is None:
            (plan.retire_host if theirs == was else plan.pull).append(rel)
        elif theirs is None:
            (plan.retire_local if mine == was else plan.push).append(rel)
        elif mine == was:
            plan.pull.append(rel)
        elif theirs == was:
            plan.push.append(rel)
        elif rel.rsplit("/", 1)[-1] in ROW_KEYS:
            plan.merge.append(rel)
        else:
            choice = prefer or ("host" if was is not None else None)
            if choice is None:
                plan.unresolved.append(rel)
                continue
            if choice == "newest":
                choice = "local" if here[rel][1] > there[rel][1] else "host"
            plan.conflicts.append(rel)
            (plan.push if choice == "local" else plan.pull).append(rel)
    return plan


def too_many_deletes(plan: Plan, known: int) -> bool:
    """A wiped or unmounted folder looks like "everything was deleted" — do not obey it."""
    gone = max(len(plan.retire_host), len(plan.retire_local))
    return gone > 20 and gone * 10 > known


def merge_rows(name: str, local: bytes, host: bytes) -> bytes:
    """Union of two tracker files by row key; for one row changed twice, the host's cells win
    and an empty host cell is filled from the local row. Where a side repeats a key (two walks
    on one day), its rows are separate entries: every distinct row of both sides stays. Raises :class:`SyncError` when a side
    is not the table it should be, so a damaged file never replaces a good one."""
    keys = ROW_KEYS[name]

    def _read(data: bytes, side: str) -> tuple[list[str], list[dict[str, str]]]:
        try:
            reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig")), strict=True)
            fields = list(reader.fieldnames or [])
            rows = list(reader)
        except (UnicodeDecodeError, csv.Error) as exc:
            raise SyncError(f"{name} on the {side} side is not readable: {exc}") from exc
        if any(k not in fields for k in keys) or any(None in r or None in r.values() for r in rows):
            raise SyncError(f"{name} on the {side} side has rows that do not fit its header")
        return fields, rows

    local_fields, local_rows = _read(local, "local")
    fields, host_rows = _read(host, "host")
    fields += [f for f in local_fields if f not in fields]

    def _grouped(rows: list[dict[str, str]]) -> dict[tuple[str, ...], list[dict[str, str]]]:
        groups: dict[tuple[str, ...], list[dict[str, str]]] = {}
        for row in rows:
            groups.setdefault(tuple(row[k] for k in keys), []).append({f: row.get(f, "") for f in fields})
        return groups

    ours, theirs = _grouped(local_rows), _grouped(host_rows)
    merged: list[dict[str, str]] = []
    for key in dict.fromkeys([*ours, *theirs]):
        mine, other = ours.get(key, []), theirs.get(key, [])
        if len(mine) == 1 and len(other) == 1:
            merged.append({f: other[0][f] or mine[0][f] for f in fields})
            continue
        merged += other
        left = list(other)
        for row in mine:
            if row in left:
                left.remove(row)  # the same entry on both sides, not a second one
            else:
                merged.append(row)
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=fields, restval="", lineterminator="\n")
    writer.writeheader()
    writer.writerows(sorted(merged, key=lambda r: r[keys[0]]))
    return out.getvalue().encode("utf-8")


# ── the two ends ──────────────────────────────────────────────────────────────


#: Reads the program from stdin: Windows cuts a long SSH command short.
BOOTSTRAP = "python3 -c 'import sys; i = sys.stdin.buffer; exec(i.read(int(i.readline())))'"


class HostEnd:
    """Runs :mod:`sync_agent` on the other machine, one process per operation."""

    def __init__(
        self, command: Sequence[str], root: str, *, program: bytes, timeout: float = 300.0, name: str = ""
    ) -> None:
        self.command, self.root, self.program, self.timeout = list(command), root, program, timeout
        self.name = name

    @classmethod
    def over_ssh(cls, destination: str, root: str) -> HostEnd:
        if not destination or destination.startswith("-") or any(c.isspace() for c in destination):
            raise SyncError(f"not an SSH destination: {destination!r}")
        from navig.core.connection import _resolve_ssh_bin  # noqa: PLC0415

        return cls(
            [_resolve_ssh_bin(), "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", destination, BOOTSTRAP],
            root,
            program=Path(agent.__file__).read_bytes(),
            name=destination,
        )

    def run(self, request: dict[str, Any], payload: Any = None, out: Any = None) -> bytes:
        """Send one request (plus an open *payload* file); the reply, or ``b""`` with *out*."""
        with tempfile.TemporaryFile() as stdin:
            stdin.write(f"{len(self.program)}\n".encode("ascii") + self.program)
            stdin.write(json.dumps({**request, "root": self.root}).encode("utf-8") + b"\n")
            if payload is not None:
                payload.seek(0)
                while chunk := payload.read(1 << 20):
                    stdin.write(chunk)
            stdin.seek(0)
            try:
                done = subprocess.run(  # noqa: S603 — argv list, destination validated above
                    self.command, stdin=stdin, stdout=out or subprocess.PIPE, stderr=subprocess.PIPE,
                    timeout=self.timeout, check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise SyncError(f"the host did not answer: {type(exc).__name__}") from exc
        if done.returncode != 0:
            detail = done.stderr.decode("utf-8", "replace").strip().splitlines()
            raise SyncError(f"the host refused the {request['op']}: {detail[-1] if detail else done.returncode}")
        return done.stdout or b""

    def call(self, request: dict[str, Any], payload: Any = None) -> dict[str, Any]:
        try:
            return json.loads(self.run(request, payload))
        except ValueError as exc:
            raise SyncError("the host sent an unreadable reply") from exc


@dataclass
class Result:
    plan: Plan
    stamp: str
    refused: list[str] = field(default_factory=list)
    applied: bool = False

    @property
    def clean(self) -> bool:
        return not (self.plan.unresolved or self.refused)


def _pack(items: dict[str, bytes]) -> Any:
    spool = tempfile.TemporaryFile()  # noqa: SIM115 — handed to the caller, closed there
    with tarfile.open(fileobj=spool, mode="w") as tar:
        for rel, data in items.items():
            info = tarfile.TarInfo(rel)
            info.size, info.mtime = len(data), int(datetime.now().timestamp())
            tar.addfile(info, io.BytesIO(data))
    spool.seek(0)
    return spool


def load_base(state_file: Path, pair: list[str]) -> dict[str, str]:
    """The last synced hashes, or nothing when they describe another *pair* of folders."""
    if not state_file.exists():
        return {}
    try:
        record = json.loads(state_file.read_text(encoding="utf-8"))
        files = record["files"]
        if not isinstance(files, dict):
            raise TypeError("files is not a table")
        return files if record.get("pair") == pair else {}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SyncError(f"the sync record {state_file} is unreadable ({exc}); move it away to start over") from exc


def sync(
    root: Path,
    end: HostEnd,
    state_file: Path,
    *,
    prefer: str | None = None,
    dry_run: bool = False,
    allow_deletes: bool = False,
) -> Result:
    root = agent.resolve_root(str(root))
    pair = [str(root), end.name, end.root]
    base = load_base(state_file, pair)
    local, host = agent.scan(root), end.call({"op": "scan"})
    here, there = local["files"], host["files"]
    plan = build_plan(base, local, host, prefer=prefer)
    result = Result(plan, datetime.now().strftime("%Y%m%d-%H%M%S"))
    emptied = (plan.retire_host and not here) or (plan.retire_local and not there)
    if (emptied or too_many_deletes(plan, len(base))) and not allow_deletes:
        raise SyncError(
            f"{len(plan.retire_host)} deletion(s) here and {len(plan.retire_local)} on the host — that looks like a "
            "missing folder, so nothing was changed. Check both copies, then use --allow-deletes."
        )
    if dry_run:
        return result

    def _sha(side: dict[str, Any], rel: str) -> str | None:
        return side[rel][0] if rel in side else None

    def _entry(side: dict[str, Any], rel: str) -> dict[str, Any]:
        return {"expect": _sha(side, rel), "keep": rel in plan.conflicts or rel in plan.merge}

    done: set[str] = set()
    merged_sha: dict[str, str] = {}

    def _note(reply: dict[str, Any]) -> None:
        done.update(reply["written"])
        result.refused.extend(reply["refused"])

    if plan.pull or plan.merge:
        with tempfile.TemporaryFile() as spool:
            end.run({"op": "get", "rels": [*plan.pull, *plan.merge]}, out=spool)
            merged: dict[str, bytes] = {}
            if plan.merge:
                spool.seek(0)
                with tarfile.open(fileobj=spool, mode="r:") as tar:
                    names = set(tar.getnames())
                    for rel in plan.merge:
                        src = tar.extractfile(rel) if rel in names else None
                        if src is None:
                            result.refused.append(rel)
                            continue
                        merged[rel] = merge_rows(rel.rsplit("/", 1)[-1], (root / rel).read_bytes(), src.read())
            if plan.pull:
                spool.seek(0)
                reply = agent.put(root, {r: _entry(here, r) for r in plan.pull}, spool, result.stamp)
                reply["refused"] = [r for r in reply["refused"] if r not in plan.merge]
                _note(reply)
        if merged:
            with _pack(merged) as pack:
                reply = end.call(
                    {"op": "put", "stamp": result.stamp, "entries": {r: _entry(there, r) for r in merged}}, pack
                )
                accepted = {r: merged[r] for r in reply["written"]}
                merged_sha = {r: hashlib.sha256(data).hexdigest() for r, data in accepted.items()}
            result.refused.extend(reply["refused"])
            if accepted:
                with _pack(accepted) as pack:
                    _note(agent.put(root, {r: _entry(here, r) for r in accepted}, pack, result.stamp))
    if plan.push:
        with tempfile.TemporaryFile() as spool:
            agent.get(root, plan.push, spool)
            _note(
                end.call({"op": "put", "stamp": result.stamp, "entries": {r: _entry(there, r) for r in plan.push}}, spool)
            )
    if plan.retire_local:
        _note(agent.retire(root, {r: here[r][0] for r in plan.retire_local}, result.stamp))
    if plan.retire_host:
        _note(end.call({"op": "retire", "stamp": result.stamp, "entries": {r: there[r][0] for r in plan.retire_host}}))
    result.applied = True

    # The new base is what both sides are KNOWN to hold. Anything refused or skipped keeps its
    # old base, so the next run still sees the change.
    pulled, pushed = set(plan.pull), set(plan.push)
    new_base: dict[str, str] = {}
    for rel in set(here) | set(there) | set(base):
        mine, theirs = _sha(here, rel), _sha(there, rel)
        if mine is not None and mine == theirs and rel not in plan.skipped:
            new_base[rel] = mine
        elif rel in done and (rel in pulled or rel in pushed):
            new_base[rel] = str(theirs if rel in pulled else mine)
        elif rel in done and rel in merged_sha:
            # Not the file on disk: it may already hold a newer edit the host has not seen.
            new_base[rel] = merged_sha[rel]
        elif rel not in done and rel in base and not (mine is None and theirs is None and rel not in plan.skipped):
            new_base[rel] = base[rel]
    from navig.core.yaml_io import atomic_write_text  # noqa: PLC0415

    state_file.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        state_file,
        json.dumps(
            {
                "version": 1, "pair": pair, "synced_at": datetime.now().isoformat(timespec="seconds"),
                "files": new_base,
            }
        ),
        encoding="utf-8",
    )
    return result
