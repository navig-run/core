"""Every container image NAVIG ships a reference to carries an explicit tag, never ``latest``.

The rule is in the operating doc ("All containers use pinned image versions — never
`latest`") and nothing enforced it. Measured 2026-12-19: seven floating references in four
shipped files — Synapse and three mautrix bridges in the Matrix stack, and Ollama in the
main stack, the operational-factory stack and the Linux bootstrap installer. A stack
started with ``docker compose up -d`` then changes version on its own, under a database or a
logged-in account, on whichever day someone next pulls.

Scope: the compose files and installer scripts NAVIG ships to operators. The scaffold under
``navig/builtin/templates/`` is a starting point for the operator's OWN app (``myapp``) and
is not NAVIG's stack. ``navig-matrix`` checks its Python image table against the compose
file in its own tests.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]

#: Every shipped file that names a container image.
STACK_FILES = (
    "core/deploy/docker-compose.yml",
    "core/deploy/operational-factory/docker-compose.yml",
    "core/deploy/synapse/docker-compose.yml",
    "core/installers/bootstrap_navig_linux.sh",
    "apps/deck/docker-compose.yml",
)

# A YAML `image:` key, also inside a heredoc in a shell installer. A commented-out line
# starts with `#` and does not match.
_IMAGE = re.compile(r"^\s*image:\s*[\"']?([^\s\"'#]+)", re.M)


def _images(rel: str) -> list[str]:
    return _IMAGE.findall((REPO / rel).read_text(encoding="utf-8"))


def _floating(image: str) -> bool:
    if "@sha256:" in image:
        return False
    name = image.rsplit("/", 1)[-1]  # a registry host may carry a port: look past it
    if ":" not in name:
        return True
    return name.rsplit(":", 1)[1] in ("", "latest")


def test_the_scan_sees_the_stacks() -> None:
    """A moved file or a regex that stopped matching would make the rule pass vacuously."""
    counts = {rel: len(_images(rel)) for rel in STACK_FILES}
    assert all(counts.values()), f"no image found in: {[r for r, n in counts.items() if not n]}"
    assert sum(counts.values()) >= 12, counts


def test_no_shipped_image_floats() -> None:
    floating = [
        f"{rel}: {image}" for rel in STACK_FILES for image in _images(rel) if _floating(image)
    ]
    assert not floating, (
        "pin these to a released tag (never `latest`, never untagged):\n  " + "\n  ".join(floating)
    )


def test_every_compose_file_and_installer_with_an_image_is_listed() -> None:
    """The list is hand-written, so a new stack file could sit outside the rule."""
    found: set[str] = set()
    for path in (REPO / "core" / "deploy").rglob("*compose*.y*ml"):
        found.add(path.relative_to(REPO).as_posix())
    for path in (REPO / "apps").glob("*/*compose*.y*ml"):
        found.add(path.relative_to(REPO).as_posix())
    for path in (REPO / "core" / "installers").glob("*.sh"):
        if _IMAGE.search(path.read_text(encoding="utf-8", errors="replace")):
            found.add(path.relative_to(REPO).as_posix())
    assert found == set(STACK_FILES), sorted(found ^ set(STACK_FILES))


def test_the_floating_check_tells_tags_from_ports() -> None:
    assert _floating("ollama/ollama:latest")
    assert _floating("redis")
    assert _floating("registry.example:5000/app")  # a port is not a tag
    assert not _floating("registry.example:5000/app:1.2.3")
    assert not _floating("redis:7-alpine")
    assert not _floating("app@sha256:" + "0" * 64)
