import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from web_listening.blocks.storage import Storage
from web_listening.models import Site


@pytest.mark.parametrize("legacy", [False, True], ids=["fresh", "legacy"])
def test_concurrent_initialization_adds_missing_column(tmp_path, monkeypatch, legacy):
    db = tmp_path / "state.db"
    with closing(Storage(tmp_path / "reference.db")) as reference:
        expected_objects = reference.conn.execute(
            "SELECT type, name, tbl_name FROM sqlite_schema ORDER BY type, name"
        ).fetchall()
        expected_columns = reference.conn.execute(
            "PRAGMA table_info(page_snapshots)"
        ).fetchall()

    if legacy:
        with closing(Storage(db)) as storage:
            site = storage.add_site(Site(url="https://example.com", name="Legacy site"))
            storage.conn.executescript(
                "DROP INDEX idx_page_snapshots_attempt_id;"
                "ALTER TABLE page_snapshots DROP COLUMN attempt_id;"
            )
        with closing(Storage(db, read_only=True)) as storage:
            assert storage.get_site(site.id) == site
            assert not any(
                row["name"] == "attempt_id"
                for row in storage.conn.execute("PRAGMA table_info(page_snapshots)")
            )

    missing_column_reads = Barrier(2)
    connections = []
    connect = sqlite3.connect

    class BufferedRows:
        def __init__(self, rows):
            self.rows = rows

        def fetchall(self):
            return self.rows

    class ConcurrentConnection(sqlite3.Connection):
        def execute(self, sql, parameters=(), /):
            cursor = super().execute(sql, parameters)
            if sql == "PRAGMA table_info(page_snapshots)":
                rows = cursor.fetchall()
                if not any(row["name"] == "attempt_id" for row in rows):
                    missing_column_reads.wait(timeout=10)
                return BufferedRows(rows)
            return cursor

    def connect_with_barrier(database, **kwargs):
        conn = connect(database, factory=ConcurrentConnection, **kwargs)
        connections.append(conn)
        return conn

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", connect_with_barrier)
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                opens = [pool.submit(Storage, db) for _ in range(2)]
                for result in opens:
                    result.result()
        finally:
            for conn in connections:
                conn.close()

    assert len(connections) == 2
    assert connections[0] is not connections[1]
    for _ in range(2):
        with closing(Storage(db)) as storage:
            assert storage.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert (
                storage.conn.execute(
                    "SELECT type, name, tbl_name FROM sqlite_schema ORDER BY type, name"
                ).fetchall()
                == expected_objects
            )
            assert (
                storage.conn.execute("PRAGMA table_info(page_snapshots)").fetchall()
                == expected_columns
            )
            assert [
                row["name"]
                for row in storage.conn.execute(
                    "PRAGMA index_info(idx_page_snapshots_attempt_id)"
                )
            ] == ["attempt_id"]
            if legacy:
                assert storage.get_site(site.id) == site


def test_add_column_propagates_migration_error(tmp_path):
    with closing(Storage(tmp_path / "state.db")) as storage:
        storage.add_site(Site(url="https://example.com"))
        with pytest.raises(sqlite3.OperationalError, match="NOT NULL column"):
            storage._ensure_column("sites", "required", "TEXT NOT NULL")
