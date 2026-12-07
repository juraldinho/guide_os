"""Immediate cancellation of accepted Guide Operator days, by the guide or the operator.

Mirrors ``assignment.days_cancelled.v1`` of Guide Operator. Versions are never
rewritten: cancelled days are permanent records and every reader of an agreed or
pending snapshot works on ``without_days(package, cancelled_day_ids(...))``.
"""

from __future__ import annotations

import json
import os
from copy import deepcopy
from datetime import datetime
from typing import Any
from uuid import UUID

from database.db import ensure_db_ready, get_db_connection, run_write_with_retry

EVENT_ASSIGNMENT_DAYS_CANCELLED = "assignment.days_cancelled.v1"
FLAG = "GUIDE_OS_GUIDE_OPERATOR_CANCELLATION_V1_ENABLED"
REASON_MAX_LENGTH = 500
MAX_DAYS = 366
PAYLOAD_KEYS = frozenset(
    {
        "assignment_id",
        "guide_os_id",
        "base_version_number",
        "cancelled_day_ids",
        "whole",
        "reason",
        "actor",
        "cancelled_at",
    }
)
_V2_PACKAGE = "assignment.working_package.v2"


def cancellation_enabled() -> bool:
    return os.environ.get(FLAG, "").strip().lower() in {"1", "true", "yes", "on"}


def cancelled_day_ids(conn, assignment_id: str) -> set[str]:
    return {
        day["tour_day_id"]
        for row in conn.execute(
            "SELECT days_json FROM guide_operator_day_cancellations WHERE assignment_id=?",
            (assignment_id,),
        )
        for day in json.loads(row["days_json"])
    }


def read_cancelled_day_ids(assignment_id: str) -> set[str]:
    ensure_db_ready()
    with get_db_connection() as conn:
        return cancelled_day_ids(conn, assignment_id)


def list_cancellations(assignment_id: str) -> list[dict[str, Any]]:
    ensure_db_ready()
    with get_db_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM guide_operator_day_cancellations WHERE assignment_id=? AND applied=1 "
            "ORDER BY cancelled_at,event_id",
            (assignment_id,),
        ).fetchall()
    return [
        {
            "event_id": row["event_id"],
            "actor": row["actor"],
            "reason": row["reason"],
            "whole": bool(row["whole"]),
            "days": json.loads(row["days_json"]),
            "cancelled_at": row["cancelled_at"],
        }
        for row in rows
    ]


def without_days(package: dict[str, Any], removed: set[str]) -> dict[str, Any]:
    """Copy of a v2 package without cancelled days. Other packages are returned unchanged."""
    if not removed or package.get("schema_version") != _V2_PACKAGE:
        return package
    result = deepcopy(package)
    result["days"] = [d for d in result["days"] if d["tour_day_id"] not in removed]
    for section in ("drivers", "contacts"):
        rows = []
        for row in result.get(section, []):
            row["day_ids"] = [value for value in row["day_ids"] if value not in removed]
            if row["day_ids"]:
                rows.append(row)
        if section in result:
            result[section] = rows
    if result.get("remuneration") is not None:
        result["remuneration"]["days"] = [
            d for d in result["remuneration"]["days"] if d["tour_day_id"] not in removed
        ]
    if result["days"]:
        result["assignment"]["start_date"] = result["days"][0]["date"]
        result["assignment"]["end_date"] = result["days"][-1]["date"]
    return result


def _domain():
    # The assignment service imports this module for filtering; avoid a cycle.
    from services import guide_operator_assignment_service as domain

    return domain


def _invalid(message: str, code: str | None = None):
    return _domain().AssignmentValidationError(
        message, details={"code": code} if code else None
    )


def normalize_reason(value: object) -> str:
    """Mandatory reason: trimmed, at least one word, bounded."""
    reason = value.strip() if isinstance(value, str) else ""
    if not any(c.isalpha() for c in reason) or len(reason) > REASON_MAX_LENGTH:
        raise _invalid("A reason with at least one word is required.", "reason_required")
    return reason


def _uuid4(value: object, field: str) -> str:
    try:
        parsed = UUID(value)  # type: ignore[arg-type]
    except (ValueError, TypeError, AttributeError):
        raise _invalid(f"Invalid {field}.") from None
    if str(parsed) != value:
        raise _invalid(f"Invalid {field}.")
    return str(parsed)


