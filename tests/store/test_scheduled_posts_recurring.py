"""A recurring post created without ``run_at`` must still fire.

The Studio sends ``cron_expr`` for a recurring post and leaves ``run_at`` undefined. The
store persisted NULL, ``due()`` filters ``run_at IS NOT NULL``, and the publish service only
computes the next run AFTER a publish -- so a new recurring schedule was never claimed.
"""

from __future__ import annotations

from pathlib import Path

from navig.store.scheduled_posts import ScheduledPostStore


def test_recurring_post_without_run_at_gets_a_first_run(tmp_path: Path) -> None:
    store = ScheduledPostStore(db_path=tmp_path / "posts.db")
    pid = store.create(
        body="weekly", status="scheduled", schedule_kind="recurring", cron_expr="every 1 hours"
    )

    post = store.get(pid)
    assert post is not None and post["run_at"], "the first run_at was never initialised"
    assert [p["id"] for p in store.due("9999-12-31T23:59:59Z")] == [pid]


def test_explicit_run_at_still_wins(tmp_path: Path) -> None:
    store = ScheduledPostStore(db_path=tmp_path / "posts.db")
    pid = store.create(
        status="scheduled",
        schedule_kind="recurring",
        cron_expr="every 1 hours",
        run_at="2030-01-01T09:00:00Z",
    )
    post = store.get(pid)
    assert post is not None and post["run_at"] == "2030-01-01T09:00:00Z"
