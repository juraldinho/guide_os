import json
import sqlite3
from typing import Any

from database.db import (
    ensure_db_ready,
    get_connection,
    get_db_connection,
    run_write_with_retry,
)
from utils.guide_os_identity import new_guide_os_id, validate_guide_os_id

from utils.constants import (
    PAYMENT_UNPAID,
    ENTRY_TYPE_TOUR,
    ENTRY_TYPE_DAY_OFF,
    STATUS_RESERVED,
    STATUS_CONFIRMED,
    SOURCE_GUIDE_OS_BOT,
    SOURCE_GUIDE_OPERATOR,
)

def create_tour(
    user_id: int,
    company: str,
    city: str,
    start_date: str,
    end_date: str,
    status: str,
    income: int | None = None,
    payment_status: str = PAYMENT_UNPAID,
    note: str | None = None,
    entry_type: str = ENTRY_TYPE_TOUR,
    tour_group_id: str | None = None,
    title: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    source: str = SOURCE_GUIDE_OS_BOT,
    day_locations_json: str | None = None,
    *, conn=None,
) -> int:
    def operation(conn):
        cursor = conn.cursor()

        cursor.execute(
            """
            INSERT INTO tours (
                user_id,
                company,
                city,
                start_date,
                end_date,
                status,
                income,
                payment_status,
                note,
                entry_type,
                tour_group_id,
                title,
                start_time,
                end_time,
                source,
                day_locations_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                company,
                city,
                start_date,
                end_date,
                status,
                income,
                payment_status,
                note,
                entry_type,
                tour_group_id,
                title,
                start_time,
                end_time,
                source,
                day_locations_json,
            ),
        )
        return cursor.lastrowid

    if conn is not None:
        if not conn.in_transaction:
            raise ValueError("Caller transaction required")
        return operation(conn)
    return run_write_with_retry(operation)

def get_tours_for_month(user_id: int, month_start: str, month_end: str) -> list[dict]:
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT id, company, city, start_date, end_date, status, income, payment_status, note, entry_type, source
        FROM tours
        WHERE user_id = ?
          AND status IN (?, ?)
          AND start_date <= ?
          AND end_date >= ?
        ORDER BY start_date ASC
        """,
        (user_id, STATUS_RESERVED, STATUS_CONFIRMED, month_end, month_start),
    )

    rows = cursor.fetchall()
    conn.close()

    return [dict(row) for row in rows]


def _calendar_read_rows(conn, rows, *, close_on_error=True) -> list[dict]:
    """Read effective daily metadata in the same SQLite snapshot as calendar rows."""
    result = []
    for raw in rows:
        row = dict(raw)
        if row.get("source") == SOURCE_GUIDE_OPERATOR:
            link = conn.execute(
                "SELECT d.*, a.status, a.active_version_number AS assignment_version, a.active_version_unread, "
                "a.pending_critical_version_number, a.projection_mode, u.user_id AS owner_id "
                "FROM guide_operator_daily_projections d "
                "JOIN guide_operator_assignments a ON a.assignment_id=d.assignment_id "
                "AND a.company_id=d.company_id AND a.guide_os_id=d.guide_os_id "
                "AND a.operator_tour_id=d.operator_tour_id "
                "JOIN users u ON u.guide_os_id=d.guide_os_id "
                "WHERE d.projection_tour_id=?",
                (row["id"],),
            ).fetchone()
            if link is not None:
                if (
                    link["projection_mode"] != "explicit_days"
                    or link["status"] != "accepted"
                    or row["user_id"] != link["owner_id"]
                    or row["start_date"] != link["calendar_date"]
                    or row["end_date"] != link["calendar_date"]
                    or row["entry_type"] != ENTRY_TYPE_TOUR
                    or row["note"] != "go_assignment:" + link["assignment_id"]
                    or row["tour_group_id"]
                    != link["assignment_id"] + ":" + link["tour_day_id"]
                    or link["active_version_number"] != link["assignment_version"]
                ):
                    if close_on_error:
                        conn.close()
                    raise ValueError("inconsistent_explicit_day_projection")
                row.update(
                    guide_operator_assignment_id=link["assignment_id"],
                    guide_operator_tour_day_id=link["tour_day_id"],
                    guide_operator_version=link["active_version_number"],
                    guide_operator_version_unread=bool(link["active_version_unread"]),
                    guide_operator_pending_critical=link[
                        "pending_critical_version_number"
                    ]
                    is not None,
                )
            elif (
                isinstance(row.get("tour_group_id"), str)
                and row.get("note")
                and row["tour_group_id"].startswith(
                    row["note"].removeprefix("go_assignment:") + ":"
                )
            ):
                if close_on_error:
                    conn.close()
                raise ValueError("unlinked_explicit_day_projection")
        result.append(row)
    return result


def get_tour_by_id(user_id: int, tour_id: int, *, conn=None) -> dict | None:
    own_connection = conn is None
    if own_connection:
        conn = get_connection()
        conn.execute("BEGIN")
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT id, user_id, company, city, start_date, end_date, status, income,
               payment_status, note, entry_type, tour_group_id, source, title,
               start_time, end_time, day_locations_json
        FROM tours
        WHERE id = ? AND user_id = ?
        LIMIT 1
        """,
        (tour_id, user_id),
    )

    rows = _calendar_read_rows(conn, cursor.fetchall(), close_on_error=own_connection)
    if own_connection:
        conn.close()
    return rows[0] if rows else None

def delete_tour_by_id(user_id: int, tour_id: int) -> bool:
    def operation(conn):
        cursor = conn.cursor()
        from database.google_calendar_queries import mark_tour_groups_deleted
        groups = conn.execute("SELECT tour_group_id FROM tours WHERE user_id=? AND id=?", (user_id, tour_id)).fetchall()
        mark_tour_groups_deleted(conn, user_id, [r[0] for r in groups if r[0]])

        cursor.execute(
            """
            DELETE FROM tours
            WHERE id = ? AND user_id = ?
            """,
            (tour_id, user_id),
        )

        return cursor.rowcount > 0

    return run_write_with_retry(operation)

def delete_tours_by_group_id(user_id: int, tour_group_id: str) -> int:
    def operation(conn):
        cursor = conn.cursor()
        from database.google_calendar_queries import mark_tour_groups_deleted
        mark_tour_groups_deleted(conn, user_id, [tour_group_id])

        cursor.execute(
            """
            DELETE FROM tours
            WHERE tour_group_id = ? AND user_id = ?
            """,
            (tour_group_id, user_id),
        )

        return cursor.rowcount

    return run_write_with_retry(operation)

def update_tour_company(user_id: int, tour_id: int, company: str) -> bool:
    def operation(conn):
        cursor = conn.cursor()

        cursor.execute(
            """
            UPDATE tours
            SET company = ?
            WHERE id = ? AND user_id = ?
            """,
            (company, tour_id, user_id),
        )

        return cursor.rowcount > 0

    return run_write_with_retry(operation)

def update_tour_company_by_group(user_id: int, tour_group_id: str, company: str) -> bool:
    def operation(conn):
        cursor = conn.cursor()

        cursor.execute(
            """
            UPDATE tours
            SET company = ?
            WHERE tour_group_id = ? AND user_id = ?
            """,
            (company, tour_group_id, user_id),
        )

        return cursor.rowcount > 0

    return run_write_with_retry(operation)

def update_tour_city(user_id: int, tour_id: int, city: str) -> bool:
    def operation(conn):
        cursor = conn.cursor()

        cursor.execute(
            """
            UPDATE tours
            SET city = ?
            WHERE id = ? AND user_id = ?
            """,
            (city, tour_id, user_id),
        )

        return cursor.rowcount > 0

    return run_write_with_retry(operation)

def update_tour_city_by_group(user_id: int, tour_group_id: str, city: str) -> bool:
    def operation(conn):
        cursor = conn.cursor()

        cursor.execute(
            """
            UPDATE tours
            SET city = ?
            WHERE tour_group_id = ? AND user_id = ?
            """,
            (city, tour_group_id, user_id),
        )

        return cursor.rowcount > 0

    return run_write_with_retry(operation)

def update_tour_income(user_id: int, tour_id: int, income: int) -> bool:
    def operation(conn):
        cursor = conn.cursor()

        cursor.execute(
            """
            UPDATE tours
            SET income = ?
            WHERE id = ? AND user_id = ?
            """,
            (income, tour_id, user_id),
        )

        return cursor.rowcount > 0

    return run_write_with_retry(operation)

def update_tour_income_by_group(user_id: int, tour_group_id: str, income: int) -> bool:
    def operation(conn):
        cursor = conn.cursor()

        cursor.execute(
            """
            UPDATE tours
            SET income = ?
            WHERE tour_group_id = ? AND user_id = ?
            """,
            (income, tour_group_id, user_id),
        )

        return cursor.rowcount > 0

    return run_write_with_retry(operation)

def update_tour_note(user_id: int, tour_id: int, note: str | None) -> bool:
    def operation(conn):
        cursor = conn.cursor()

        cursor.execute(
            """
            UPDATE tours
            SET note = ?
            WHERE id = ? AND user_id = ?
            """,
            (note, tour_id, user_id),
        )

        return cursor.rowcount > 0

    return run_write_with_retry(operation)

def update_tour_note_by_group(user_id: int, tour_group_id: str, note: str | None) -> bool:
    def operation(conn):
        cursor = conn.cursor()

        cursor.execute(
            """
            UPDATE tours
            SET note = ?
            WHERE tour_group_id = ? AND user_id = ?
            """,
            (note, tour_group_id, user_id),
        )

        return cursor.rowcount > 0

    return run_write_with_retry(operation)

def update_tour_status(user_id: int, tour_id: int, status: str) -> bool:
    def operation(conn):
        cursor = conn.cursor()

        cursor.execute(
            """
            UPDATE tours
            SET status = ?
            WHERE id = ? AND user_id = ?
            """,
            (status, tour_id, user_id),
        )

        return cursor.rowcount > 0

    return run_write_with_retry(operation)


def update_tour_status_by_group(user_id: int, tour_group_id: str, status: str) -> bool:
    def operation(conn):
        cursor = conn.cursor()

        cursor.execute(
            """
            UPDATE tours
            SET status = ?
            WHERE tour_group_id = ? AND user_id = ?
            """,
            (status, tour_group_id, user_id),
        )

        return cursor.rowcount > 0

    return run_write_with_retry(operation)


def update_tour_payment_status(user_id: int, tour_id: int, payment_status: str) -> bool:
    def operation(conn):
        cursor = conn.cursor()

        cursor.execute(
            """
            UPDATE tours
            SET payment_status = ?
            WHERE id = ? AND user_id = ?
            """,
            (payment_status, tour_id, user_id),
        )

        return cursor.rowcount > 0

    return run_write_with_retry(operation)

def update_tour_payment_status_by_group(user_id: int, tour_group_id: str, payment_status: str) -> bool:
    def operation(conn):
        cursor = conn.cursor()

        cursor.execute(
            """
            UPDATE tours
            SET payment_status = ?
            WHERE tour_group_id = ? AND user_id = ?
            """,
            (payment_status, tour_group_id, user_id),
        )

        return cursor.rowcount > 0

    return run_write_with_retry(operation)

def update_tour_dates(user_id: int, tour_id: int, start_date: str, end_date: str) -> bool:
    def operation(conn):
        cursor = conn.cursor()

        cursor.execute(
            """
            UPDATE tours
            SET start_date = ?, end_date = ?
            WHERE id = ? AND user_id = ?
            """,
            (start_date, end_date, tour_id, user_id),
        )

        return cursor.rowcount > 0

    return run_write_with_retry(operation)

def get_total_income(user_id: int) -> int:
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT COALESCE(
            SUM(income * (julianday(end_date) - julianday(start_date) + 1)), 0
        ) AS total_income
        FROM tours
        WHERE user_id = ?
          AND status IN (?, ?)
          AND income IS NOT NULL
          AND entry_type = ?
        """,
        (user_id, STATUS_RESERVED, STATUS_CONFIRMED, ENTRY_TYPE_TOUR),
    )

    row = cursor.fetchone()
    conn.close()

    return int(row["total_income"])


