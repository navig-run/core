"""
Formation Registry Singleton

Loads formations once at gateway startup to prevent redundant per-request disk scans.
"""

import logging
from pathlib import Path

from navig.formations.loader import discover_formations, get_active_formation
from navig.formations.types import Formation

logger = logging.getLogger(__name__)


class FormationRegistry:
    """Singleton registry for caching the active formation and discovered formations."""

    _instance = None

    def __init__(self):
        self._active_formation: Formation | None = None
        self._formation_map: dict[str, Path] = {}
        self._initialized: bool = False
        self._workspace_dir: Path | None = None
        self._stamp: tuple[int | None, int | None] = (None, None)

    @classmethod
    def get_instance(cls) -> "FormationRegistry":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def initialize(self, workspace_dir: Path | None = None) -> None:
        """Scan and load formations from disk once."""
        if self._initialized:
            return

        logger.info("[FORMATION] Initializing formation registry...")

        # Discover all available formations
        self._formation_map = discover_formations()

        # Resolve and load the active formation
        self._workspace_dir = workspace_dir
        self._active_formation = get_active_formation(workspace_dir)
        self._stamp = self._source_stamp()

        if self._active_formation:
            logger.info(
                "[FORMATION] Registry loaded active formation: %s",
                self._active_formation.name,
            )
        else:
            logger.warning("[FORMATION] Registry initialized but no active formation was found.")

        self._initialized = True

    @staticmethod
    def _mtime_ns(path: object) -> int | None:
        if not isinstance(path, Path):
            return None
        try:
            return path.stat().st_mtime_ns
        except OSError:
            return None

    def _source_stamp(self) -> tuple[int | None, int | None]:
        """mtimes of the files the cached formation was resolved from.

        ``navig formation init`` rewrites ``.navig/profile.json``; editing the
        formation rewrites its manifest. Either change must reach a running
        gateway without a restart.
        """
        ws = self._workspace_dir or Path.cwd()
        manifest = getattr(self._active_formation, "source_path", None)
        return (
            self._mtime_ns(ws / ".navig" / "profile.json"),
            self._mtime_ns(manifest),
        )

    def get_active(self) -> Formation | None:
        """Get the cached active formation, reloading it when its sources changed."""
        if self._initialized and self._source_stamp() != self._stamp:
            logger.info("[FORMATION] Active formation sources changed; reloading registry")
            self.reload(self._workspace_dir)
        return self._active_formation

    def get_formation_map(self) -> dict[str, Path]:
        """Get the cached map of discovered formations."""
        return self._formation_map

    def reload(self, workspace_dir: Path | None = None) -> None:
        """Force a reload of formations from disk."""
        self._initialized = False
        self.initialize(workspace_dir)


def get_registry() -> FormationRegistry:
    """Get the global FormationRegistry instance."""
    return FormationRegistry.get_instance()
