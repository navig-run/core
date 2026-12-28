"""``task_list`` / ``task_done`` reach the tasks the operator delegated to the agent."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from navig.agent.tools import pim_tools as pt


@pytest.fixture
def delegated(tmp_path, monkeypatch):
    pytest.importorskip("navig_tasks")
    from navig_tasks import engine
    from navig_tasks import store as ts

    store = ts.TasksStore(tmp_path / "tasks.db")
    monkeypatch.setattr(ts, "get_store", lambda *a, **k: store)
    monkeypatch.setattr(pt, "_store", lambda: SimpleNamespace(list_todos=lambda **k: []))
    store.save_project({"id": "p", "title": "P", "created_at": "2026-12-01T00:00:00Z"})
    mine = engine.add_task(store, project="p", title="Check the page", owner="agent")
    theirs = engine.add_task(store, project="p", title="Buy it", owner="me")
    yield store, mine["id"], theirs["id"]
    store.close()


async def test_a_delegated_task_is_listed_and_finished_with_its_evidence(delegated):
    store, mine, theirs = delegated
    listed = (await pt.TaskListTool().run({})).output
    assert mine in listed and theirs not in listed

    bare = await pt.TaskDoneTool().run({"id": mine})
    assert not bare.success and "evidence" in bare.error
    assert (await pt.TaskDoneTool().run({"id": mine, "evidence": "page answers 200"})).success
    assert store.get_task(mine)["status"] == "done"
    assert any(e["kind"] == "task.evidence" for e in store.list_events(limit=10))


async def test_the_operators_own_task_is_not_the_agents_to_finish(delegated):
    store, _mine, theirs = delegated
    refused = await pt.TaskDoneTool().run({"id": theirs, "evidence": "x"})
    assert not refused.success and store.get_task(theirs)["status"] == "open"
