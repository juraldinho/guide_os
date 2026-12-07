"""Stage 5B read model: agreed Guide Operator remuneration per working day.

Single reader for calendar day details and income reports. Reads only the
effective tables written by ``guide_operator_remuneration_service``: proposed
or pending-critical packages never reach them, cancelled/removed days are not
``active``. Amounts are whole USD integers; ``None`` means "not specified"
and is never coerced to zero. Guide-owned payment state and tips live elsewhere.
"""

from __future__ import annotations

from typing import Any, Iterable

from database.db import get_db_connection

_BASE_SQL = (
    "SELECT e.assignment_id, e.operator_tour_id, e.tour_day_id, "
    "e.effective_version_number, d.calendar_date, d.amount_usd, d.source, "
    "a.status AS assignment_status, a.role "
    "FROM guide_operator_remuneration_effective e "
    "JOIN guide_operator_remuneration_days d ON d.assignment_id=e.assignment_id "
    "AND d.tour_day_id=e.tour_day_id AND d.version_number=e.effective_version_number "
    "JOIN guide_operator_assignments a ON a.assignment_id=e.assignment_id "
    "AND a.company_id=e.company_id AND a.guide_os_id=e.guide_os_id "
    "AND a.operator_tour_id=e.operator_tour_id "
    "JOIN users u ON u.guide_os_id=e.guide_os_id "
    "WHERE u.user_id=? AND e.state='active' AND a.status='accepted'"
)


def _query(
    conn,
    user_id: int,
    *,
    from_date: str | None,
    to_date: str | None,
    assignment_ids: Iterable[str] | None,
) -> list[dict[str, Any]]:
    sql, params = _BASE_SQL, [user_id]
    if from_date is not None:
        sql += " AND d.calendar_date>=?"
        params.append(from_date)
    if to_date is not None:
        sql += " AND d.calendar_date<=?"
        params.append(to_date)
    if assignment_ids is not None:
        ids = sorted(set(assignment_ids))
        if not ids:
            return []
        sql += " AND e.assignment_id IN (%s)" % ",".join("?" * len(ids))
        params.extend(ids)
    sql += " ORDER BY d.calendar_date, e.assignment_id, e.tour_day_id"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def list_effective_remuneration(
    user_id: int,
    *,
    from_date: str | None = None,
    to_date: str | None = None,
    assignment_ids: Iterable[str] | None = None,
    conn=None,
) -> list[dict[str, Any]]:
    """Active agreed days of the session user's accepted assignments."""
    if conn is not None:
        return _query(
            conn, user_id, from_date=from_date, to_date=to_date,
            assignment_ids=assignment_ids,
        )
    with get_db_connection() as own:
        return _query(
            own, user_id, from_date=from_date, to_date=to_date,
            assignment_ids=assignment_ids,
        )


def attach_agreed_remuneration(
    user_id: int, entries: list[dict[str, Any]], *, conn=None
) -> list[dict[str, Any]]:
    """Add ``guide_operator_remuneration`` to explicit-day operator entries.

    Entries without an active agreed row (legacy range projections, no money,
    pending/declined) are returned unchanged so legacy behaviour is preserved.
    """
    targets = [
        e for e in entries
        if e.get("guide_operator_assignment_id") and e.get("guide_operator_tour_day_id")
    ]
    if not targets:
        return entries
    rows = list_effective_remuneration(
        user_id,
        assignment_ids={e["guide_operator_assignment_id"] for e in targets},
        conn=conn,
    )
    by_day = {(r["assignment_id"], r["tour_day_id"]): r for r in rows}
    result = []
    for entry in entries:
        row = by_day.get(
            (entry.get("guide_operator_assignment_id"),
             entry.get("guide_operator_tour_day_id"))
        )
        if row is not None and row["calendar_date"] == entry.get("start_date"):
            entry = {
                **entry,
                "guide_operator_remuneration": {
                    "amount_usd": row["amount_usd"],
                    "source": row["source"],
                    "version": row["effective_version_number"],
                },
            }
        result.append(entry)
    return result