def _day_ids(values: object) -> list[str]:
    if not isinstance(values, list) or len(values) > MAX_DAYS:
        raise _invalid("Invalid day ids.")
    ids = [_uuid4(value, "day id") for value in values]
    if len(set(ids)) != len(ids):
        raise _invalid("Invalid day ids.")
    return sorted(ids)


def validate_operator_payload(payload: object, *, assignment_id: str) -> dict[str, Any]:
    """Strict inbound wire payload sent by Guide Operator."""
    if not isinstance(payload, dict) or set(payload) != PAYLOAD_KEYS:
        raise _invalid("Invalid cancellation payload.")
    version = payload["base_version_number"]
    if (
        payload["assignment_id"] != assignment_id
        or payload["actor"] != "operator"
        or type(payload["whole"]) is not bool
        or type(version) is not int
        or version < 1
    ):
        raise _invalid("Invalid cancellation payload.")
    ids = _day_ids(payload["cancelled_day_ids"])
    if not payload["whole"] and not ids:
        raise _invalid("Partial cancellation requires day ids.")
    try:
        moment = datetime.fromisoformat(str(payload["cancelled_at"]).replace("Z", "+00:00"))
    except ValueError:
        raise _invalid("Invalid cancellation time.") from None
    if moment.utcoffset() is None:
        raise _invalid("Invalid cancellation time.")
    return {**payload, "cancelled_day_ids": ids, "reason": normalize_reason(payload["reason"])}


def _assignment(conn, assignment_id: str, guide_os_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM guide_operator_assignments WHERE assignment_id=? AND guide_os_id=?",
        (assignment_id, guide_os_id),
    ).fetchone()
    if row is None:
        raise _domain().AssignmentNotFoundError("Assignment was not found.")
    return dict(row)


def _version_day_ids(conn, assignment_id: str) -> set[str]:
    found: set[str] = set()
    for row in conn.execute(
        "SELECT working_package_json FROM guide_operator_assignment_versions WHERE assignment_id=?",
        (assignment_id,),
    ):
        package = json.loads(row["working_package_json"])
        found |= {d["tour_day_id"] for d in package.get("days", []) if "tour_day_id" in d}
    return found


def _require_unpaid(row) -> None:
    # Operator days cannot carry income or payment marks today; never delete them if they do.
    from utils.constants import PAYMENT_UNPAID

    if row["income"] is not None or row["payment_status"] != PAYMENT_UNPAID:
        raise _domain().AssignmentValidationError(
            "A day with a payment mark or income cannot be cancelled.",
            details={"code": "day_has_payment", "dates": [row["start_date"]]},
        )


