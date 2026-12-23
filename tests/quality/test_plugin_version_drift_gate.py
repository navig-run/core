"""A plugin's source must not change under a version PyPI already serves — at LAND time.

``scripts/check_plugin_version_drift.py`` existed only as a publish-time refusal: nothing
ran it between publishes, so drift arrived silently and stayed until someone happened to
publish. Measured 2026-10-17: 12 plugins had source changed under an already-published
version, and every fresh ``pip install`` of them received the old wheel (the same class as
the navig-vault 0.8.0 skew that crash-looped fresh 3.27.0 gateways).

This is the same comparison, scoped by the gate's own diff: only plugins whose source moved
(``plugins/<name>/`` excluding ``tests/`` and ``docs/``) are compared. No plugin source in the
diff → skip (nothing could have drifted). PyPI unreachable → skip with the reason: the published
version's metadata is always read from PyPI; only the wheel itself is cached.

The base is the runner's: ``NAVIG_CI_BASE`` when set (the lander and the benchmark set it), else
the default spelled in ``scripts/ci-local.mjs``. The working tree counts too — edits and files git
does not track yet — so a bump or a new module is judged before it is committed.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
CI_RUNNER = REPO / "scripts" / "ci-local.mjs"
DRIFT_SCRIPT = REPO / "scripts" / "check_plugin_version_drift.py"

assert (REPO / "core" / "navig").is_dir(), REPO
assert DRIFT_SCRIPT.is_file(), DRIFT_SCRIPT


def _load_drift():
    spec = importlib.util.spec_from_file_location("check_plugin_version_drift", DRIFT_SCRIPT)
    assert spec and spec.loader, DRIFT_SCRIPT
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _runner_default_base() -> str:
    """The runner's default base, read from the runner so the two cannot drift apart."""
    src = CI_RUNNER.read_text(encoding="utf-8")
    m = re.search(r'BASE_REF = process\.env\.NAVIG_CI_BASE \|\| "([^"]+)"', src)
    assert m, (
        "ci-local.mjs no longer spells its diff base that way — re-derive this from the "
        "NAVIG_CI_BASE line, or this gate would diff against a stale base and miss (or "
        "false-flag) plugin changes."
    )
    return m.group(1)


def _diff_base() -> str:
    return os.environ.get("NAVIG_CI_BASE") or _runner_default_base()


def _git_lines(repo: Path, *args: str) -> list[str]:
    res = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.quotepath=off", *args],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    # A failed diff is "unknown", never "nothing changed": the gate would pass unread.
    assert res.returncode == 0, f"git {' '.join(args)} failed: {res.stderr.strip()}"
    return res.stdout.splitlines()


def _package_dir(repo: Path, name: str) -> Path:
    return repo / _load_drift().source_dir(name).relative_to(REPO)


def _changed_plugin_dirs(repo: Path = REPO) -> list[str]:
    """Plugin dirs whose source moved in the branch diff OR the working tree."""
    changed = [
        *_git_lines(repo, "diff", "--name-only", f"{_diff_base()}...HEAD"),
        *_git_lines(repo, "diff", "--name-only", "HEAD"),
        # Not --exclude-standard: a clone's private .git/info/exclude can list /plugins/, which
        # would hide exactly the new modules this looks for. The committed .gitignore applies.
        *_git_lines(repo, "ls-files", "--others", "--exclude-per-directory=.gitignore",
                    "--", "plugins", "registry/sdk/python"),
    ]
    names: set[str] = set()
    for line in changed:
        m = re.match(r"^plugins/(navig-[^/]+)/(.+)$", line.strip())
        if m and not m.group(2).startswith(("tests/", "docs/")):
            names.add(m.group(1))
        # navig-sdk is published too, and core hard-depends on it.
        if line.strip().startswith("registry/sdk/python/navig_sdk/"):
            names.add("navig-sdk")
    # A plugin deleted by this change has no source left to compare.
    return sorted(n for n in names if (_package_dir(repo, n) / "pyproject.toml").is_file())


def test_changed_plugin_source_is_not_drifted_under_its_published_version() -> None:
    changed = _changed_plugin_dirs()
    if not changed:
        pytest.skip(f"no plugin source changed in {_diff_base()}...HEAD + worktree")

    mod = _load_drift()
    drifted: list[str] = []
    skipped: list[str] = []
    for name in changed:
        status, problems = mod.check(mod.source_dir(name))
        if status == "drift":
            version = mod._project(mod.source_dir(name) / "pyproject.toml")[1]
            drifted.append(
                f"{name} {version}: source changed but {version} is already on PyPI — "
                "bump pyproject version + __version__ + changelog section\n    "
                + "\n    ".join(problems[:8])
            )
        elif status.startswith("skip:"):
            skipped.append(f"{name}: {status[5:]}")

    assert not drifted, (
        "These plugins would never reach users — PyPI keeps the old code under the "
        "published version:\n  " + "\n  ".join(drifted)
        + "\n\nBump the version (pyproject + __version__ + a changelog section), regenerate "
        "the catalog/registry with `npm run regen`, and re-run this gate.\n"
        + (f"Also skipped: {'; '.join(skipped)}" if skipped else "")
    )
    if skipped and len(skipped) == len(changed):
        pytest.skip("no verdict possible: " + "; ".join(skipped))