def get_unpaid_tours_count(user_id: int) -> int:
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT COUNT(*) AS unpaid_count
        FROM tours
        WHERE user_id = ?
          AND status IN (?, ?)
          AND payment_status = ?
          AND entry_type = ?
          AND COALESCE(source, '') != ?
        """,
        (
            user_id,
            STATUS_RESERVED,
            STATUS_CONFIRMED,
            PAYMENT_UNPAID,
            ENTRY_TYPE_TOUR,
            SOURCE_GUIDE_OPERATOR,
        ),
    )

    row = cursor.fetchone()
    conn.close()

    return int(row["unpaid_count"])

def get_total_tours_count(user_id: int) -> int:
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT COUNT(*) AS total_count
        FROM tours
        WHERE user_id = ?
          AND status IN (?, ?)
          AND entry_type = ?
        """,
        (user_id, STATUS_RESERVED, STATUS_CONFIRMED, ENTRY_TYPE_TOUR),
    )

    row = cursor.fetchone()
    conn.close()

    return int(row["total_count"]) if row else 0

def get_all_tours_for_stats(user_id: int) -> list[dict]:
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT id, company, city, start_date, end_date, status, income, payment_status, note, entry_type, source
        FROM tours
        WHERE user_id = ?
          AND status IN (?, ?)
          AND entry_type = ?
        ORDER BY start_date ASC
        """,
        (user_id, STATUS_RESERVED, STATUS_CONFIRMED, ENTRY_TYPE_TOUR),
    )

    rows = cursor.fetchall()
    conn.close()

    return [dict(row) for row in rows]

def get_tours_by_group_id(user_id: int, tour_group_id: str, *, conn=None) -> list[dict]:
    own_connection = conn is None
    if own_connection:
        conn = get_connection()
        conn.execute("BEGIN")
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT *
        FROM tours
        WHERE user_id = ? AND tour_group_id = ?
        ORDER BY start_date, end_date, id
        """,
        (user_id, tour_group_id),
    )

    rows = _calendar_read_rows(conn, cursor.fetchall(), close_on_error=own_connection)
    if own_connection:
        conn.close()
    return rows

def _tour_update_clear_fields(clear_fields, mapping):
    """None keeps legacy omit semantics; only an explicit allowlist writes NULL."""
    try:
        if isinstance(clear_fields, (str, bytes)):
            raise ValueError("clear_fields must be a collection")
        cleared = frozenset(clear_fields)
    except TypeError:
        raise ValueError("Invalid clear_fields") from None
    if cleared - {"note", "start_time", "end_time"}:
        raise ValueError("Unsupported nullable field")
    times = cleared & {"start_time", "end_time"}
    if times and times != {"start_time", "end_time"}:
        raise ValueError("Clear both time fields together")
    if any(mapping[field] is not None for field in cleared):
        raise ValueError("Cannot supply and clear the same field")
    return cleared


def update_tour_extended_by_group(
    user_id: int,
    tour_group_id: str,
    company: str | None = None,
    city: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    status: str | None = None,
    income: int | None = None,
    payment_status: str | None = None,
    note: str | None = None,
    title: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    source: str | None = None,
    day_locations_json: str | None = None,
    *, conn=None, clear_fields=(),
) -> bool:
    fields: list[str] = []
    values: list[object] = []

    mapping = {
        "company": company,
        "city": city,
        "start_date": start_date,
        "end_date": end_date,
        "status": status,
        "income": income,
        "payment_status": payment_status,
        "note": note,
        "title": title,
        "start_time": start_time,
        "end_time": end_time,
        "source": source,
        "day_locations_json": day_locations_json,
    }

    cleared = _tour_update_clear_fields(clear_fields, mapping)
    for column, value in mapping.items():
        if value is not None or column in cleared:
            fields.append(f"{column} = ?")
            values.append(value)

    if not fields:
        return False

    def operation(conn):
        cursor = conn.cursor()
        cursor.execute(
            f"""
            UPDATE tours
            SET {", ".join(fields)}
            WHERE user_id = ? AND tour_group_id = ?
            """,
            (*values, user_id, tour_group_id),
        )
        return cursor.rowcount > 0

    if conn is not None:
        if not conn.in_transaction:
            raise ValueError("Caller transaction required")
        return operation(conn)
    return run_write_with_retry(operation)


def update_tour_extended(
    user_id: int,
    tour_id: int,
    company: str | None = None,
    city: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    status: str | None = None,
    income: int | None = None,
    payment_status: str | None = None,
    note: str | None = None,
    title: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    source: str | None = None,
    day_locations_json: str | None = None,
    *, conn=None, clear_fields=(),
) -> bool:
    fields: list[str] = []
    values: list[object] = []

    mapping = {
        "company": company,
        "city": city,
        "start_date": start_date,
        "end_date": end_date,
        "status": status,
        "income": income,
        "payment_status": payment_status,
        "note": note,
        "title": title,
        "start_time": start_time,
        "end_time": end_time,
        "source": source,
        "day_locations_json": day_locations_json,
    }

    cleared = _tour_update_clear_fields(clear_fields, mapping)
    for column, value in mapping.items():
        if value is not None or column in cleared:
            fields.append(f"{column} = ?")
            values.append(value)

    if not fields:
        return False

    def operation(conn):
        cursor = conn.cursor()
        cursor.execute(
            f"""
            UPDATE tours
            SET {", ".join(fields)}
            WHERE user_id = ? AND id = ?
            """,
            (*values, user_id, tour_id),
        )
        return cursor.rowcount > 0

    if conn is not None:
        if not conn.in_transaction:
            raise ValueError("Caller transaction required")
        return operation(conn)
    return run_write_with_retry(operation)


def get_tours_for_date(user_id: int, target_date: str) -> list[dict]:
    conn = get_connection()
    conn.execute("BEGIN")
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT *
        FROM tours
        WHERE user_id = ?
          AND start_date <= ?
          AND end_date >= ?
        ORDER BY
            CASE
                WHEN entry_type = ? THEN 1
                ELSE 0
            END,
            start_date,
            end_date,
            id
        """,
        (user_id, target_date, target_date, ENTRY_TYPE_DAY_OFF),
    )

    rows = _calendar_read_rows(conn, cursor.fetchall())
    conn.close()
    return rows

def get_tours_in_range(user_id: int, range_start: str, range_end: str, *, conn=None) -> list[dict]:
    own_connection = conn is None
    if own_connection:
        conn = get_connection()
        conn.execute("BEGIN")
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT *
        FROM tours
        WHERE user_id = ?
          AND start_date <= ?
          AND end_date >= ?
        ORDER BY start_date, end_date, id
        """,
        (user_id, range_end, range_start),
    )

    rows = _calendar_read_rows(conn, cursor.fetchall(), close_on_error=own_connection)
    if own_connection:
        conn.close()
    return rows

def get_tours_for_month_raw(user_id: int, month_start: str, month_end: str) -> list[dict]:
    conn = get_connection()
    conn.execute("BEGIN")
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT *
        FROM tours
        WHERE user_id = ?
          AND start_date <= ?
          AND end_date >= ?
        ORDER BY start_date, end_date, id
        """,
        (user_id, month_end, month_start),
    )

    rows = _calendar_read_rows(conn, cursor.fetchall())
    conn.close()
    return rows

def register_user(user_id: int) -> None:
    ensure_db_ready()
    guide_os_id = new_guide_os_id()

    def operation(conn):
        cursor = conn.cursor()

        cursor.execute(
            """
            INSERT INTO users (user_id, guide_os_id)
            VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                last_seen = CURRENT_TIMESTAMP
            """,
            (user_id, guide_os_id),
        )

    run_write_with_retry(operation)


PUBLIC_ACQUISITION_SOURCES = (
    "instagram_guide_os",
    "instagram_personal",
    "threads",
    "telegram_personal_channel",
    "guide_os_website",
    "articles",
    "nfc_card",
    "qr_card",
    "qr_flyer",
    "instagram_asal",
    "organic",
)

TAGGED_ACQUISITION_START_EVENTS = (
    "start_source_instagram_guide_os",
    "start_source_instagram_personal",
    "start_source_threads",
    "start_source_telegram_personal_channel",
    "start_source_guide_os_website",
    "start_source_articles",
    "start_source_nfc_card",
    "start_source_qr_card",
    "start_source_qr_flyer",
    "start_source_instagram_asal",
)


def set_user_acquisition_source_if_unset(user_id: int, source: str) -> bool:
    if source not in PUBLIC_ACQUISITION_SOURCES:
        raise ValueError("Unsupported acquisition source")

    def operation(conn):
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE users
            SET acquisition_source = ?,
                acquisition_recorded_at = CURRENT_TIMESTAMP
            WHERE user_id = ? AND acquisition_source IS NULL
            """,
            (source, user_id),
        )
        return cursor.rowcount == 1

    return run_write_with_retry(operation)


def get_new_user_acquisition_counts_today() -> dict[str, int]:
    counts = {source: 0 for source in PUBLIC_ACQUISITION_SOURCES}
    placeholders = ", ".join("?" for _ in PUBLIC_ACQUISITION_SOURCES)
    conn = get_connection()
    rows = conn.execute(
        f"""
        SELECT acquisition_source, COUNT(*) AS total_count
        FROM users
        WHERE acquisition_source IN ({placeholders})
          AND date(acquisition_recorded_at) = date('now')
        GROUP BY acquisition_source
        """,
        PUBLIC_ACQUISITION_SOURCES,
    ).fetchall()
    conn.close()
    for row in rows:
        counts[row["acquisition_source"]] = int(row["total_count"])
    return counts


def get_recognized_acquisition_link_starts_today() -> int:
    placeholders = ", ".join("?" for _ in TAGGED_ACQUISITION_START_EVENTS)
    conn = get_connection()
    row = conn.execute(
        f"""
        SELECT COUNT(*) AS total_count
        FROM events
        WHERE event_name IN ({placeholders})
          AND date(created_at) = date('now')
        """,
        TAGGED_ACQUISITION_START_EVENTS,
    ).fetchone()
    conn.close()
    return int(row["total_count"]) if row else 0