def _apply(
    conn,
    assignment: dict[str, Any],
    *,
    day_ids: list[str],
    whole: bool,
    event_id: str,
    cancelled_at: str,
    received_at: str,
) -> tuple[list[dict[str, str]], bool] | None:
    """Release calendar days of an accepted assignment. ``None``: nothing was left."""
    domain = _domain()
    assignment_id = assignment["assignment_id"]
    user = conn.execute(
        "SELECT user_id FROM users WHERE guide_os_id=?", (assignment["guide_os_id"],)
    ).fetchone()
    if user is None:
        raise _invalid("Unknown guide identity.")
    user_id = user["user_id"]
    if assignment["projection_mode"] != "explicit_days":
        if not whole:
            raise _invalid(
                "A period assignment can only be cancelled completely.",
                "whole_cancellation_only",
            )
        projection = assignment["projection_tour_id"]
        if projection is None:
            raise _invalid("Accepted assignment has no calendar projection.")
        row = conn.execute("SELECT * FROM tours WHERE id=?", (projection,)).fetchone()
        if row is None:
            raise _invalid("Accepted assignment has no calendar projection.")
        _require_unpaid(row)
        conn.execute(
            "UPDATE guide_operator_assignments SET projection_tour_id=NULL WHERE assignment_id=?",
            (assignment_id,),
        )
        domain._release_daily_row(conn, projection, user_id)
        days: list[dict[str, str]] = []
    else:
        links = domain._daily_links(conn, assignment_id)
        requested = set(day_ids)
        if not whole and not requested <= _version_day_ids(conn, assignment_id):
            raise _invalid("Cancelled days do not belong to this assignment.", "unknown_day")
        selected = [link for link in links if whole or link["tour_day_id"] in requested]
        if not whole and not selected:
            return None
        whole = whole or len(selected) == len(links)
        for link in selected:
            row = conn.execute(
                "SELECT * FROM tours WHERE id=?", (link["projection_tour_id"],)
            ).fetchone()
            if row is None or row["note"] != f"go_assignment:{assignment_id}":
                raise _invalid("Effective daily row is inconsistent.")
            _require_unpaid(row)
        for link in selected:
            conn.execute(
                "DELETE FROM guide_operator_daily_projections "
                "WHERE assignment_id=? AND tour_day_id=?",
                (assignment_id, link["tour_day_id"]),
            )
            domain._release_daily_row(conn, link["projection_tour_id"], user_id)
            if not whole:
                conn.execute(
                    "UPDATE guide_operator_remuneration_effective SET state='cancelled',"
                    "effective_version_number=NULL,updated_at=? "
                    "WHERE assignment_id=? AND tour_day_id=?",
                    (received_at, assignment_id, link["tour_day_id"]),
                )
        days = [
            {"tour_day_id": link["tour_day_id"], "date": link["calendar_date"]}
            for link in selected
        ]
    if whole:
        from services.guide_operator_remuneration_service import close_cancelled

        close_cancelled(conn, assignment_id, received_at)
        conn.execute(
            "UPDATE guide_operator_assignments SET status='cancelled',cancelled_at=?,"
            "cancellation_event_id=?,pending_critical_version_number=NULL,updated_at=? "
            "WHERE assignment_id=?",
            (cancelled_at, event_id, received_at, assignment_id),
        )
    else:
        left = [link["calendar_date"] for link in domain._daily_links(conn, assignment_id)]
        conn.execute(
            "UPDATE guide_operator_assignments SET start_date=?,end_date=?,updated_at=? "
            "WHERE assignment_id=?",
            (min(left), max(left), received_at, assignment_id),
        )
    return days, whole


def _prior(conn, event_id: str, payload_hash: str, assignment_id: str):
    row = conn.execute(
        "SELECT * FROM guide_operator_day_cancellations WHERE event_id=?", (event_id,)
    ).fetchone()
    if row is None:
        return None
    if row["payload_hash"] != payload_hash or row["assignment_id"] != assignment_id:
        raise _domain().AssignmentConflictError(
            "Cancellation event ID was already used with another payload."
        )
    return row


def _store(conn, assignment, *, event_id, actor, reason, whole, base_version, days,
           cancelled_at, payload_hash, applied) -> None:
    conn.execute(
        "INSERT INTO guide_operator_day_cancellations(event_id,assignment_id,guide_os_id,actor,"
        "reason,whole,base_version_number,days_json,cancelled_at,payload_hash,applied) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            event_id,
            assignment["assignment_id"],
            assignment["guide_os_id"],
            actor,
            reason,
            int(whole),
            base_version,
            json.dumps(days, sort_keys=True),
            cancelled_at,
            payload_hash,
            int(applied),
        ),
    )


def _result(assignment_id: str, status: str, whole: bool, days: list, replayed: bool):
    return {
        "assignment_id": assignment_id,
        "status": status,
        "whole": whole,
        "days": days,
        "replayed": replayed,
    }