def test_the_base_is_the_runners_and_the_environment_overrides_it(monkeypatch) -> None:
    monkeypatch.delenv("NAVIG_CI_BASE", raising=False)
    assert _diff_base() == _runner_default_base()
    monkeypatch.setenv("NAVIG_CI_BASE", "some-other-base")
    assert _diff_base() == "some-other-base"


@pytest.fixture
def plugin_repo(tmp_path, monkeypatch):
    """A throwaway repo with one committed plugin; the diff base is its first commit."""
    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.com",
             "-c", "commit.gpgsign=false", "-c", "core.hooksPath=", *args],
            check=True, capture_output=True, timeout=60,
        )

    pkg = tmp_path / "plugins" / "navig-demo" / "navig_demo"
    pkg.mkdir(parents=True)
    (pkg.parent / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    git("init", "-q")
    git("add", "plugins")
    git("commit", "-qm", "base")
    git("tag", "base")
    monkeypatch.setenv("NAVIG_CI_BASE", "base")
    return tmp_path, pkg


def test_an_untracked_module_counts_even_when_the_clone_excludes_plugins(plugin_repo) -> None:
    repo, pkg = plugin_repo
    assert _changed_plugin_dirs(repo) == []
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "exclude").write_text("/plugins/\n", encoding="utf-8")
    (pkg / "new_module.py").write_text("X = 1\n", encoding="utf-8")
    assert _changed_plugin_dirs(repo) == ["navig-demo"]


def test_a_changed_sdk_module_is_compared_too(plugin_repo) -> None:
    repo, _ = plugin_repo
    sdk = repo / "registry" / "sdk" / "python"
    (sdk / "navig_sdk").mkdir(parents=True)
    (sdk / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    assert _changed_plugin_dirs(repo) == []
    (sdk / "navig_sdk" / "ssrf.py").write_text("X = 1\n", encoding="utf-8")
    assert _changed_plugin_dirs(repo) == ["navig-sdk"]


def test_test_only_changes_do_not_count(plugin_repo) -> None:
    repo, pkg = plugin_repo
    tests = pkg.parent / "tests"
    tests.mkdir()
    (tests / "test_x.py").write_text("", encoding="utf-8")
    assert _changed_plugin_dirs(repo) == []


def test_an_unknown_base_fails_instead_of_reading_as_no_changes(plugin_repo, monkeypatch) -> None:
    repo, _ = plugin_repo
    monkeypatch.setenv("NAVIG_CI_BASE", "no-such-ref")
    with pytest.raises(AssertionError, match="no-such-ref"):
        _changed_plugin_dirs(repo)


def test_the_wheel_cache_saves_the_download_and_rejects_wrong_bytes(tmp_path, monkeypatch) -> None:
    mod = _load_drift()
    good = b"wheel bytes"
    entry = {"url": "https://example.invalid/x.whl",
             "digests": {"sha256": hashlib.sha256(good).hexdigest()}}
    served = [good]
    calls: list[str] = []

    def fake_get(url: str) -> bytes:
        calls.append(url)
        return served[0]

    monkeypatch.setattr(mod, "WHEEL_CACHE", tmp_path)
    monkeypatch.setattr(mod, "_get", fake_get)
    assert mod._wheel_blob(entry, "demo", "1.0") == (good, None)
    assert mod._wheel_blob(entry, "demo", "1.0") == (good, None)
    assert len(calls) == 1, "the second read must come from the cache"

    next(tmp_path.glob("*.whl")).write_bytes(b"truncated")
    assert mod._wheel_blob(entry, "demo", "1.0") == (good, None)
    assert len(calls) == 2, "a corrupted cache entry must be downloaded again"

    next(tmp_path.glob("*.whl")).unlink()
    served[0] = b"something else"
    blob, reason = mod._wheel_blob(entry, "demo", "1.0")
    assert blob is None and "sha256" in reason


def test_an_unreachable_pypi_is_a_skip_not_a_verdict(monkeypatch) -> None:
    mod = _load_drift()

    def offline(_url: str) -> bytes:
        raise OSError("offline")

    monkeypatch.setattr(mod, "_get", offline)
    status, problems = mod.check(REPO / "plugins" / "navig-vault")
    assert status.startswith("skip:PyPI unreachable")
    assert problems == []
