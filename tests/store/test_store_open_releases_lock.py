"""Opening a store must not leave a write transaction behind.

``BoardStore`` seeds its default list and categories on EVERY open. On an up-to-date
database nothing committed that, so a long-lived process kept the write lock and every
other process failed with "database is locked".
"""

from __future__ import annotations

import sqlite3

import pytest

from navig.storage.engine import Engine
from navig.store.base import BaseStore
from navig.store.board import BoardStore


def _write_elsewhere(path) -> None:
    """Take the write lock from an independent connection, as another process would."""
    other = sqlite3.connect(path, timeout=0.2)
    try:
        other.execute("BEGIN IMMEDIATE")
        other.rollback()
    finally:
        other.close()


def test_reopening_a_current_board_leaves_it_writable(tmp_path):
    path = tmp_path / "board.db"
    for _ in range(2):  # 1st open stamps the version; the 2nd finds it current
        store = BoardStore(path)
        assert not store._get_conn().in_transaction
        _write_elsewhere(path)


class _Seeding(BaseStore):
    def __init__(self, path, *, engine, fail=False):
        self.fail = fail
        super().__init__(path, engine=engine)

    def _create_schema(self, conn):
        conn.execute("CREATE TABLE IF NOT EXISTS seed (id INTEGER PRIMARY KEY)")
        conn.execute("INSERT OR IGNORE INTO seed(id) VALUES (?)", (2 if self.fail else 1,))
        if self.fail:
            raise RuntimeError("schema failed")


def test_a_failed_open_rolls_back_and_releases_the_lock(tmp_path):
    path, engine = tmp_path / "seed.db", Engine()
    _Seeding(path, engine=engine)
    with pytest.raises(RuntimeError, match="schema failed"):
        _Seeding(path, engine=engine, fail=True)
    _write_elsewhere(path)
    conn = engine.connect(path)
    assert [r[0] for r in conn.execute("SELECT id FROM seed")] == [1]