def cancel_by_guide(
    guide_os_id: str,
    assignment_id: str,
    *,
    event_id: str,
    day_ids: list[str],
    whole: bool,
    reason: str,
) -> dict[str, Any]:
    """Apply the guide's decision immediately and queue it for Guide Operator."""
    domain = _domain()
    ensure_db_ready()
    identity = domain.validate_guide_os_id(guide_os_id)
    event_id = _uuid4(event_id, "decision event id")
    if UUID(event_id).version != 4:  # Guide Operator envelopes require UUIDv4.
        raise _invalid("Invalid decision event id.")
    if type(whole) is not bool:
        raise _invalid("Invalid cancellation request.")
    ids = _day_ids(day_ids)
    if not whole and not ids:
        raise _invalid("Select at least one day.", "no_days")
    reason = normalize_reason(reason)
    digest = domain._canonical_hash(
        {"assignment_id": assignment_id, "day_ids": ids, "whole": whole, "reason": reason}
    )

    def operation(conn):
        assignment = _assignment(conn, assignment_id, identity)
        prior = _prior(conn, event_id, digest, assignment_id)
        if prior is not None:
            return _result(
                assignment_id, assignment["status"], bool(prior["whole"]),
                json.loads(prior["days_json"]), True,
            )
        domain._assert_daily_event_available(conn, event_id)
        if assignment["status"] != "accepted":
            raise domain.AssignmentNotActionableError(
                "Only an accepted assignment can be cancelled."
            )
        if not whole and assignment["pending_critical_version_number"] is not None:
            raise _invalid(
                "Answer the pending change before cancelling single days.",
                "pending_critical_version",
            )
        if not whole:
            in_force = {l["tour_day_id"] for l in domain._daily_links(conn, assignment_id)}
            if in_force and not set(ids) <= in_force:
                raise _invalid("Selected days are not in force.", "day_not_in_force")
        base_version = int(assignment["active_version_number"])
        now = domain._utc_now()
        days, applied_whole = _apply(
            conn, assignment, day_ids=ids, whole=whole,
            event_id=event_id, cancelled_at=now, received_at=now,
        )
        _store(
            conn, assignment, event_id=event_id, actor="guide", reason=reason,
            whole=applied_whole, base_version=base_version, days=days,
            cancelled_at=now, payload_hash=digest, applied=True,
        )
        payload = {
            "assignment_id": assignment_id,
            "guide_os_id": identity,
            "base_version_number": base_version,
            "cancelled_day_ids": sorted(d["tour_day_id"] for d in days),
            "whole": applied_whole,
            "reason": reason,
            "actor": "guide",
            "cancelled_at": now,
        }
        conn.execute(
            "INSERT INTO guide_operator_outbox(event_id,event_type,aggregate_type,aggregate_id,"
            "guide_os_id,payload_json,created_at,attempt_count) "
            "VALUES (?,?,'guide_assignment',?,?,?,?,0)",
            (
                event_id,
                EVENT_ASSIGNMENT_DAYS_CANCELLED,
                assignment_id,
                identity,
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                now,
            ),
        )
        return _result(
            assignment_id, "cancelled" if applied_whole else "accepted",
            applied_whole, days, False,
        )

    return run_write_with_retry(operation)


def apply_operator_cancellation(
    *, event_id: str, assignment_id: str, payload: object
) -> dict[str, Any]:
    """Idempotently apply the operator's immediate cancellation and notify the guide."""
    domain = _domain()
    ensure_db_ready()
    event_id = _uuid4(event_id, "event_id")
    data = validate_operator_payload(payload, assignment_id=assignment_id)
    identity = domain.validate_guide_os_id(data["guide_os_id"])
    digest = domain._canonical_hash(data)

    def operation(conn):
        assignment = _assignment(conn, assignment_id, identity)
        prior = _prior(conn, event_id, digest, assignment_id)
        if prior is not None:
            return _result(
                assignment_id, assignment["status"], bool(prior["whole"]),
                json.loads(prior["days_json"]), True,
            )
        domain._assert_daily_event_available(conn, event_id)
        if assignment["status"] not in {"accepted", "cancelled"}:
            raise domain.AssignmentNotActionableError(
                "Only an accepted assignment can be cancelled."
            )
        latest = conn.execute(
            "SELECT MAX(version_number) AS n FROM guide_operator_assignment_versions "
            "WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()["n"]
        if latest is None or data["base_version_number"] > latest:
            raise domain.AssignmentConflictError("Cancellation refers to an unknown version.")
        now = domain._utc_now()
        applied = None
        if assignment["status"] == "accepted":
            applied = _apply(
                conn, assignment, day_ids=data["cancelled_day_ids"], whole=data["whole"],
                event_id=event_id, cancelled_at=data["cancelled_at"], received_at=now,
            )
        days, whole = applied if applied is not None else ([], data["whole"])
        _store(
            conn, assignment, event_id=event_id, actor="operator", reason=data["reason"],
            whole=whole, base_version=data["base_version_number"], days=days,
            cancelled_at=data["cancelled_at"], payload_hash=digest,
            applied=applied is not None,
        )
        if applied is not None:
            domain.insert_guide_operator_guide_notification(
                conn,
                source_event_id=event_id,
                guide_os_id=identity,
                notification_type="assignment_cancellation",
                company_name=assignment["company_name"],
                assignment_id=assignment_id,
                version_number=int(assignment["active_version_number"]),
                created_at=now,
            )
        status = "cancelled" if (applied is not None and whole) else assignment["status"]
        return _result(assignment_id, status, whole, days, False)

    return run_write_with_retry(operation)
