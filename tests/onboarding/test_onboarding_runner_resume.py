"""`navig init` resumes an interrupted setup instead of calling it configured.

Measured on a clean Ubuntu 24.04 VM with 3.27.0: closing the terminal while the wizard
waited at step 7 of 22 (the AI-provider prompt) left ``onboarding.json`` behind with an
empty ``completedAt``. The engine is built to resume from exactly that file, but both
gates checked only that it EXISTS, so ``navig init`` printed "NAVIG is already
configured" and steps 8-22 never ran.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from navig.onboarding.runner import onboarding_finished, run_engine_onboarding

pytestmark = pytest.mark.unit


def _artifact(tmp_path: Path, body: object) -> Path:
    path = tmp_path / "onboarding.json"
    path.write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")
    return tmp_path


def test_no_artifact_is_not_finished(tmp_path: Path) -> None:
    assert onboarding_finished(tmp_path) is False


def test_interrupted_artifact_is_not_finished(tmp_path: Path) -> None:
    # The shape the VM left behind: steps recorded, no completion time.
    d = _artifact(tmp_path, {"version": 1, "completedAt": "", "steps": [{"id": "workspace-init"}]})
    assert onboarding_finished(d) is False


def test_completed_artifact_is_finished(tmp_path: Path) -> None:
    d = _artifact(tmp_path, {"version": 1, "completedAt": "2026-10-15T20:00:00Z", "steps": []})
    assert onboarding_finished(d) is True


@pytest.mark.parametrize("body", ["{not json", json.dumps({"version": 1}), json.dumps([1, 2])])
def test_unreadable_or_legacy_artifact_keeps_the_old_answer(tmp_path: Path, body: str) -> None:
    """A read we cannot interpret must not re-run setup over a possibly complete install."""
    assert onboarding_finished(_artifact(tmp_path, body)) is True


def _run(tmp_path: Path) -> tuple[object, MagicMock, str]:
    import io

    buf = io.StringIO()
    with (
        patch("navig.onboarding.runner.config_dir", return_value=tmp_path),
        patch("navig.onboarding.runner.load_or_create", return_value=MagicMock()),
        patch("navig.onboarding.runner.build_step_registry", return_value=[]),
        patch("navig.onboarding.runner._get_console", return_value=None),
        patch("navig.onboarding.runner.OnboardingEngine") as engine_cls,
        patch("sys.stdout", buf),
    ):
        engine_cls.return_value.run.return_value = MagicMock(interrupted_at="", steps=[])
        result = run_engine_onboarding(show_banner=True)
    return result, engine_cls, buf.getvalue()


def test_init_resumes_an_interrupted_setup(tmp_path: Path) -> None:
    _artifact(tmp_path, {"version": 1, "completedAt": "", "steps": [{"id": "workspace-init"}]})
    result, engine_cls, out = _run(tmp_path)
    assert result is not None, "an interrupted setup was reported as configured"
    engine_cls.return_value.run.assert_called_once()
    # The engine resumes from the artifact, so it must not be asked to reset it.
    assert engine_cls.call_args.args[0].reset is False
    assert "Resuming setup" in out
    assert "first-time setup" not in out


def test_init_still_skips_a_finished_setup(tmp_path: Path) -> None:
    _artifact(tmp_path, {"version": 1, "completedAt": "2026-10-15T20:00:00Z", "steps": []})
    result, engine_cls, _ = _run(tmp_path)
    assert result is None
    engine_cls.return_value.run.assert_not_called()
