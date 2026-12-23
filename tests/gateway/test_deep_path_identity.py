"""The deep/heartbeat path resolves identity with the operator's space context.

``_build_agent_context`` called ``resolve_soul()`` with no arguments, so after
``navig space switch ops`` a ``~/.navig/spaces/ops/SOUL.md`` (and a project
``.navig/SOUL.md``) applied on the chat path but not on heartbeat, scheduled or
direct turns.
"""

from __future__ import annotations

from types import SimpleNamespace

from navig.gateway.server import NavigGateway


async def _context(tmp_path) -> dict:
    gw = NavigGateway.__new__(NavigGateway)
    gw.storage_dir = tmp_path / "gw"
    gw._get_knowledge_base = lambda: None
    return await NavigGateway._build_agent_context(gw, "a", SimpleNamespace(messages=[]), True)


async def test_the_active_space_soul_applies_on_the_deep_path(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg"
    (cfg / "spaces" / "ops").mkdir(parents=True)
    (cfg / "spaces" / "ops" / "SOUL.md").write_text("I am the ops operator.", encoding="utf-8")
    monkeypatch.setattr("navig.personas.soul_loader.config_dir", lambda: cfg)
    monkeypatch.setattr("navig.commands.space.resolve_active_space", lambda: "ops")
    monkeypatch.setattr("navig.gateway.channel_router._session_working_dir", lambda: None)

    ctx = await _context(tmp_path)

    assert ctx["identity_source"] == "space"
    assert ctx["files"]["SOUL.md"] == "I am the ops operator."


async def test_the_folder_space_soul_applies_on_the_deep_path(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    project = tmp_path / "project"
    (project / ".navig").mkdir(parents=True)
    (project / ".navig" / "SOUL.md").write_text("Project identity.", encoding="utf-8")
    monkeypatch.setattr("navig.personas.soul_loader.config_dir", lambda: cfg)
    monkeypatch.setattr("navig.commands.space.resolve_active_space", lambda: None)
    monkeypatch.setattr("navig.gateway.channel_router._session_working_dir", lambda: project)

    ctx = await _context(tmp_path)

    assert ctx["identity_source"] == "folder-space"
