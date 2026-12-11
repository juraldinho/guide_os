"""EX-2: the guide notification table rebuild on a database with the current staging schema.

``tests/fixtures/guide_os_schema_staging_651e9b7.sql`` is every ``sqlite_master`` statement of
a database created by ``init_db()`` of origin/staging 651e9b7 (before Guide Exchange).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

import database.db as db_module
from database.db import init_db
from services.guide_operator_notification_outbox import insert_guide_operator_guide_notification

SCHEMA = Path(__file__).resolve().parent / "fixtures" / "guide_os_schema_staging_651e9b7.sql"
TABLE = "guide_operator_guide_notifications"
INDEXES = ("idx_go_guide_notifications_guide_created", "idx_go_guide_notifications_pending")
GUIDE = "33333333-3333-4333-8333-333333333333"

ROWS = [
    # id, source_event_id, type, company, connection, assignment, version, link, created,
    # status, delivered_at, failed_at, attempts, error, next_attempt_at
    (1, "ev-1", "connection_invitation", "Co A", "conn-1", None, None,
     "guide_operator:connection:conn-1", "2026-11-01T10:00:00+00:00",
     "pending", None, None, 0, None, None),
    (2, "ev-2", "assignment_offer", "Co Б", None, "asg-1", 1,
     "guide_operator:assignment:asg-1", "2026-11-02T10:00:00+00:00",
     "delivered", "2026-11-02T10:00:05+00:00", None, 2, None, None),
    (3, "ev-3", "ordinary_version_change", "Co A", None, "asg-1", 2,
     "guide_operator:assignment:asg-1", "2026-11-03T10:00:00+00:00",
     "failed", None, "2026-11-03T11:00:00+00:00", 10, "retry_exhausted", None),
    (4, "ev-4", "critical_confirmation_required", "Co A", None, "asg-2", 3,
     "guide_operator:assignment:asg-2", "2026-11-04T10:00:00+00:00",
     "pending", None, None, 3, "telegram_unavailable", "2026-11-04T10:15:00+00:00"),
    (5, "ev-5", "assignment_cancellation", "Co A", None, "asg-2", 1,
     "guide_operator:assignment:asg-2", "2026-11-05T10:00:00+00:00",
     "delivered", "2026-11-05T10:00:01+00:00", None, 1, None, None),
    (6, "ev-6", "connection_disconnection", "Co A", "conn-1", None, None,
     "guide_operator:connection:conn-1", "2026-11-06T10:00:00+00:00",
     "pending", None, None, 0, None, None),
]
COLUMNS = (
    "id, source_event_id, notification_type, company_name, connection_id, assignment_id, "
    "version_number, deep_link_target, created_at, delivery_status, delivered_at, failed_at, "
    "attempt_count, last_error_code, next_attempt_at"
)


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(db_module.DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


@pytest.fixture
def staging_db(tmp_path, monkeypatch) -> list[dict]:
    """Staging schema with one row of every existing notification type; returns the rows."""
    path = tmp_path / "staging_schema.db"
    monkeypatch.setenv("DATABASE_PATH", str(path))
    monkeypatch.setattr(db_module, "DB_PATH", str(path))
    conn = _connect()
    try:
        conn.executescript(SCHEMA.read_text(encoding="utf-8"))
        placeholders = ",".join("?" for _ in range(16))
        for row in [*ROWS, (7, "ev-7", *ROWS[0][2:])]:
            conn.execute(
                f"INSERT INTO {TABLE} (guide_os_id, {COLUMNS}) VALUES ({placeholders})",
                (GUIDE, *row),
            )
        conn.execute(f"DELETE FROM {TABLE} WHERE id = 7")  # AUTOINCREMENT high-water mark 7
        conn.commit()
        assert "'guide_request_received'" not in _table_sql(conn)
        return _snapshot(conn)
    finally:
        conn.close()


def _table_sql(conn) -> str:
    return conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)
    ).fetchone()[0]


def _snapshot(conn) -> list[dict]:
    return [dict(row) for row in conn.execute(f"SELECT * FROM {TABLE} ORDER BY id")]


def _index_sql(conn) -> dict[str, str]:
    return {
        row["name"]: row["sql"]
        for row in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='index' AND tbl_name=? "
            "AND sql IS NOT NULL",
            (TABLE,),
        )
    }


def test_rebuild_preserves_every_row_value_index_and_id_sequence(staging_db):
    before = staging_db
    assert {row["notification_type"] for row in before} == {row[2] for row in ROWS}

    init_db()

    conn = _connect()
    try:
        after = _snapshot(conn)
        assert after == [{**row, "guide_request_recipient_id": None} for row in before]
        sql = _table_sql(conn)
        assert "'guide_request_received'" in sql and "'guide_request_closed'" in sql
        assert set(_index_sql(conn)) == set(INDEXES)
        assert conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name=?", (TABLE,)
        ).fetchone()[0] == 7
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name LIKE '%__ex2'"
        ).fetchone()[0] == 0

        insert_guide_operator_guide_notification(
            conn, source_event_id="ev-new", guide_os_id=GUIDE,
            notification_type="guide_request_received", company_name="Co A",
            created_at="2026-12-11T10:00:00+00:00", guide_request_recipient_id="rcp-1",
        )
        conn.commit()
        new_row = conn.execute(f"SELECT * FROM {TABLE} WHERE source_event_id='ev-new'").fetchone()
        assert new_row["id"] == 8
        assert new_row["deep_link_target"] == "guide_operator:guide_request:rcp-1"
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"INSERT INTO {TABLE} (source_event_id, guide_os_id, notification_type, "
                "company_name, connection_id, deep_link_target, created_at, "
                "guide_request_recipient_id) VALUES ('ev-bad', ?, 'connection_invitation', "
                "'Co', 'conn-1', 'x', 'now', 'rcp-1')",
                (GUIDE,),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"INSERT INTO {TABLE} (source_event_id, guide_os_id, notification_type, "
                "company_name, connection_id, deep_link_target, created_at, "
                "guide_request_recipient_id) VALUES ('ev-bad2', ?, 'guide_request_closed', "
                "'Co', 'conn-1', 'x', 'now', 'rcp-1')",
                (GUIDE,),
            )
    finally:
        conn.close()


def test_rebuild_is_a_no_op_on_every_later_startup(staging_db):
    init_db()
    conn = _connect()
    try:
        sql, indexes, rows = _table_sql(conn), _index_sql(conn), _snapshot(conn)
        rootpage = conn.execute(
            "SELECT rootpage FROM sqlite_master WHERE name=?", (TABLE,)
        ).fetchone()[0]
    finally:
        conn.close()

    init_db()
    init_db()

    conn = _connect()
    try:
        assert (_table_sql(conn), _index_sql(conn), _snapshot(conn)) == (sql, indexes, rows)
        assert conn.execute(
            "SELECT rootpage FROM sqlite_master WHERE name=?", (TABLE,)
        ).fetchone()[0] == rootpage
    finally:
        conn.close()


def test_failure_after_the_drop_rolls_back_to_the_old_table(staging_db, monkeypatch):
    conn = _connect()
    try:
        old_sql, old_indexes = _table_sql(conn), _index_sql(conn)
    finally:
        conn.close()
    original = db_module._GUIDE_NOTIFICATION_INDEXES
    monkeypatch.setattr(
        db_module,
        "_GUIDE_NOTIFICATION_INDEXES",
        (*original, "CREATE INDEX broken ON no_such_table(x)"),
    )

    with pytest.raises(sqlite3.OperationalError):
        init_db()

    conn = _connect()
    try:
        assert _table_sql(conn) == old_sql
        assert _index_sql(conn) == old_indexes
        assert _snapshot(conn) == staging_db
        assert conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name LIKE '%__ex2'"
        ).fetchone()[0] == 0
    finally:
        conn.close()

    monkeypatch.setattr(db_module, "_GUIDE_NOTIFICATION_INDEXES", original)
    init_db()
    conn = _connect()
    try:
        assert "'guide_request_received'" in _table_sql(conn)
        assert len(_snapshot(conn)) == len(ROWS)
    finally:
        conn.close()


def test_a_leftover_object_blocks_the_rebuild_without_touching_data(staging_db):
    conn = _connect()
    try:
        conn.execute(f"CREATE TABLE {TABLE}__ex2 (x INTEGER)")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(sqlite3.OperationalError):
        init_db()

    conn = _connect()
    try:
        assert "'guide_request_received'" not in _table_sql(conn)
        assert _snapshot(conn) == staging_db
    finally:
        conn.close()