def get_user_id_by_guide_os_id(guide_os_id: str) -> int | None:
    identity = validate_guide_os_id(guide_os_id)
    conn = get_connection()
    row = conn.execute(
        "SELECT user_id FROM users WHERE guide_os_id = ? LIMIT 1",
        (identity,),
    ).fetchone()
    conn.close()
    return int(row["user_id"]) if row else None


def ensure_staging_guide_user(guide_os_id: str) -> int:
    """Create a Telegram-less staging user bound to an authenticated guide_os_id."""
    import uuid

    identity = validate_guide_os_id(guide_os_id)
    existing = get_user_id_by_guide_os_id(identity)
    if existing is not None:
        return existing
    staging_user_id = -((uuid.UUID(identity).int % (10**15)) + 1)

    def operation(conn):
        row = conn.execute(
            "SELECT user_id FROM users WHERE guide_os_id = ? LIMIT 1",
            (identity,),
        ).fetchone()
        if row is not None:
            return int(row["user_id"])
        try:
            conn.execute(
                "INSERT INTO users (user_id, guide_os_id) VALUES (?, ?)",
                (staging_user_id, identity),
            )
        except sqlite3.IntegrityError:
            row = conn.execute(
                "SELECT user_id FROM users WHERE guide_os_id = ? LIMIT 1",
                (identity,),
            ).fetchone()
            if row is not None:
                return int(row["user_id"])
            raise
        return staging_user_id

    return run_write_with_retry(operation)


def get_guide_os_id(user_id: int) -> str | None:
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute(
        "SELECT guide_os_id FROM users WHERE user_id = ? LIMIT 1",
        (user_id,),
    )

    row = cursor.fetchone()
    conn.close()

    return row["guide_os_id"] if row else None


def get_active_guide_shop_guide_os_ids() -> list[str]:
    ensure_db_ready()
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT DISTINCT guide_os_id
            FROM guide_shop_link_exchanges
            WHERE status = 'active'
            ORDER BY guide_os_id
            """
        ).fetchall()
    finally:
        conn.close()
    return [validate_guide_os_id(row["guide_os_id"]) for row in rows]


def create_personal_place(
    *,
    public_id: str,
    user_id: int,
    name: str,
    category: str | None,
    general_location: str | None,
    landmark: str | None,
    note: str | None,
    timestamp: str,
) -> None:
    def operation(conn):
        conn.execute(
            """
            INSERT INTO personal_places (
                public_id, user_id, name, category, general_location,
                landmark, note, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
            """,
            (
                public_id,
                user_id,
                name,
                category,
                general_location,
                landmark,
                note,
                timestamp,
                timestamp,
            ),
        )

    run_write_with_retry(operation)


def get_personal_place(user_id: int, public_id: str) -> dict | None:
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT public_id, user_id, name, category, general_location,
                   landmark, note, status, created_at, updated_at
            FROM personal_places
            WHERE user_id = ? AND public_id = ?
            LIMIT 1
            """,
            (user_id, public_id),
        ).fetchone()
    return dict(row) if row else None


def list_personal_places(
    user_id: int,
    *,
    include_inactive: bool = False,
) -> list[dict]:
    with get_db_connection() as conn:
        if include_inactive:
            rows = conn.execute(
                """
                SELECT public_id, user_id, name, category, general_location,
                       landmark, note, status, created_at, updated_at
                FROM personal_places
                WHERE user_id = ?
                ORDER BY created_at, public_id
                """,
                (user_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT public_id, user_id, name, category, general_location,
                       landmark, note, status, created_at, updated_at
                FROM personal_places
                WHERE user_id = ? AND status = 'active'
                ORDER BY created_at, public_id
                """,
                (user_id,),
            ).fetchall()
    return [dict(row) for row in rows]


def update_personal_place(
    *,
    user_id: int,
    public_id: str,
    name: str,
    category: str | None,
    general_location: str | None,
    landmark: str | None,
    note: str | None,
    timestamp: str,
) -> bool:
    def operation(conn):
        cursor = conn.execute(
            """
            UPDATE personal_places
            SET name = ?, category = ?, general_location = ?, landmark = ?,
                note = ?, updated_at = ?
            WHERE user_id = ? AND public_id = ? AND status = 'active'
            """,
            (
                name,
                category,
                general_location,
                landmark,
                note,
                timestamp,
                user_id,
                public_id,
            ),
        )
        return cursor.rowcount == 1

    return run_write_with_retry(operation)


def deactivate_personal_place(
    user_id: int,
    public_id: str,
    timestamp: str,
) -> bool:
    def operation(conn):
        cursor = conn.execute(
            """
            UPDATE personal_places
            SET status = 'inactive', updated_at = ?
            WHERE user_id = ? AND public_id = ? AND status = 'active'
            """,
            (timestamp, user_id, public_id),
        )
        return cursor.rowcount == 1

    return run_write_with_retry(operation)


def create_personal_place_entry(
    *,
    public_id: str,
    user_id: int,
    personal_place_id: str,
    occurred_at: str,
    purchase_amount_minor: int | None,
    received_income_minor: int | None,
    received_points: int | None,
    currency: str | None,
    note: str | None,
    timestamp: str,
) -> bool:
    def operation(conn):
        place = conn.execute(
            """
            SELECT 1
            FROM personal_places
            WHERE user_id = ? AND public_id = ? AND status = 'active'
            """,
            (user_id, personal_place_id),
        ).fetchone()
        if place is None:
            return False
        conn.execute(
            """
            INSERT INTO personal_place_entries (
                public_id, user_id, personal_place_id, occurred_at,
                purchase_amount_minor, received_income_minor,
                received_points, currency, note, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
            """,
            (
                public_id,
                user_id,
                personal_place_id,
                occurred_at,
                purchase_amount_minor,
                received_income_minor,
                received_points,
                currency,
                note,
                timestamp,
                timestamp,
            ),
        )
        return True

    return run_write_with_retry(operation)


def get_personal_place_entry(user_id: int, public_id: str) -> dict | None:
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT public_id, user_id, personal_place_id, occurred_at,
                   purchase_amount_minor, received_income_minor,
                   received_points, currency, note, status,
                   created_at, updated_at
            FROM personal_place_entries
            WHERE user_id = ? AND public_id = ?
            LIMIT 1
            """,
            (user_id, public_id),
        ).fetchone()
    return dict(row) if row else None


def list_personal_place_entries(
    user_id: int,
    *,
    personal_place_id: str | None = None,
    include_inactive: bool = False,
) -> list[dict]:
    clauses = ["user_id = ?"]
    parameters: list[object] = [user_id]
    if personal_place_id is not None:
        clauses.append("personal_place_id = ?")
        parameters.append(personal_place_id)
    if not include_inactive:
        clauses.append("status = 'active'")
    where = " AND ".join(clauses)
    with get_db_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT public_id, user_id, personal_place_id, occurred_at,
                   purchase_amount_minor, received_income_minor,
                   received_points, currency, note, status,
                   created_at, updated_at
            FROM personal_place_entries
            WHERE {where}
            ORDER BY occurred_at, created_at, public_id
            """,
            parameters,
        ).fetchall()
    return [dict(row) for row in rows]


def update_personal_place_entry(
    *,
    user_id: int,
    public_id: str,
    occurred_at: str,
    purchase_amount_minor: int | None,
    received_income_minor: int | None,
    received_points: int | None,
    currency: str | None,
    note: str | None,
    timestamp: str,
) -> bool:
    def operation(conn):
        cursor = conn.execute(
            """
            UPDATE personal_place_entries
            SET occurred_at = ?, purchase_amount_minor = ?,
                received_income_minor = ?, received_points = ?,
                currency = ?, note = ?, updated_at = ?
            WHERE user_id = ? AND public_id = ? AND status = 'active'
            """,
            (
                occurred_at,
                purchase_amount_minor,
                received_income_minor,
                received_points,
                currency,
                note,
                timestamp,
                user_id,
                public_id,
            ),
        )
        return cursor.rowcount == 1

    return run_write_with_retry(operation)


def deactivate_personal_place_entry(
    user_id: int,
    public_id: str,
    timestamp: str,
) -> bool:
    def operation(conn):
        cursor = conn.execute(
            """
            UPDATE personal_place_entries
            SET status = 'inactive', updated_at = ?
            WHERE user_id = ? AND public_id = ? AND status = 'active'
            """,
            (timestamp, user_id, public_id),
        )
        return cursor.rowcount == 1

    return run_write_with_retry(operation)


def create_guide_shop_link_request(
    guide_os_id: str,
    token_hash: str,
    audience: str,
    created_at: str,
    expires_at: str,
) -> None:
    identity = validate_guide_os_id(guide_os_id)

    def operation(conn):
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE guide_shop_link_requests
            SET status = 'revoked', revoked_at = ?
            WHERE guide_os_id = ? AND audience = ? AND status = 'issued'
            """,
            (created_at, identity, audience),
        )
        cursor.execute(
            """
            INSERT INTO guide_shop_link_requests (
                guide_os_id, token_hash, audience, status, created_at, expires_at
            )
            VALUES (?, ?, ?, 'issued', ?, ?)
            """,
            (identity, token_hash, audience, created_at, expires_at),
        )

    run_write_with_retry(operation)


def get_guide_shop_link_request(token_hash: str) -> dict | None:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT * FROM guide_shop_link_requests WHERE token_hash = ? LIMIT 1",
        (token_hash,),
    )
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None


def consume_guide_shop_link_request(request_id: int, consumed_at: str) -> bool:
    def operation(conn):
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE guide_shop_link_requests
            SET status = 'consumed', consumed_at = ?
            WHERE id = ? AND status = 'issued' AND expires_at > ?
            """,
            (consumed_at, request_id, consumed_at),
        )
        return cursor.rowcount == 1

    return run_write_with_retry(operation)


def revoke_guide_shop_link_requests(
    guide_os_id: str, audience: str, revoked_at: str
) -> int:
    def operation(conn):
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE guide_shop_link_requests
            SET status = 'revoked', revoked_at = ?
            WHERE guide_os_id = ? AND audience = ? AND status = 'issued'
            """,
            (revoked_at, guide_os_id, audience),
        )
        return cursor.rowcount

    return run_write_with_retry(operation)


