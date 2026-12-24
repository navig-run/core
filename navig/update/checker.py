"""Version checker for navig update.

VersionChecker probes local and SSH nodes to determine current and
latest available versions, producing VersionInfo records.
"""

from __future__ import annotations

import json
import re
from typing import Any

from navig.update.models import VersionInfo
from navig.update.sources import SourceError, _BaseSource

#: Remote version probe. ``navig`` is NOT on a non-login SSH PATH on the installer layout
#: (outpost), so ask the runtime's own binary first, then the launcher, then PATH.
REMOTE_NAVIG = (
    '"$HOME/.navig/runtime/venv/bin/navig"',
    '"$HOME/.local/bin/navig"',
    "navig",
)
REMOTE_VERSION_CMD = " || ".join(f"{b} version --json 2>/dev/null" for b in REMOTE_NAVIG)


class VersionChecker:
    """Check current vs. latest version for a target node."""

    def __init__(
        self,
        source: _BaseSource,
        remote_ops: Any = None,
        cache: dict[str, str] | None = None,  # shared {source_label: latest_version}
    ):
        self._source = source
        self._remote_ops = remote_ops
        self._cache = cache if cache is not None else {}
        self._errors: dict[str, str] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def check_local(self) -> VersionInfo:
        """Check local install version."""
        from pathlib import Path

        try:
            import navig as _navig

            current = str(getattr(_navig, "__version__", "unknown"))
        except Exception:
            current = "unknown"

        # `.git` lives at the monorepo ROOT, not inside `core/`, so `(src_dir/".git").exists()`
        # is False on an editable install and this mis-reported "pip" (#533's trap). Ask git
        # whether it actually tracks navig's source here.
        from navig.commands.update import _git_commits_behind, _is_navig_git_checkout

        src_dir = Path(__file__).resolve().parent.parent.parent
        install_type = "git" if _is_navig_git_checkout(src_dir) else "pip"
        # A git checkout's version only bumps on a release tag: ask git whether upstream has
        # commits HEAD lacks, or `navig update` reports "up to date" over untagged commits.
        commits_behind = _git_commits_behind(src_dir) if install_type == "git" else None

        latest = self._latest_cached()
        vi = VersionInfo(
            node_id="local",
            current=current,
            latest=latest,
            install_type=install_type,
            commits_behind=commits_behind,
            source_name=self._source.label,
            error=None if latest else self._source_error(),
        )
        try:
            from navig.update.identity import local_identity

            ident = local_identity()
            vi.current_release = ident.get("release")
            vi.current_commit = ident.get("commit")
        except Exception:  # noqa: BLE001 — identity is a refinement, never a failure
            pass
        self._apply_manifest(vi)
        return vi

    def check_ssh(self, node_id: str, server_config: dict) -> VersionInfo:
        """Check version on a remote SSH node."""
        if self._remote_ops is None:
            from navig.config import ConfigManager
            from navig.remote import RemoteOperations

            self._remote_ops = RemoteOperations(ConfigManager())

        current = "unknown"
        install_type = "unknown"
        error: str | None = None
        remote_release: str | None = None
        remote_commit: str | None = None

        try:
            # Try JSON output first (navig >= 2.3)
            r = self._remote_ops.execute_command(REMOTE_VERSION_CMD, server_config=server_config)
            output = ""
            if hasattr(r, "stdout"):
                output = (r.stdout or "").strip()
            elif isinstance(r, str):
                output = r.strip()

            # Try JSON parse first
            try:
                data = json.loads(output)
                # `navig version --json` said `navig_version` long before it also said
                # `version`; reading only `version` made every remote node "unknown" —
                # and an unknown current version is never "behind".
                current = str(data.get("version") or data.get("navig_version") or "unknown")
                install_type = data.get("install_type", "unknown")
                remote_release = data.get("release")
                remote_commit = data.get("commit")
            except Exception:
                # Plain text: "navig 2.4.16" or "2.4.16"
                m = re.search(r"\d+\.\d+\.\d+", output)
                if m:
                    current = m.group(0)

        except Exception as exc:
            error = str(exc)[:120]

        latest = self._latest_cached()
        if error is None and current == "unknown":
            error = "navig did not answer on the remote node (not installed, or not at ~/.navig/runtime)"
        vi = VersionInfo(
            node_id=node_id,
            current=current,
            latest=latest,
            install_type=install_type,
            source_name=self._source.label,
            error=error or (None if latest else self._source_error()),
            current_release=remote_release,
            current_commit=remote_commit,
        )
        self._apply_manifest(vi)
        return vi

    def latest_from_source(self) -> str | None:
        """Return latest version as a string, None on failure."""
        return self._latest_cached()

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _latest_cached(self) -> str | None:
        key = self._source.label
        if key not in self._cache:
            try:
                self._cache[key] = self._source.latest_version()
            except SourceError as exc:
                self._cache[key] = None  # type: ignore[assignment]
                self._errors[key] = str(exc)[:200]
        return self._cache.get(key)

    def _source_error(self) -> str:
        """The source's own reason, so "PyPI is down" never reads as "up to date"."""
        reason = self._errors.get(self._source.label)
        return f"source error: {reason}" if reason else "Could not determine latest version"

    def _apply_manifest(self, vi: VersionInfo) -> None:
        """Wheelhouse channel: compare build identity, not just the version string."""
        if vi.latest is None:
            return
        from navig.update.sources import source_manifest

        try:
            manifest = source_manifest(self._source)
        except Exception:  # noqa: BLE001 — latest_version() already succeeded; keep its answer
            return
        if manifest is None:
            return
        vi.latest_release = manifest.id
        vi.latest_commit = manifest.commit