def create_guide_shop_link_exchange_atomic(
    *,
    token_hash: str,
    audience: str,
    link_exchange_id: str,
    service_subject: str,
    guide_membership_ref: str,
    transitioned_at: str,
    exchange_expires_at: str,
) -> tuple[str, dict | None]:
    """Consume one issued request and create its exchange in one transaction."""
    def operation(conn):
        request = conn.execute(
            """
            SELECT * FROM guide_shop_link_requests
            WHERE token_hash = ?
            LIMIT 1
            """,
            (token_hash,),
        ).fetchone()
        if request is None:
            return "unknown", None
        if request["audience"] != audience:
            return "wrong_audience", None
        if request["status"] != "issued":
            return request["status"], None
        if request["expires_at"] <= transitioned_at:
            return "expired", None
        try:
            validate_guide_os_id(request["guide_os_id"])
        except Exception:
            return "invalid_identity", None

        consumed = conn.execute(
            """
            UPDATE guide_shop_link_requests
            SET status = 'consumed', consumed_at = ?
            WHERE id = ?
              AND status = 'issued'
              AND audience = ?
              AND expires_at > ?
            """,
            (transitioned_at, request["id"], audience, transitioned_at),
        )
        if consumed.rowcount != 1:
            return "unavailable", None

        conn.execute(
            """
            INSERT INTO guide_shop_link_exchanges (
                link_exchange_id, link_request_id, guide_os_id,
                service_subject, guide_membership_ref, status,
                token_expires_at, exchange_expires_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'awaiting_guide_confirmation', ?, ?, ?, ?)
            """,
            (
                link_exchange_id,
                request["id"],
                request["guide_os_id"],
                service_subject,
                guide_membership_ref,
                request["expires_at"],
                exchange_expires_at,
                transitioned_at,
                transitioned_at,
            ),
        )
        row = conn.execute(
            "SELECT * FROM guide_shop_link_exchanges WHERE link_exchange_id = ?",
            (link_exchange_id,),
        ).fetchone()
        return "created", dict(row)

    return run_write_with_retry(operation)


def create_or_activate_guide_profile_link_exchange(
    *,
    guide_os_id: str,
    audience: str,
    token_hash: str,
    link_exchange_id: str,
    evidence_ref: str,
    service_subject: str,
    guide_membership_ref: str,
    now_iso: str,
    token_expires_at: str,
    exchange_expires_at: str,
) -> tuple[str, dict | None]:
    """Owner/Manager verified-profile linking in one atomic transaction.

    Returns ("existing", row) for an idempotent retry of the exact binding,
    ("conflict", None) when another active association exists, and
    ("created", row) after creating and activating a normal exchange.
    """
    identity = validate_guide_os_id(guide_os_id)

    def operation(conn):
        active_rows = conn.execute(
            """
            SELECT * FROM guide_shop_link_exchanges
            WHERE service_subject = ?
              AND status = 'active'
              AND guide_membership_ref = ?
            """,
            (service_subject, guide_membership_ref),
        ).fetchall()
        for row in active_rows:
            if (
                row["guide_membership_ref"] == guide_membership_ref
                and row["guide_os_id"] == identity
            ):
                return "existing", dict(row)
        if active_rows:
            return "conflict", None

        # Recover the exact awaiting binding first so a retry after a partial
        # failure between creation and activation stays idempotent.
        awaiting = conn.execute(
            """
            SELECT link_exchange_id FROM guide_shop_link_exchanges
            WHERE service_subject = ?
              AND guide_membership_ref = ?
              AND guide_os_id = ?
              AND status = 'awaiting_guide_confirmation'
              AND exchange_expires_at > ?
            ORDER BY id LIMIT 1
            """,
            (service_subject, guide_membership_ref, identity, now_iso),
        ).fetchone()
        if awaiting is not None:
            target_id = awaiting["link_exchange_id"]
        else:
            conn.execute(
                """
                UPDATE guide_shop_link_requests
                SET status = 'revoked', revoked_at = ?
                WHERE guide_os_id = ? AND audience = ? AND status = 'issued'
                """,
                (now_iso, identity, audience),
            )
            cursor = conn.execute(
                """
                INSERT INTO guide_shop_link_requests (
                    guide_os_id, token_hash, audience, status,
                    created_at, expires_at, consumed_at
                ) VALUES (?, ?, ?, 'consumed', ?, ?, ?)
                """,
                (identity, token_hash, audience, now_iso, token_expires_at, now_iso),
            )
            conn.execute(
                """
                INSERT INTO guide_shop_link_exchanges (
                    link_exchange_id, link_request_id, guide_os_id,
                    service_subject, guide_membership_ref, status,
                    token_expires_at, exchange_expires_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'awaiting_guide_confirmation', ?, ?, ?, ?)
                """,
                (
                    link_exchange_id,
                    cursor.lastrowid,
                    identity,
                    service_subject,
                    guide_membership_ref,
                    token_expires_at,
                    exchange_expires_at,
                    now_iso,
                    now_iso,
                ),
            )
            target_id = link_exchange_id

        updated = conn.execute(
            """
            UPDATE guide_shop_link_exchanges
            SET status = 'active', updated_at = ?
            WHERE link_exchange_id = ? AND status = 'awaiting_guide_confirmation'
            """,
            (now_iso, target_id),
        )
        if updated.rowcount != 1:
            return "unavailable", None
        conn.execute(
            """
            INSERT INTO guide_shop_link_exchange_evidence (
                link_exchange_id, status, evidence_ref, occurred_at
            ) VALUES (?, 'active', ?, ?)
            """,
            (target_id, evidence_ref, now_iso),
        )
        row = conn.execute(
            "SELECT * FROM guide_shop_link_exchanges WHERE link_exchange_id = ?",
            (target_id,),
        ).fetchone()
        return "created", dict(row)

    return run_write_with_retry(operation)


def get_guide_shop_link_exchange_scoped(
    link_exchange_id: str, service_subject: str, guide_membership_ref: str
) -> dict | None:
    conn = get_connection()
    row = conn.execute(
        """
        SELECT * FROM guide_shop_link_exchanges
        WHERE link_exchange_id = ?
          AND service_subject = ?
          AND guide_membership_ref = ?
        LIMIT 1
        """,
        (link_exchange_id, service_subject, guide_membership_ref),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def get_guide_shop_link_exchange_for_service(
    link_exchange_id: str, service_subject: str
) -> dict | None:
    conn = get_connection()
    row = conn.execute(
        """
        SELECT * FROM guide_shop_link_exchanges
        WHERE link_exchange_id = ? AND service_subject = ?
        LIMIT 1
        """,
        (link_exchange_id, service_subject),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def transition_guide_shop_link_exchange(
    *,
    link_exchange_id: str,
    service_subject: str,
    guide_membership_ref: str,
    expected_status: str,
    new_status: str,
    transitioned_at: str,
    evidence_ref: str | None,
) -> tuple[str, dict | None]:
    def operation(conn):
        row = conn.execute(
            """
            SELECT * FROM guide_shop_link_exchanges
            WHERE link_exchange_id = ?
              AND service_subject = ?
              AND guide_membership_ref = ?
            LIMIT 1
            """,
            (link_exchange_id, service_subject, guide_membership_ref),
        ).fetchone()
        if row is None:
            return "unknown", None
        if row["status"] != expected_status:
            return "invalid_transition", dict(row)

        updated = conn.execute(
            """
            UPDATE guide_shop_link_exchanges
            SET status = ?, updated_at = ?
            WHERE id = ? AND status = ?
            """,
            (new_status, transitioned_at, row["id"], expected_status),
        )
        if updated.rowcount != 1:
            return "invalid_transition", None
        if evidence_ref is not None:
            conn.execute(
                """
                INSERT INTO guide_shop_link_exchange_evidence (
                    link_exchange_id, status, evidence_ref, occurred_at
                ) VALUES (?, ?, ?, ?)
                """,
                (link_exchange_id, new_status, evidence_ref, transitioned_at),
            )
        current = conn.execute(
            "SELECT * FROM guide_shop_link_exchanges WHERE id = ?",
            (row["id"],),
        ).fetchone()
        return "transitioned", dict(current)

    return run_write_with_retry(operation)


def get_guide_shop_link_exchange_evidence_scoped(
    link_exchange_id: str, service_subject: str, guide_membership_ref: str
) -> dict | None:
    conn = get_connection()
    row = conn.execute(
        """
        SELECT e.link_exchange_id, x.guide_os_id, e.status,
               e.evidence_ref, e.occurred_at
        FROM guide_shop_link_exchanges AS x
        JOIN guide_shop_link_exchange_evidence AS e
          ON e.link_exchange_id = x.link_exchange_id
         AND e.status = x.status
        WHERE x.link_exchange_id = ?
          AND x.service_subject = ?
          AND x.guide_membership_ref = ?
        LIMIT 1
        """,
        (link_exchange_id, service_subject, guide_membership_ref),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def claim_guide_shop_link_jti(
    jti_hash: str, claimed_at: str, retain_until: str
) -> bool:
    def operation(conn):
        try:
            conn.execute(
                """
                INSERT INTO guide_shop_link_jti_replay (
                    jti_hash, claimed_at, retain_until
                ) VALUES (?, ?, ?)
                """,
                (jti_hash, claimed_at, retain_until),
            )
        except sqlite3.IntegrityError:
            return False
        return True

    return run_write_with_retry(operation)


def claim_guide_operator_service_jti(
    jti_hash: str,
    claimed_at: str,
    retain_until: str,
    *,
    now_iso: str,
) -> bool:
    """Claim a hashed service JWT jti after deleting expired replay rows."""

    def operation(conn):
        conn.execute(
            """
            DELETE FROM guide_operator_service_jti_replay
            WHERE retain_until <= ?
            """,
            (now_iso,),
        )
        try:
            conn.execute(
                """
                INSERT INTO guide_operator_service_jti_replay (
                    jti_hash, claimed_at, retain_until
                ) VALUES (?, ?, ?)
                """,
                (jti_hash, claimed_at, retain_until),
            )
        except sqlite3.IntegrityError:
            return False
        return True

    return run_write_with_retry(operation)


def claim_guide_shop_lifecycle_jti(
    jti_hash: str, claimed_at: str, retain_until: str
) -> bool:
    def operation(conn):
        try:
            conn.execute(
                """
                INSERT INTO guide_shop_lifecycle_jti_replay (
                    jti_hash, claimed_at, retain_until
                ) VALUES (?, ?, ?)
                """,
                (jti_hash, claimed_at, retain_until),
            )
        except sqlite3.IntegrityError:
            return False
        return True

    return run_write_with_retry(operation)


def get_guide_shop_link_exchange_for_guide(
    link_exchange_id: str, guide_os_id: str
) -> dict | None:
    identity = validate_guide_os_id(guide_os_id)
    conn = get_connection()
    row = conn.execute(
        """
        SELECT * FROM guide_shop_link_exchanges
        WHERE link_exchange_id = ? AND guide_os_id = ?
        LIMIT 1
        """,
        (link_exchange_id, identity),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def get_guide_shop_link_exchange_evidence_for_guide(
    link_exchange_id: str, guide_os_id: str
) -> dict | None:
    identity = validate_guide_os_id(guide_os_id)
    conn = get_connection()
    row = conn.execute(
        """
        SELECT e.link_exchange_id, x.guide_os_id, e.status,
               e.evidence_ref, e.occurred_at
        FROM guide_shop_link_exchanges AS x
        JOIN guide_shop_link_exchange_evidence AS e
          ON e.link_exchange_id = x.link_exchange_id
         AND e.status = x.status
        WHERE x.link_exchange_id = ?
          AND x.guide_os_id = ?
        LIMIT 1
        """,
        (link_exchange_id, identity),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def transition_guide_shop_link_exchange_for_guide(
    *,
    link_exchange_id: str,
    guide_os_id: str,
    expected_status: str,
    new_status: str,
    transitioned_at: str,
    evidence_ref: str | None,
) -> tuple[str, dict | None]:
    identity = validate_guide_os_id(guide_os_id)

    def operation(conn):
        row = conn.execute(
            """
            SELECT * FROM guide_shop_link_exchanges
            WHERE link_exchange_id = ? AND guide_os_id = ?
            LIMIT 1
            """,
            (link_exchange_id, identity),
        ).fetchone()
        if row is None:
            return "unknown", None
        if row["status"] == new_status:
            return "identical", dict(row)
        if row["status"] != expected_status:
            return "invalid_transition", dict(row)

        updated = conn.execute(
            """
            UPDATE guide_shop_link_exchanges
            SET status = ?, updated_at = ?
            WHERE id = ? AND status = ? AND guide_os_id = ?
            """,
            (new_status, transitioned_at, row["id"], expected_status, identity),
        )
        if updated.rowcount != 1:
            return "invalid_transition", None
        if evidence_ref is not None:
            conn.execute(
                """
                INSERT INTO guide_shop_link_exchange_evidence (
                    link_exchange_id, status, evidence_ref, occurred_at
                ) VALUES (?, ?, ?, ?)
                """,
                (link_exchange_id, new_status, evidence_ref, transitioned_at),
            )
        current = conn.execute(
            "SELECT * FROM guide_shop_link_exchanges WHERE id = ?",
            (row["id"],),
        ).fetchone()
        return "transitioned", dict(current)

    return run_write_with_retry(operation)


def create_guide_shop_navigation_token(
    token_hash: str,
    telegram_user_id: int,
    route_kind: str,
    object_id: str | None,
    cursor: str | None,
    points_status: str | None,
    created_at: str,
    expires_at: str,
) -> None:
    def operation(conn):
        conn.execute(
            """
            INSERT INTO guide_shop_navigation_tokens (
                token_hash, telegram_user_id, route_kind, object_id, cursor,
                points_status, created_at, expires_at, status
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'issued')
            """,
            (
                token_hash,
                telegram_user_id,
                route_kind,
                object_id,
                cursor,
                points_status,
                created_at,
                expires_at,
            ),
        )

    run_write_with_retry(operation)


def get_guide_shop_navigation_token(token_hash: str) -> dict | None:
    conn = get_connection()
    row = conn.execute(
        """
        SELECT * FROM guide_shop_navigation_tokens
        WHERE token_hash = ?
        LIMIT 1
        """,
        (token_hash,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def consume_guide_shop_navigation_token(
    token_hash: str, telegram_user_id: int, resolved_at: str
) -> bool:
    def operation(conn):
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE guide_shop_navigation_tokens
            SET status = 'consumed', consumed_at = ?
            WHERE token_hash = ?
              AND telegram_user_id = ?
              AND status = 'issued'
              AND expires_at > ?
            """,
            (resolved_at, token_hash, telegram_user_id, resolved_at),
        )
        return cursor.rowcount == 1

    return run_write_with_retry(operation)


def revoke_guide_shop_navigation_tokens(
    telegram_user_id: int, revoked_at: str
) -> int:
    def operation(conn):
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE guide_shop_navigation_tokens
            SET status = 'revoked', revoked_at = ?
            WHERE telegram_user_id = ? AND status = 'issued'
            """,
            (revoked_at, telegram_user_id),
        )
        return cursor.rowcount

    return run_write_with_retry(operation)
    
def track_event(user_id: int | None, event_name: str) -> None:
    def operation(conn):
        cursor = conn.cursor()

        cursor.execute(
            """
            INSERT INTO events (user_id, event_name)
            VALUES (?, ?)
            """,
            (user_id, event_name),
        )

    run_write_with_retry(operation)


def get_third_future_tour_retention_evidence(
    business_date: str,
) -> tuple[list[sqlite3.Row], list[sqlite3.Row], list[sqlite3.Row]]:
    """Return privacy-scoped evidence for aggregate retention calculation."""
    conn = get_connection()
    try:
        conn.execute("BEGIN")
        cohorts = conn.execute(
            """
            WITH distinct_tours AS (
                SELECT
                    user_id,
                    COALESCE(NULLIF(tour_group_id, ''), 'entry:' || id) AS tour_key,
                    MIN(created_at) AS created_at
                FROM tours
                WHERE entry_type = 'tour'
                  AND source != ?
                GROUP BY user_id, tour_key
                HAVING MIN(start_date) > ?
            ), ranked AS (
                SELECT
                    user_id,
                    created_at,
                    ROW_NUMBER() OVER (
                        PARTITION BY user_id
                        ORDER BY datetime(created_at), tour_key
                    ) AS tour_number
                FROM distinct_tours
            )
            SELECT user_id, created_at AS cohort_at
            FROM ranked
            WHERE tour_number = 3
            ORDER BY user_id
            """,
            (SOURCE_GUIDE_OPERATOR, business_date),
        ).fetchall()
        activities = conn.execute(
            """
            SELECT user_id, created_at
            FROM events
            WHERE user_id IS NOT NULL
              AND event_name IN (
                'miniapp_opened', 'calendar_opened', 'calendar_month_opened',
                'miniapp_calendar_opened', 'miniapp_day_opened',
                'next_day_schedule_viewed', 'availability_date_checked',
                'calendar_month_viewed', 'expected_income_viewed',
                'tour_detail_viewed', 'tour_saved', 'day_off_saved',
                'miniapp_tour_created', 'miniapp_tour_updated',
                'miniapp_entry_deleted'
              )
            ORDER BY user_id, datetime(created_at)
            """
        ).fetchall()
        sessions = conn.execute(
            """
            SELECT user_id, created_at
            FROM miniapp_sessions
            ORDER BY user_id, datetime(created_at)
            """
        ).fetchall()
        conn.commit()
        return cohorts, activities, sessions
    finally:
        conn.close()


def get_total_users_count() -> int:
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT COUNT(*) AS total_count FROM users")
    row = cursor.fetchone()
    conn.close()

    return int(row["total_count"]) if row else 0


def get_new_users_today_count() -> int:
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT COUNT(*) AS total_count
        FROM users
        WHERE date(first_seen) = date('now')
        """
    )
    row = cursor.fetchone()
    conn.close()

    return int(row["total_count"]) if row else 0


def get_active_users_last_days(days: int) -> int:
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute(
        f"""
        SELECT COUNT(*) AS total_count
        FROM users
        WHERE datetime(last_seen) >= datetime('now', '-{days} days')
        """
    )
    row = cursor.fetchone()
    conn.close()

    return int(row["total_count"]) if row else 0


def get_event_count_today(event_name: str) -> int:
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT COUNT(*) AS total_count
        FROM events
        WHERE event_name = ?
          AND date(created_at) = date('now')
        """,
        (event_name,),
    )
    row = cursor.fetchone()
    conn.close()

    return int(row["total_count"]) if row else 0

def get_unique_event_users_today(event_name: str) -> int:
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT COUNT(DISTINCT user_id) AS total_count
        FROM events
        WHERE event_name = ?
          AND user_id IS NOT NULL
          AND date(created_at) = date('now')
        """,
        (event_name,),
    )
    row = cursor.fetchone()
    conn.close()

    return int(row["total_count"]) if row else 0


def get_repeat_active_users_last_days(days: int) -> int:
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute(
        f"""
        SELECT COUNT(*) AS total_count
        FROM users
        WHERE datetime(last_seen) >= datetime('now', '-{days} days')
          AND datetime(first_seen) < datetime('now', '-{days} days')
        """
    )
    row = cursor.fetchone()
    conn.close()

    return int(row["total_count"]) if row else 0


def get_user_notification_settings(user_id: int) -> dict:
    register_user(user_id)

    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT notifications_enabled, notification_time
        FROM users
        WHERE user_id = ?
        LIMIT 1
        """,
        (user_id,),
    )

    row = cursor.fetchone()
    conn.close()

    if not row:
        return {
            "notifications_enabled": False,
            "notification_time": "21:00",
        }

    return {
        "notifications_enabled": bool(row["notifications_enabled"]),
        "notification_time": row["notification_time"] or "21:00",
    }


def set_notifications_enabled(user_id: int, enabled: bool) -> None:
    ensure_db_ready()
    guide_os_id = new_guide_os_id()

    def operation(conn):
        cursor = conn.cursor()

        cursor.execute(
            """
            INSERT INTO users (user_id, notifications_enabled, guide_os_id)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                notifications_enabled = excluded.notifications_enabled
            """,
            (user_id, int(enabled), guide_os_id),
        )

    run_write_with_retry(operation)


def set_notification_time(user_id: int, time_text: str) -> None:
    ensure_db_ready()
    guide_os_id = new_guide_os_id()

    def operation(conn):
        cursor = conn.cursor()

        cursor.execute(
            """
            INSERT INTO users (
                user_id, notification_time, last_tour_reminder_date, guide_os_id
            )
            VALUES (?, ?, NULL, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                notification_time = excluded.notification_time,
                last_tour_reminder_date = NULL
            """,
            (user_id, time_text, guide_os_id),
        )

    run_write_with_retry(operation)


def get_users_with_notifications_enabled() -> list[dict]:
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT user_id, notification_time, last_tour_reminder_date
        FROM users
        WHERE notifications_enabled = 1
        """
    )

    rows = cursor.fetchall()
    conn.close()

    return [dict(row) for row in rows]


def update_last_tour_reminder_date(user_id: int, reminder_date: str) -> None:
    def operation(conn):
        cursor = conn.cursor()

        cursor.execute(
            """
            UPDATE users
            SET last_tour_reminder_date = ?
            WHERE user_id = ?
            """,
            (reminder_date, user_id),
        )

    run_write_with_retry(operation)


def get_entries_for_reminder_date(user_id: int, target_date: str) -> list[dict]:
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT id, company, city, start_date, end_date, status, note, entry_type
        FROM tours
        WHERE user_id = ?
          AND status IN (?, ?)
          AND start_date <= ?
          AND end_date >= ?
          AND entry_type IN (?, ?)
        ORDER BY
            CASE
                WHEN entry_type = ? THEN 1
                ELSE 0
            END,
            start_date,
            end_date,
            id
        """,
        (
            user_id,
            STATUS_RESERVED,
            STATUS_CONFIRMED,
            target_date,
            target_date,
            ENTRY_TYPE_TOUR,
            ENTRY_TYPE_DAY_OFF,
            ENTRY_TYPE_DAY_OFF,
        ),
    )

    rows = cursor.fetchall()
    conn.close()

    return [dict(row) for row in rows]

def reset_last_tour_reminder_date(user_id: int) -> None:
    def operation(conn):
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE users
            SET last_tour_reminder_date = NULL
            WHERE user_id = ?
            """,
            (user_id,),
        )

    run_write_with_retry(operation)
    
def get_all_user_ids() -> list[int]:
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT user_id
        FROM users
        ORDER BY user_id
        """
    )

    rows = cursor.fetchall()
    conn.close()

    return [row["user_id"] for row in rows]

def has_user_tours(user_id: int) -> bool:
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT 1 FROM tours
        WHERE user_id = ?
        LIMIT 1
        """,
        (user_id,),
    )

    result = cursor.fetchone()
    conn.close()

    return result is not None


def get_user_profile(user_id: int) -> dict | None:
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT user_id, display_name, first_seen, guide_types_json, guide_languages_json
        FROM users
        WHERE user_id = ?
        LIMIT 1
        """,
        (user_id,),
    )

    row = cursor.fetchone()
    conn.close()

    return dict(row) if row else None


def update_user_display_name(user_id: int, display_name: str) -> bool:
    def operation(conn):
        cursor = conn.cursor()

        cursor.execute(
            """
            UPDATE users
            SET display_name = ?
            WHERE user_id = ?
            """,
            (display_name, user_id),
        )

        return cursor.rowcount > 0

    return run_write_with_retry(operation)


def apply_user_profile_patch(
    user_id: int,
    *,
    display_name: str | None = None,
    guide_types: list[dict] | None = None,
    guide_languages: list[str] | None = None,
    notifications_enabled: bool | None = None,
    notification_time: str | None = None,
) -> bool:
    guide_types_json: str | None = None
    guide_languages_json: str | None = None
    if guide_types is not None:
        guide_types_json = json.dumps(guide_types, ensure_ascii=False, separators=(",", ":"))
    if guide_languages is not None:
        guide_languages_json = json.dumps(
            guide_languages, ensure_ascii=False, separators=(",", ":")
        )

    def operation(conn):
        cursor = conn.cursor()
        updates: list[str] = []
        params: list[Any] = []
        if display_name is not None:
            updates.append("display_name = ?")
            params.append(display_name)
        if guide_types_json is not None:
            updates.append("guide_types_json = ?")
            params.append(guide_types_json)
        if guide_languages_json is not None:
            updates.append("guide_languages_json = ?")
            params.append(guide_languages_json)
        if notifications_enabled is not None:
            updates.append("notifications_enabled = ?")
            params.append(int(notifications_enabled))
        if notification_time is not None:
            updates.append("notification_time = ?")
            params.append(notification_time)
            updates.append("last_tour_reminder_date = NULL")
        if not updates:
            return True
        params.append(user_id)
        cursor.execute(
            f"UPDATE users SET {', '.join(updates)} WHERE user_id = ?",
            params,
        )
        return cursor.rowcount > 0

    return run_write_with_retry(operation)


def update_user_guide_types(user_id: int, guide_types: list[dict]) -> bool:
    return apply_user_profile_patch(user_id, guide_types=guide_types)


def update_user_guide_languages(user_id: int, languages: list[str]) -> bool:
    return apply_user_profile_patch(user_id, guide_languages=languages)


def get_guide_operator_assignment(assignment_id: str, *, conn=None) -> dict | None:
    own_connection = conn is None
    if own_connection:
        ensure_db_ready()
        conn = get_connection()
    row = conn.execute(
        """
        SELECT *
        FROM guide_operator_assignments
        WHERE projection_mode = 'legacy_range' AND assignment_id = ?
        LIMIT 1
        """,
        (assignment_id,),
    ).fetchone()
    if own_connection:
        conn.close()
    return dict(row) if row else None


def get_guide_operator_connection(connection_id: str) -> dict | None:
    ensure_db_ready()
    conn = get_connection()
    row = conn.execute(
        """
        SELECT *
        FROM guide_operator_connections
        WHERE connection_id = ?
        LIMIT 1
        """,
        (connection_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def get_guide_operator_connection_for_guide(
    guide_os_id: str, connection_id: str
) -> dict | None:
    identity = validate_guide_os_id(guide_os_id)
    ensure_db_ready()
    conn = get_connection()
    row = conn.execute(
        """
        SELECT *
        FROM guide_operator_connections
        WHERE connection_id = ? AND guide_os_id = ?
        LIMIT 1
        """,
        (connection_id, identity),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def list_guide_operator_connections_for_guide(guide_os_id: str) -> list[dict]:
    identity = validate_guide_os_id(guide_os_id)
    ensure_db_ready()
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT *
        FROM guide_operator_connections
        WHERE guide_os_id = ?
        ORDER BY invited_at DESC, connection_id ASC
        """,
        (identity,),
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_guide_operator_connection_inbox(event_id: str) -> dict | None:
    ensure_db_ready()
    conn = get_connection()
    row = conn.execute(
        """
        SELECT *
        FROM guide_operator_connection_inbox
        WHERE event_id = ?
        LIMIT 1
        """,
        (event_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def get_guide_operator_connection_decision(connection_id: str) -> dict | None:
    ensure_db_ready()
    conn = get_connection()
    row = conn.execute(
        """
        SELECT *
        FROM guide_operator_connection_decisions
        WHERE connection_id = ?
        LIMIT 1
        """,
        (connection_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


# --- GC-2A: guide-controlled calendar grants (busy-day sharing per company/month)


def _latest_confirmed_connection_sql(conn, guide_os_id: str, company_id: str):
    return conn.execute(
        """
        SELECT *
        FROM guide_operator_connections
        WHERE guide_os_id = ? AND company_id = ? AND status = 'confirmed'
        ORDER BY COALESCE(decided_at, invited_at) DESC, invited_at DESC,
                 connection_id ASC
        LIMIT 1
        """,
        (guide_os_id, company_id),
    ).fetchone()


def get_latest_confirmed_guide_operator_connection(
    guide_os_id: str, company_id: str, *, conn=None
) -> dict | None:
    """Newest confirmed (guide, company) connection, or None (fail closed)."""
    own_connection = conn is None
    if own_connection:
        ensure_db_ready()
        conn = get_connection()
    try:
        row = _latest_confirmed_connection_sql(conn, guide_os_id, company_id)
    finally:
        if own_connection:
            conn.close()
    return dict(row) if row else None


def apply_guide_operator_calendar_grants(
    conn,
    *,
    guide_os_id: str,
    company_id: str,
    connection_id: str,
    grant_months: list[str],
    revoke_months: list[str],
    now: str,
) -> None:
    """Upsert/revoke month grants inside the caller's write transaction."""
    for month in grant_months:
        conn.execute(
            """
            INSERT INTO guide_operator_calendar_grants (
                guide_os_id, company_id, month, connection_id,
                granted_at, revoked_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, NULL, ?, ?)
            ON CONFLICT(guide_os_id, company_id, month) DO UPDATE SET
                granted_at = CASE
                    WHEN revoked_at IS NULL
                         AND connection_id = excluded.connection_id
                    THEN granted_at ELSE excluded.granted_at END,
                connection_id = excluded.connection_id,
                revoked_at = NULL,
                updated_at = excluded.updated_at
            """,
            (guide_os_id, company_id, month, connection_id, now, now, now),
        )
    for month in revoke_months:
        conn.execute(
            """
            UPDATE guide_operator_calendar_grants
            SET revoked_at = ?, updated_at = ?
            WHERE guide_os_id = ? AND company_id = ? AND month = ?
              AND revoked_at IS NULL
            """,
            (now, now, guide_os_id, company_id, month),
        )


def list_active_guide_operator_calendar_grant_months(
    guide_os_id: str,
    company_id: str,
    connection_id: str,
    *,
    from_month: str | None = None,
    to_month: str | None = None,
    conn=None,
) -> list[str]:
    """Months granted under exactly this connection and not revoked."""
    own_connection = conn is None
    if own_connection:
        ensure_db_ready()
        conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT month
            FROM guide_operator_calendar_grants
            WHERE guide_os_id = ? AND company_id = ? AND connection_id = ?
              AND revoked_at IS NULL
              AND (? IS NULL OR month >= ?)
              AND (? IS NULL OR month <= ?)
            ORDER BY month ASC
            """,
            (
                guide_os_id,
                company_id,
                connection_id,
                from_month,
                from_month,
                to_month,
                to_month,
            ),
        ).fetchall()
    finally:
        if own_connection:
            conn.close()
    return [row["month"] for row in rows]


def open_guide_operator_calendar_full_access(
    conn,
    *,
    guide_os_id: str,
    company_id: str,
    connection_id: str,
    from_month: str,
    now: str,
) -> None:
    """Open the whole calendar inside the caller's write transaction.

    Repeating it while open under the same connection keeps the original start.
    """
    conn.execute(
        """
        INSERT INTO guide_operator_calendar_full_access (
            guide_os_id, company_id, connection_id, from_month,
            granted_at, revoked_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, NULL, ?, ?)
        ON CONFLICT(guide_os_id, company_id) DO UPDATE SET
            from_month = CASE
                WHEN revoked_at IS NULL
                     AND connection_id = excluded.connection_id
                THEN from_month ELSE excluded.from_month END,
            granted_at = CASE
                WHEN revoked_at IS NULL
                     AND connection_id = excluded.connection_id
                THEN granted_at ELSE excluded.granted_at END,
            connection_id = excluded.connection_id,
            revoked_at = NULL,
            updated_at = excluded.updated_at
        """,
        (guide_os_id, company_id, connection_id, from_month, now, now, now),
    )


def close_guide_operator_calendar_access(
    conn, *, guide_os_id: str, company_id: str, now: str
) -> None:
    """Close everything for one company: full access and every month grant."""
    for table in (
        "guide_operator_calendar_full_access",
        "guide_operator_calendar_grants",
    ):
        conn.execute(
            f"""
            UPDATE {table}
            SET revoked_at = ?, updated_at = ?
            WHERE guide_os_id = ? AND company_id = ? AND revoked_at IS NULL
            """,
            (now, now, guide_os_id, company_id),
        )


def get_guide_operator_calendar_full_access_from_month(
    guide_os_id: str, company_id: str, connection_id: str, *, conn=None
) -> str | None:
    """First month covered by full access under exactly this connection."""
    own_connection = conn is None
    if own_connection:
        ensure_db_ready()
        conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT from_month
            FROM guide_operator_calendar_full_access
            WHERE guide_os_id = ? AND company_id = ? AND connection_id = ?
              AND revoked_at IS NULL
            """,
            (guide_os_id, company_id, connection_id),
        ).fetchone()
    finally:
        if own_connection:
            conn.close()
    return row["from_month"] if row else None


def get_guide_operator_assignment_for_guide(
    guide_os_id: str, assignment_id: str
) -> dict | None:
    identity = validate_guide_os_id(guide_os_id)
    ensure_db_ready()
    conn = get_connection()
    row = conn.execute(
        """
        SELECT *
        FROM guide_operator_assignments
        WHERE projection_mode = 'legacy_range' AND assignment_id = ? AND guide_os_id = ?
        LIMIT 1
        """,
        (assignment_id, identity),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def get_guide_operator_assignment_projection_for_guide(
    guide_os_id: str, assignment_id: str
) -> dict | None:
    """Guide-bound assignment row for any supported projection mode (legacy range or explicit days)."""
    identity = validate_guide_os_id(guide_os_id)
    ensure_db_ready()
    conn = get_connection()
    row = conn.execute(
        """
        SELECT *
        FROM guide_operator_assignments
        WHERE projection_mode IN ('legacy_range','explicit_days')
          AND assignment_id = ? AND guide_os_id = ?
        LIMIT 1
        """,
        (assignment_id, identity),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def list_guide_operator_pending_offers(guide_os_id: str) -> list[dict]:
    identity = validate_guide_os_id(guide_os_id)
    ensure_db_ready()
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT *
        FROM guide_operator_assignments
        WHERE projection_mode IN ('legacy_range','explicit_days') AND guide_os_id = ? AND status = 'offered'
        ORDER BY offered_at ASC, assignment_id ASC
        """,
        (identity,),
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def list_guide_operator_lifecycle_assignments(guide_os_id: str) -> list[dict]:
    """Offered, accepted, and cancelled assignments for guide-facing lifecycle lists."""
    identity = validate_guide_os_id(guide_os_id)
    ensure_db_ready()
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT *
        FROM guide_operator_assignments
        WHERE projection_mode IN ('legacy_range','explicit_days') AND guide_os_id = ?
          AND status IN ('offered', 'accepted', 'cancelled')
        ORDER BY start_date ASC, assignment_id ASC
        """,
        (identity,),
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_guide_operator_assignment_version(
    assignment_id: str, version_number: int
) -> dict | None:
    ensure_db_ready()
    conn = get_connection()
    row = conn.execute(
        """
        SELECT *
        FROM guide_operator_assignment_versions
        WHERE assignment_id = ? AND version_number = ?
        LIMIT 1
        """,
        (assignment_id, version_number),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def get_guide_operator_decision(assignment_id: str) -> dict | None:
    ensure_db_ready()
    conn = get_connection()
    row = conn.execute(
        """
        SELECT *
        FROM guide_operator_assignment_decisions
        WHERE assignment_id = ?
        LIMIT 1
        """,
        (assignment_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def get_guide_operator_critical_version_decision(
    *,
    assignment_id: str,
    version_number: int,
) -> dict | None:
    ensure_db_ready()
    conn = get_connection()
    row = conn.execute(
        """
        SELECT *
        FROM guide_operator_critical_version_decisions
        WHERE assignment_id = ? AND version_number = ?
        LIMIT 1
        """,
        (assignment_id, version_number),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def get_guide_operator_critical_version_decision_by_event(
    decision_event_id: str,
) -> dict | None:
    ensure_db_ready()
    conn = get_connection()
    row = conn.execute(
        """
        SELECT *
        FROM guide_operator_critical_version_decisions
        WHERE decision_event_id = ?
        LIMIT 1
        """,
        (decision_event_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def get_guide_operator_offer_inbox(event_id: str) -> dict | None:
    ensure_db_ready()
    conn = get_connection()
    row = conn.execute(
        """
        SELECT *
        FROM guide_operator_offer_inbox
        WHERE event_id = ?
        LIMIT 1
        """,
        (event_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def get_guide_operator_cancellation_inbox(event_id: str) -> dict | None:
    ensure_db_ready()
    conn = get_connection()
    row = conn.execute(
        """
        SELECT *
        FROM guide_operator_cancellation_inbox
        WHERE event_id = ?
        LIMIT 1
        """,
        (event_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def get_guide_operator_assignment_lifecycle_inbox(event_id: str) -> dict | None:
    ensure_db_ready()
    conn = get_connection()
    row = conn.execute(
        """
        SELECT *
        FROM guide_operator_assignment_lifecycle_inbox
        WHERE event_id = ?
        LIMIT 1
        """,
        (event_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def get_guide_operator_version_inbox(event_id: str) -> dict | None:
    ensure_db_ready()
    conn = get_connection()
    row = conn.execute(
        """
        SELECT *
        FROM guide_operator_version_inbox
        WHERE event_id = ?
        LIMIT 1
        """,
        (event_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def list_guide_operator_assignment_versions(assignment_id: str) -> list[dict]:
    ensure_db_ready()
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT *
        FROM guide_operator_assignment_versions
        WHERE assignment_id = ?
        ORDER BY version_number ASC
        """,
        (assignment_id,),
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_guide_operator_version_acknowledgement(
    *,
    assignment_id: str | None = None,
    version_number: int | None = None,
    decision_event_id: str | None = None,
) -> dict | None:
    ensure_db_ready()
    conn = get_connection()
    if decision_event_id is not None:
        row = conn.execute(
            """
            SELECT *
            FROM guide_operator_version_acknowledgements
            WHERE decision_event_id = ?
            LIMIT 1
            """,
            (decision_event_id,),
        ).fetchone()
    elif assignment_id is not None and version_number is not None:
        row = conn.execute(
            """
            SELECT *
            FROM guide_operator_version_acknowledgements
            WHERE assignment_id = ? AND version_number = ?
            LIMIT 1
            """,
            (assignment_id, version_number),
        ).fetchone()
    else:
        conn.close()
        raise ValueError("version acknowledgement lookup requires identifiers")
    conn.close()
    return dict(row) if row else None


def list_guide_operator_outbox_events(
    *, assignment_id: str | None = None, event_type: str | None = None
) -> list[dict]:
    ensure_db_ready()
    conn = get_connection()
    clauses: list[str] = []
    params: list[Any] = []
    if assignment_id is not None:
        clauses.append("aggregate_id = ?")
        params.append(assignment_id)
    if event_type is not None:
        clauses.append("event_type = ?")
        params.append(event_type)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"""
        SELECT *
        FROM guide_operator_outbox
        {where}
        ORDER BY id ASC
        """,
        params,
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def count_guide_operator_projections(assignment_id: str) -> int:
    ensure_db_ready()
    conn = get_connection()
    row = conn.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM tours
        WHERE source = ? AND note = ?
        """,
        (SOURCE_GUIDE_OPERATOR, f"go_assignment:{assignment_id}"),
    ).fetchone()
    conn.close()
    return int(row["cnt"]) if row else 0


def get_guide_operator_outbox_by_event_id(event_id: str) -> dict | None:
    ensure_db_ready()
    conn = get_connection()
    row = conn.execute(
        """
        SELECT *
        FROM guide_operator_outbox
        WHERE event_id = ?
        LIMIT 1
        """,
        (event_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def claim_guide_operator_outbox_for_delivery(
    *,
    now_iso: str,
    lease_until_iso: str,
    deliverable_event_types: tuple[str, ...],
    permanent_error_codes: tuple[str, ...],
    event_id: str | None = None,
    allow_explicit_days: bool = False,
) -> dict | None:
    """Atomically claim one eligible undelivered outbox row for outbound HTTP."""
    ensure_db_ready()
    if not deliverable_event_types:
        return None

    type_placeholders = ",".join("?" for _ in deliverable_event_types)
    permanent_placeholders = (
        ",".join("?" for _ in permanent_error_codes) if permanent_error_codes else ""
    )

    def operation(conn):
        params: list[Any] = list(deliverable_event_types)
        clauses = [
            "delivered_at IS NULL",
            f"event_type IN ({type_placeholders})",
            "(next_attempt_at IS NULL OR next_attempt_at <= ?)",
        ]
        # Unknown modes always remain held. Explicit return envelopes are v1-compatible
        # but require separate rollout approval; enabling intake alone is insufficient.
        modes = (
            "('legacy_range','explicit_days')"
            if allow_explicit_days is True else "('legacy_range')"
        )
        mode_guard = (
            "NOT EXISTS (SELECT 1 FROM guide_operator_assignments AS a "
            "WHERE a.assignment_id = guide_operator_outbox.aggregate_id "
            f"AND a.projection_mode NOT IN {modes})"
        )
        clauses.append(mode_guard)
        params.append(now_iso)
        if permanent_error_codes:
            clauses.append(
                f"(last_error_code IS NULL OR last_error_code NOT IN ({permanent_placeholders}))"
            )
            params.extend(permanent_error_codes)
        if event_id is not None:
            clauses.append("event_id = ?")
            params.append(event_id)
        where = " AND ".join(clauses)
        candidate = conn.execute(
            f"""
            SELECT *
            FROM guide_operator_outbox
            WHERE {where}
            ORDER BY created_at ASC, id ASC
            LIMIT 1
            """,
            params,
        ).fetchone()
        if candidate is None:
            return None
        claim_params = [
            lease_until_iso,
            int(candidate["id"]),
            now_iso,
            *deliverable_event_types,
        ]
        claim_sql = f"""
            UPDATE guide_operator_outbox
            SET attempt_count = attempt_count + 1,
                next_attempt_at = ?
            WHERE id = ?
              AND delivered_at IS NULL
              AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
              AND event_type IN ({type_placeholders})
        """
        if permanent_error_codes:
            claim_sql += f"""
              AND (last_error_code IS NULL OR last_error_code NOT IN ({permanent_placeholders}))
            """
            claim_params.extend(permanent_error_codes)
        if event_id is not None:
            claim_sql += " AND event_id = ?"
            claim_params.append(event_id)
        claim_sql += " AND " + mode_guard
        cursor = conn.execute(claim_sql, claim_params)
        if cursor.rowcount != 1:
            return None
        claimed = conn.execute(
            """
            SELECT *
            FROM guide_operator_outbox
            WHERE id = ?
            LIMIT 1
            """,
            (int(candidate["id"]),),
        ).fetchone()
        return dict(claimed) if claimed else None

    return run_write_with_retry(operation)


def finish_guide_operator_outbox_delivery(
    *,
    outbox_id: int,
    attempt_count: int,
    outcome: str,
    now_iso: str,
    next_attempt_at: str | None,
    last_error_code: str | None,
    delivered_at: str | None,
) -> dict | None:
    """Persist delivery outcome for a previously claimed outbox row."""
    ensure_db_ready()

    def operation(conn):
        if outcome == "delivered":
            cursor = conn.execute(
                """
                UPDATE guide_operator_outbox
                SET delivered_at = ?,
                    last_error_code = NULL,
                    next_attempt_at = NULL
                WHERE id = ?
                  AND attempt_count = ?
                  AND delivered_at IS NULL
                """,
                (delivered_at or now_iso, outbox_id, attempt_count),
            )
        else:
            cursor = conn.execute(
                """
                UPDATE guide_operator_outbox
                SET last_error_code = ?,
                    next_attempt_at = ?
                WHERE id = ?
                  AND attempt_count = ?
                  AND delivered_at IS NULL
                """,
                (last_error_code, next_attempt_at or now_iso, outbox_id, attempt_count),
            )
        if cursor.rowcount != 1:
            return None
        row = conn.execute(
            """
            SELECT *
            FROM guide_operator_outbox
            WHERE id = ?
            LIMIT 1
            """,
            (outbox_id,),
        ).fetchone()
        return dict(row) if row else None

    return run_write_with_retry(operation)


def get_guide_operator_guide_notification_by_source_event_id(
    source_event_id: str,
) -> dict | None:
    ensure_db_ready()
    conn = get_connection()
    row = conn.execute(
        """
        SELECT *
        FROM guide_operator_guide_notifications
        WHERE source_event_id = ?
        LIMIT 1
        """,
        (source_event_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def list_guide_operator_guide_notifications_for_guide(
    guide_os_id: str,
) -> list[dict]:
    """Newest-first guide notifications for one immutable guide_os_id."""
    ensure_db_ready()
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT *
        FROM guide_operator_guide_notifications
        WHERE guide_os_id = ?
        ORDER BY created_at DESC, id DESC
        """,
        (guide_os_id,),
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def count_guide_operator_guide_notifications(
    *,
    guide_os_id: str | None = None,
    notification_type: str | None = None,
) -> int:
    ensure_db_ready()
    conn = get_connection()
    clauses: list[str] = []
    params: list[Any] = []
    if guide_os_id is not None:
        clauses.append("guide_os_id = ?")
        params.append(guide_os_id)
    if notification_type is not None:
        clauses.append("notification_type = ?")
        params.append(notification_type)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    row = conn.execute(
        f"SELECT COUNT(*) AS cnt FROM guide_operator_guide_notifications {where}",
        params,
    ).fetchone()
    conn.close()
    return int(row["cnt"]) if row else 0


def is_guide_operator_guide_notification_current(
    *, notification_id: int, now_iso: str
) -> bool | None:
    """Return current lifecycle relevance, or None when evidence is incomplete."""
    ensure_db_ready()
    conn = get_connection()
    try:
        notification = conn.execute(
            """
            SELECT guide_os_id, notification_type, connection_id,
                   assignment_id, version_number, source_event_id,
                   guide_request_recipient_id
            FROM guide_operator_guide_notifications
            WHERE id = ?
            LIMIT 1
            """,
            (notification_id,),
        ).fetchone()
        if notification is None:
            return None

        notification_type = str(notification["notification_type"])
        guide_os_id = str(notification["guide_os_id"])
        if notification_type in {"guide_request_received", "guide_request_closed"}:
            request = conn.execute(
                """
                SELECT state, close_reason, my_response_state,
                       julianday(response_deadline) > julianday(?) AS open_deadline
                FROM guide_exchange_requests
                WHERE recipient_id = ? AND guide_os_id = ?
                LIMIT 1
                """,
                (now_iso, notification["guide_request_recipient_id"], guide_os_id),
            ).fetchone()
            if request is None or request["open_deadline"] is None:
                return None
            if notification_type == "guide_request_received":
                return request["state"] == "open" and request["open_deadline"] == 1
            return request["my_response_state"] != "none" and (
                request["state"] == "guide_selected"
                or (
                    request["state"] == "closed"
                    and request["close_reason"] in ("filled", "cancelled")
                )
            )
        if notification_type in {
            "connection_invitation",
            "connection_disconnection",
        }:
            connection = conn.execute(
                """
                SELECT status,
                       julianday(invitation_expires_at) > julianday(?) AS unexpired
                FROM guide_operator_connections
                WHERE connection_id = ? AND guide_os_id = ?
                LIMIT 1
                """,
                (now_iso, notification["connection_id"], guide_os_id),
            ).fetchone()
            if connection is None:
                return None
            if notification_type == "connection_invitation":
                if connection["unexpired"] is None:
                    return None
                return (
                    connection["status"] == "invited"
                    and connection["unexpired"] == 1
                )
            return connection["status"] == "disconnected"

        assignment = conn.execute(
            """
            SELECT status, active_version_number, active_version_unread,
                   pending_critical_version_number
            FROM guide_operator_assignments
            WHERE assignment_id = ? AND guide_os_id = ?
            LIMIT 1
            """,
            (notification["assignment_id"], guide_os_id),
        ).fetchone()
        if assignment is None:
            return None
        try:
            version_number = int(notification["version_number"])
        except (TypeError, ValueError):
            return None
        if notification_type == "assignment_offer":
            try:
                active_version = int(assignment["active_version_number"])
            except (TypeError, ValueError):
                return None
            return assignment["status"] == "offered" and active_version == version_number
        if notification_type == "ordinary_version_change":
            try:
                active_version = int(assignment["active_version_number"])
                active_unread = int(assignment["active_version_unread"])
            except (TypeError, ValueError):
                return None
            return (
                assignment["status"] == "accepted"
                and active_version == version_number
                and active_unread == 1
            )
        if notification_type == "critical_confirmation_required":
            pending = assignment["pending_critical_version_number"]
            return (
                assignment["status"] == "accepted"
                and pending is not None
                and int(pending) == version_number
            )
        if notification_type == "assignment_cancellation":
            try:
                active_version = int(assignment["active_version_number"])
            except (TypeError, ValueError):
                return None
            partial = conn.execute(
                "SELECT 1 FROM guide_operator_day_cancellations "
                "WHERE event_id = ? AND actor = 'operator' AND applied = 1 AND whole = 0",
                (notification["source_event_id"],),
            ).fetchone()
            if partial is not None:
                return True
            return assignment["status"] == "cancelled" and active_version == version_number
        return None
    finally:
        conn.close()


def claim_guide_operator_guide_notification_for_delivery(
    *,
    now_iso: str,
    lease_until_iso: str,
    permanent_error_codes: tuple[str, ...],
    source_event_id: str | None = None,
    notification_id: int | None = None,
) -> dict | None:
    """Atomically claim one eligible pending guide notification for Telegram send."""
    ensure_db_ready()

    def operation(conn):
        clauses = [
            "NOT EXISTS (SELECT 1 FROM guide_operator_assignments AS a WHERE a.assignment_id = guide_operator_guide_notifications.assignment_id AND a.projection_mode NOT IN ('legacy_range', 'explicit_days'))",
            "delivery_status = 'pending'",
            "(next_attempt_at IS NULL OR next_attempt_at <= ?)",
        ]
        params: list[Any] = [now_iso]
        if permanent_error_codes:
            placeholders = ",".join("?" for _ in permanent_error_codes)
            clauses.append(
                f"(last_error_code IS NULL OR last_error_code NOT IN ({placeholders}))"
            )
            params.extend(permanent_error_codes)
        if source_event_id is not None:
            clauses.append("source_event_id = ?")
            params.append(source_event_id)
        if notification_id is not None:
            clauses.append("id = ?")
            params.append(int(notification_id))
        where = " AND ".join(clauses)
        candidate = conn.execute(
            f"""
            SELECT *
            FROM guide_operator_guide_notifications
            WHERE {where}
            ORDER BY created_at ASC, id ASC
            LIMIT 1
            """,
            params,
        ).fetchone()
        if candidate is None:
            return None
        claim_params: list[Any] = [lease_until_iso, int(candidate["id"]), now_iso]
        claim_sql = """
            UPDATE guide_operator_guide_notifications
            SET attempt_count = attempt_count + 1,
                next_attempt_at = ?
            WHERE id = ?
              AND delivery_status = 'pending'
              AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
        """
        if permanent_error_codes:
            placeholders = ",".join("?" for _ in permanent_error_codes)
            claim_sql += f"""
              AND (last_error_code IS NULL OR last_error_code NOT IN ({placeholders}))
            """
            claim_params.extend(permanent_error_codes)
        if source_event_id is not None:
            claim_sql += " AND source_event_id = ?"
            claim_params.append(source_event_id)
        if notification_id is not None:
            claim_sql += " AND id = ?"
            claim_params.append(int(notification_id))
        cursor = conn.execute(claim_sql, claim_params)
        if cursor.rowcount != 1:
            return None
        claimed = conn.execute(
            """
            SELECT *
            FROM guide_operator_guide_notifications
            WHERE id = ?
            LIMIT 1
            """,
            (int(candidate["id"]),),
        ).fetchone()
        return dict(claimed) if claimed else None

    return run_write_with_retry(operation)


def finish_guide_operator_guide_notification_delivery(
    *,
    notification_id: int,
    attempt_count: int,
    outcome: str,
    now_iso: str,
    next_attempt_at: str | None,
    last_error_code: str | None,
    delivered_at: str | None = None,
    failed_at: str | None = None,
) -> dict | None:
    """Persist Telegram delivery outcome for a previously claimed notification."""
    ensure_db_ready()

    def operation(conn):
        if outcome == "delivered":
            cursor = conn.execute(
                """
                UPDATE guide_operator_guide_notifications
                SET delivery_status = 'delivered',
                    delivered_at = ?,
                    failed_at = NULL,
                    last_error_code = NULL,
                    next_attempt_at = NULL
                WHERE id = ?
                  AND attempt_count = ?
                  AND delivery_status = 'pending'
                """,
                (delivered_at or now_iso, notification_id, attempt_count),
            )
        elif outcome == "failed":
            cursor = conn.execute(
                """
                UPDATE guide_operator_guide_notifications
                SET delivery_status = 'failed',
                    failed_at = ?,
                    last_error_code = ?,
                    next_attempt_at = ?
                WHERE id = ?
                  AND attempt_count = ?
                  AND delivery_status = 'pending'
                """,
                (
                    failed_at or now_iso,
                    last_error_code,
                    next_attempt_at or now_iso,
                    notification_id,
                    attempt_count,
                ),
            )
        elif outcome == "retrying":
            cursor = conn.execute(
                """
                UPDATE guide_operator_guide_notifications
                SET delivery_status = 'pending',
                    last_error_code = ?,
                    next_attempt_at = ?,
                    failed_at = NULL
                WHERE id = ?
                  AND attempt_count = ?
                  AND delivery_status = 'pending'
                """,
                (
                    last_error_code,
                    next_attempt_at or now_iso,
                    notification_id,
                    attempt_count,
                ),
            )
        else:
            return None
        if cursor.rowcount != 1:
            return None
        row = conn.execute(
            """
            SELECT *
            FROM guide_operator_guide_notifications
            WHERE id = ?
            LIMIT 1
            """,
            (notification_id,),
        ).fetchone()
        return dict(row) if row else None

    return run_write_with_retry(operation)


def list_daily_tips(user_id: int, from_date: str, to_date: str) -> list[dict]:
    with get_db_connection() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT tip_date AS date, amount FROM daily_tips "
            "WHERE user_id = ? AND tip_date BETWEEN ? AND ? ORDER BY tip_date",
            (user_id, from_date, to_date),
        )]


def set_daily_tips(user_id: int, tip_date: str, amount: int) -> None:
    def operation(conn):
        if amount == 0:
            conn.execute("DELETE FROM daily_tips WHERE user_id = ? AND tip_date = ?",
                         (user_id, tip_date))
        else:
            conn.execute(
                "INSERT INTO daily_tips(user_id, tip_date, amount) VALUES (?, ?, ?) "
                "ON CONFLICT(user_id, tip_date) DO UPDATE SET "
                "amount = excluded.amount, updated_at = CURRENT_TIMESTAMP",
                (user_id, tip_date, amount),
            )
    run_write_with_retry(operation)


def read_guide_operator_assignment_for_guide(
    guide_os_id: str, assignment_id: str
) -> dict | None:
    """Session-scoped lifecycle lookup; mutations must recheck state in their transaction."""
    identity = validate_guide_os_id(guide_os_id)
    ensure_db_ready()
    with get_db_connection() as conn:
        row = conn.execute(
            "SELECT * FROM guide_operator_assignments WHERE guide_os_id=? AND assignment_id=? "
            "AND projection_mode IN ('legacy_range','explicit_days')",
            (identity, assignment_id),
        ).fetchone()
        return dict(row) if row else None
