"""Guide Exchange phase 1 on Guide OS (EX-2): recipient view, free rule, responses, lapse.

Contract: Guide Operator ``docs/architecture/GUIDE_EXCHANGE_CONTRACT_v1.md`` (sections 1.2,
2.3, 3, 4.2, 5, 8). Guide Operator is authoritative for the request state; Guide OS owns the
guide's own response state. Every state change and its outbox row are written in one
transaction. Nothing sent back to Guide Operator reveals whether a guide was free, saw a
request or got a notification; the only busy signal is the lapse of an existing response.
This module never sends Telegram messages: notifications are durable rows for the worker.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

from database.db import ensure_db_ready, get_db_connection, run_write_with_retry
from database.queries import get_latest_confirmed_guide_operator_connection
from services.guide_operator_assignment_service import _calendar_conflicts, _canonical_hash
from services.guide_operator_notification_outbox import insert_guide_operator_guide_notification
from utils.guide_os_identity import GuideOsIdentityError, validate_guide_os_id

FLAG = "GUIDE_OS_GUIDE_EXCHANGE_V1_ENABLED"

EVENT_PUBLISHED = "guide_request.published.v1"
EVENT_STATE_CHANGED = "guide_request.state_changed.v1"
EVENT_RESPONSE = "guide_request.response.v1"
AGGREGATE_RECIPIENT = "guide_request_recipient"

MAX_USD = 9_007_199_254_740_991
MAX_DAYS = 31
MAX_CUSTOM_CITIES = 10
MAX_COMMENT = 500
MAX_DESCRIPTION = 1000
MAX_LABEL = 80
MAX_ID = 128
CLOSED_VISIBLE_DAYS = 30
LIST_LIMIT = 50
CANDIDATE_LIMIT = 200
SWEEP_LIMIT = 50
SWEEP_INTERVAL_SECONDS = 300

CITY_CODES = (
    "tashkent", "samarkand", "bukhara", "khiva", "shakhrisabz",
    "nukus", "fergana", "kokand", "termez",
)
ROLES = ("main_guide", "accompanying_guide", "local_guide", "meet_and_greet", "other")
STATES = ("open", "guide_selected", "you_selected", "closed")
CLOSE_REASONS = ("filled", "cancelled", "removed", "offer_declined", "offer_withdrawn")
LIVE_STATES = frozenset({"open", "guide_selected", "you_selected"})
LAPSABLE_STATES = frozenset({"open", "guide_selected"})
KINDS = ("accept_rate", "counter")

PUBLISHED_KEYS = frozenset({
    "recipient_id", "request_id", "guide_os_id", "company_id", "company_name",
    "guide_connection_id", "role", "role_other_label", "days", "total_usd", "city_codes",
    "custom_cities", "language", "group_size", "description", "response_deadline",
    "state_seq", "published_at",
})
STATE_CHANGED_KEYS = frozenset({
    "recipient_id", "request_id", "guide_os_id", "state", "close_reason", "assignment_id",
    "state_seq", "changed_at",
})
RESPONSE_KEYS = frozenset({
    "recipient_id", "request_id", "guide_os_id", "response_id", "response_seq", "action",
    "kind", "total_usd", "comment", "occurred_at",
})
DAY_KEYS = frozenset({"date", "amount_usd"})


class GuideExchangeError(Exception):
    code = "validation_error"

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class GuideExchangeValidationError(GuideExchangeError):
    code = "validation_error"


class GuideExchangeNotFoundError(GuideExchangeError):
    """Unknown, foreign or invisible row; one answer for every cause."""

    code = "not_found"


class GuideExchangeConflictError(GuideExchangeError):
    """Event or decision id reused with another body."""

    code = "idempotency_conflict"


class GuideExchangeUnavailableError(GuideExchangeError):
    """Retryable: ``state_changed`` arrived before ``published``."""

    code = "integration_unavailable"


class GuideExchangeNotAvailableError(GuideExchangeError):
    """The guide cannot respond now (state, deadline or calendar)."""

    code = "request_not_available"


class GuideExchangeNotActionableError(GuideExchangeError):
    code = "not_actionable"


def guide_exchange_enabled() -> bool:
    return os.environ.get(FLAG, "").strip().lower() in {"1", "true", "yes", "on"}


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _aware(raw: object) -> datetime:
    if not isinstance(raw, str):
        raise GuideExchangeValidationError("Invalid timestamp.")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise GuideExchangeValidationError("Invalid timestamp.") from None
    if parsed.tzinfo is None:
        raise GuideExchangeValidationError("Invalid timestamp.")
    return parsed


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_ID or value != value.strip():
        raise GuideExchangeValidationError("Invalid identifier.")
    return value


def _optional_text(value: object, limit: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise GuideExchangeValidationError("Invalid text field.")
    return value


def _whole_usd(value: object, *, minimum: int) -> int:
    if type(value) is not int or not minimum <= value <= MAX_USD:
        raise GuideExchangeValidationError("Invalid amount.")
    return value


def _guide(value: object) -> str:
    try:
        return validate_guide_os_id(value)
    except GuideOsIdentityError:
        raise GuideExchangeValidationError("Invalid guide identity.") from None


def validate_published_payload(payload: object, *, recipient_id: str) -> dict[str, Any]:
    """Strict ``guide_request.published.v1`` payload (contract 3.1)."""
    if not isinstance(payload, dict) or set(payload) != PUBLISHED_KEYS:
        raise GuideExchangeValidationError("Invalid published payload.")
    if payload["recipient_id"] != recipient_id:
        raise GuideExchangeValidationError("Path and payload recipient differ.")
    for field in ("recipient_id", "request_id", "company_id", "guide_connection_id"):
        _identifier(payload[field])
    _guide(payload["guide_os_id"])
    company = payload["company_name"]
    if not isinstance(company, str) or not company.strip() or len(company) > 200:
        raise GuideExchangeValidationError("Invalid company name.")
    days = payload["days"]
    if not isinstance(days, list) or not 1 <= len(days) <= MAX_DAYS:
        raise GuideExchangeValidationError("Invalid days.")
    dates: list[str] = []
    for day in days:
        if not isinstance(day, dict) or set(day) != DAY_KEYS:
            raise GuideExchangeValidationError("Invalid day.")
        _whole_usd(day["amount_usd"], minimum=0)
        try:
            parsed = datetime.strptime(day["date"], "%Y-%m-%d").date().isoformat()
        except (TypeError, ValueError):
            raise GuideExchangeValidationError("Invalid day date.") from None
        if parsed != day["date"]:
            raise GuideExchangeValidationError("Invalid day date.")
        dates.append(parsed)
    if dates != sorted(set(dates)):
        raise GuideExchangeValidationError("Days must be sorted and unique.")
    total = _whole_usd(payload["total_usd"], minimum=1)
    if total != sum(day["amount_usd"] for day in days):
        raise GuideExchangeValidationError("Total does not match the days.")
    if payload["role"] not in ROLES:
        raise GuideExchangeValidationError("Invalid role.")
    label = payload["role_other_label"]
    if payload["role"] == "other":
        if not isinstance(label, str) or label != label.strip() or not 1 <= len(label) <= MAX_LABEL:
            raise GuideExchangeValidationError("Invalid role label.")
    elif label is not None:
        raise GuideExchangeValidationError("Role label only with role other.")
    codes, custom = payload["city_codes"], payload["custom_cities"]
    if (
        not isinstance(codes, list)
        or len(set(codes)) != len(codes)
        or any(code not in CITY_CODES for code in codes)
    ):
        raise GuideExchangeValidationError("Invalid city codes.")
    if (
        not isinstance(custom, list)
        or len(custom) > MAX_CUSTOM_CITIES
        or len(set(custom)) != len(custom)
        or any(
            not isinstance(city, str) or city != city.strip() or not 1 <= len(city) <= MAX_LABEL
            for city in custom
        )
    ):
        raise GuideExchangeValidationError("Invalid custom cities.")
    if not codes and not custom:
        raise GuideExchangeValidationError("At least one city is required.")
    _optional_text(payload["language"], MAX_LABEL)
    _optional_text(payload["description"], MAX_DESCRIPTION)
    size = payload["group_size"]
    if size is not None and (type(size) is not int or not 1 <= size <= 10_000):
        raise GuideExchangeValidationError("Invalid group size.")
    if payload["state_seq"] != 1 or type(payload["state_seq"]) is not int:
        raise GuideExchangeValidationError("Published state_seq must be 1.")
    _aware(payload["response_deadline"])
    _aware(payload["published_at"])
    return payload


def validate_state_changed_payload(payload: object, *, recipient_id: str) -> dict[str, Any]:
    """Strict ``guide_request.state_changed.v1`` payload (contract 3.1)."""
    if not isinstance(payload, dict) or set(payload) != STATE_CHANGED_KEYS:
        raise GuideExchangeValidationError("Invalid state payload.")
    if payload["recipient_id"] != recipient_id:
        raise GuideExchangeValidationError("Path and payload recipient differ.")
    _identifier(payload["recipient_id"])
    _identifier(payload["request_id"])
    _guide(payload["guide_os_id"])
    state, reason, assignment = payload["state"], payload["close_reason"], payload["assignment_id"]
    if state not in STATES:
        raise GuideExchangeValidationError("Invalid state.")
    if (state == "closed") != (reason is not None) or (
        reason is not None and reason not in CLOSE_REASONS
    ):
        raise GuideExchangeValidationError("Invalid close reason.")
    if (state == "you_selected") != (assignment is not None):
        raise GuideExchangeValidationError("Invalid assignment id.")
    if assignment is not None:
        _identifier(assignment)
    seq = payload["state_seq"]
    if type(seq) is not int or not 2 <= seq <= 2_147_483_647:
        raise GuideExchangeValidationError("Invalid state_seq.")
    _aware(payload["changed_at"])
    return payload


# --- free rule (contract 5) -------------------------------------------------------------


def guide_free_on_dates(user_id: int, dates: list[str], conn: Any = None) -> bool:
    """True only when no requested day has a calendar conflict.

    Uses the acceptance check itself (``_calendar_conflicts`` -> ``get_conflicting_dates``)
    one day at a time, so non-contiguous request days never count the gaps between them.
    ``conn`` is accepted for the contract signature; the conflict reader opens its own
    read connection, like the acceptance path does.
    """
    del conn
    return not any(_calendar_conflicts(user_id, day, day) for day in dates)


def _user_id(conn, guide_os_id: str) -> int | None:
    row = conn.execute(
        "SELECT user_id FROM users WHERE guide_os_id=?", (guide_os_id,)
    ).fetchone()
    return int(row["user_id"]) if row is not None else None


def _dates(row) -> list[str]:
    return [day["date"] for day in json.loads(row["days_json"])]


def _connection_confirmed(conn, row) -> bool:
    latest = get_latest_confirmed_guide_operator_connection(
        row["guide_os_id"], row["company_id"], conn=conn
    )
    return latest is not None and latest["connection_id"] == row["connection_id"]


def _deadline_open(row, now: datetime) -> bool:
    return _aware(row["response_deadline"]) > now


def _visible(conn, row, user_id: int | None, now: datetime) -> bool:
    """Contract 2.3 visibility; computed on every read, never stored or reported."""
    if user_id is None or not _connection_confirmed(conn, row):
        return False
    responded = row["my_response_state"] != "none"
    if row["state"] == "closed":
        cutoff = now - timedelta(days=CLOSED_VISIBLE_DAYS)
        return responded and _aware(row["updated_at"]) >= cutoff
    if row["state"] not in LIVE_STATES:
        return False
    if responded:
        return True
    return _deadline_open(row, now) and guide_free_on_dates(user_id, _dates(row))


# --- intake (Guide Operator -> Guide OS) -------------------------------------------------


def _prior_inbox(conn, event_id: str, digest: str, recipient_id: str):
    row = conn.execute(
        "SELECT * FROM guide_exchange_inbox WHERE event_id=?", (event_id,)
    ).fetchone()
    if row is None:
        return None
    if row["payload_hash"] != digest or row["recipient_id"] != recipient_id:
        raise GuideExchangeConflictError("Event id was already used with another payload.")
    return row


def _store_inbox(conn, event_id, event_type, recipient_id, digest, result, now) -> None:
    conn.execute(
        "INSERT INTO guide_exchange_inbox(event_id,event_type,recipient_id,payload_hash,"
        "result,received_at) VALUES (?,?,?,?,?,?)",
        (event_id, event_type, recipient_id, digest, result, now),
    )


def _event_id(value: object) -> str:
    try:
        parsed = UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        raise GuideExchangeValidationError("Invalid event id.") from None
    if parsed.version != 4 or str(parsed) != value:
        raise GuideExchangeValidationError("Invalid event id.")
    return str(parsed)


def receive_published(*, event_id: str, recipient_id: str, payload: object) -> dict[str, Any]:
    """Store the recipient row; notify only a free guide before the deadline.

    The result is identical for free and busy guides (contract 3.3 last line).
    """
    ensure_db_ready()
    event_id = _event_id(event_id)
    data = validate_published_payload(payload, recipient_id=recipient_id)
    identity = _guide(data["guide_os_id"])
    digest = _canonical_hash({"event_type": EVENT_PUBLISHED, "payload": data})

    def operation(conn):
        if _prior_inbox(conn, event_id, digest, recipient_id) is not None:
            return {"replayed": True}
        latest = get_latest_confirmed_guide_operator_connection(
            identity, data["company_id"], conn=conn
        )
        user_id = _user_id(conn, identity)
        if (
            latest is None
            or latest["connection_id"] != data["guide_connection_id"]
            or user_id is None
        ):
            raise GuideExchangeNotFoundError("Recipient was not found.")
        existing = conn.execute(
            "SELECT * FROM guide_exchange_requests WHERE recipient_id=?", (recipient_id,)
        ).fetchone()
        now = _now()
        stamp = _iso(now)
        if existing is not None:
            if existing["guide_os_id"] != identity or existing["request_id"] != data["request_id"]:
                raise GuideExchangeNotFoundError("Recipient was not found.")
            _store_inbox(conn, event_id, EVENT_PUBLISHED, recipient_id, digest, "stale", stamp)
            return {"replayed": False}
        days = data["days"]
        dates = [day["date"] for day in days]
        total = data["total_usd"]
        notify = _aware(data["response_deadline"]) > now and guide_free_on_dates(user_id, dates)
        conn.execute(
            "INSERT INTO guide_exchange_requests(recipient_id,request_id,guide_os_id,company_id,"
            "company_name,connection_id,days_json,start_date,end_date,day_count,total_usd,"
            "average_usd_cents,city_codes_json,custom_cities_json,role,role_other_label,"
            "language,group_size,description,response_deadline,published_at,state,"
            "close_reason,state_seq,assignment_id,my_response_state,response_seq,notified_at,"
            "created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,"
            "'open',NULL,1,NULL,'none',0,?,?,?)",
            (
                recipient_id, data["request_id"], identity, data["company_id"],
                data["company_name"], data["guide_connection_id"],
                json.dumps(days, ensure_ascii=False, sort_keys=True), dates[0], dates[-1],
                len(days), total, round(total * 100 / len(days)),
                json.dumps(data["city_codes"]),
                json.dumps(data["custom_cities"], ensure_ascii=False), data["role"],
                data["role_other_label"], data["language"], data["group_size"],
                data["description"], data["response_deadline"], data["published_at"],
                stamp if notify else None, stamp, stamp,
            ),
        )
        if notify:
            insert_guide_operator_guide_notification(
                conn,
                source_event_id=event_id,
                guide_os_id=identity,
                notification_type="guide_request_received",
                company_name=data["company_name"],
                created_at=stamp,
                guide_request_recipient_id=recipient_id,
            )
        _store_inbox(conn, event_id, EVENT_PUBLISHED, recipient_id, digest, "applied", stamp)
        return {"replayed": False}

    return run_write_with_retry(operation)


def receive_state_changed(
    *, event_id: str, recipient_id: str, payload: object
) -> dict[str, Any]:
    """Apply a strictly newer Operator state; ``closed`` never regresses."""
    ensure_db_ready()
    event_id = _event_id(event_id)
    data = validate_state_changed_payload(payload, recipient_id=recipient_id)
    identity = _guide(data["guide_os_id"])
    digest = _canonical_hash({"event_type": EVENT_STATE_CHANGED, "payload": data})

    def operation(conn):
        if _prior_inbox(conn, event_id, digest, recipient_id) is not None:
            return {"replayed": True}
        row = conn.execute(
            "SELECT * FROM guide_exchange_requests WHERE recipient_id=?", (recipient_id,)
        ).fetchone()
        if row is None:
            # Out of order: published is still on its way; the sender retries.
            raise GuideExchangeUnavailableError("Recipient is not known yet.")
        if row["guide_os_id"] != identity or row["request_id"] != data["request_id"]:
            raise GuideExchangeNotFoundError("Recipient was not found.")
        stamp = _iso(_now())
        if row["state"] == "closed" or data["state_seq"] <= row["state_seq"]:
            _store_inbox(
                conn, event_id, EVENT_STATE_CHANGED, recipient_id, digest, "stale", stamp
            )
            return {"replayed": False}
        state = data["state"]
        assignment_id = data["assignment_id"]
        if state == "closed" and row["state"] == "you_selected":
            # The closing event carries no assignment id; keep it so the chosen guide
            # stays distinguishable from the guides who were not chosen.
            assignment_id = row["assignment_id"]
        conn.execute(
            "UPDATE guide_exchange_requests SET state=?,close_reason=?,assignment_id=?,"
            "state_seq=?,updated_at=? WHERE recipient_id=?",
            (state, data["close_reason"], assignment_id, data["state_seq"], stamp,
             recipient_id),
        )
        tells_responder = state == "guide_selected" or (
            state == "closed" and data["close_reason"] == "cancelled"
        )
        if (
            tells_responder
            and row["state"] != state
            and row["my_response_state"] != "none"
            and guide_exchange_enabled()
        ):
            insert_guide_operator_guide_notification(
                conn,
                source_event_id=event_id,
                guide_os_id=identity,
                notification_type="guide_request_closed",
                company_name=row["company_name"],
                created_at=stamp,
                guide_request_recipient_id=recipient_id,
            )
        _store_inbox(conn, event_id, EVENT_STATE_CHANGED, recipient_id, digest, "applied", stamp)
        return {"replayed": False}

    return run_write_with_retry(operation)


# --- guide actions (Mini App) ------------------------------------------------------------


@dataclass(frozen=True)
class ResponseResult:
    view: dict[str, Any]
    replayed: bool


def _decision_id(value: object) -> str:
    try:
        return _event_id(value)
    except GuideExchangeValidationError:
        raise GuideExchangeValidationError("Invalid decision event id.") from None


def _own_row(conn, guide_os_id: str, recipient_id: str):
    row = conn.execute(
        "SELECT * FROM guide_exchange_requests WHERE recipient_id=? AND guide_os_id=?",
        (recipient_id, guide_os_id),
    ).fetchone()
    if row is None:
        raise GuideExchangeNotFoundError("Request was not found.")
    return row


def _emit(conn, row, *, action: str, kind=None, total=None, comment=None,
          decision_event_id: str | None = None, now: datetime) -> None:
    """One response row, one outbox row, one row update: all in the caller's transaction."""
    seq = int(row["response_seq"]) + 1
    response_id, outbox_event_id = str(uuid4()), str(uuid4())
    stamp = _iso(now)
    payload = {
        "recipient_id": row["recipient_id"],
        "request_id": row["request_id"],
        "guide_os_id": row["guide_os_id"],
        "response_id": response_id,
        "response_seq": seq,
        "action": action,
        "kind": kind,
        "total_usd": total,
        "comment": comment,
        "occurred_at": stamp,
    }
    conn.execute(
        "INSERT INTO guide_exchange_responses(response_id,recipient_id,response_seq,action,kind,"
        "total_usd,comment,decision_event_id,outbox_event_id,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (response_id, row["recipient_id"], seq, action, kind, total, comment,
         decision_event_id, outbox_event_id, stamp),
    )
    conn.execute(
        "INSERT INTO guide_operator_outbox(event_id,event_type,aggregate_type,aggregate_id,"
        "guide_os_id,payload_json,created_at,attempt_count) VALUES (?,?,?,?,?,?,?,0)",
        (outbox_event_id, EVENT_RESPONSE, AGGREGATE_RECIPIENT, row["recipient_id"],
         row["guide_os_id"], json.dumps(payload, ensure_ascii=False, sort_keys=True), stamp),
    )
    state = {"respond": "active", "withdraw": "withdrawn", "lapse": "lapsed"}[action]
    conn.execute(
        "UPDATE guide_exchange_requests SET my_response_state=?,response_seq=?,updated_at=? "
        "WHERE recipient_id=?",
        (state, seq, stamp, row["recipient_id"]),
    )


def _prior_decision(conn, decision_event_id: str):
    return conn.execute(
        "SELECT * FROM guide_exchange_responses WHERE decision_event_id=?",
        (decision_event_id,),
    ).fetchone()


def _normalize_comment(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise GuideExchangeValidationError("Invalid comment.", "invalid_comment")
    text = value.strip()
    if len(text) > MAX_COMMENT:
        raise GuideExchangeValidationError("Comment is too long.", "invalid_comment")
    return text or None


def respond(
    guide_os_id: str,
    recipient_id: str,
    *,
    decision_event_id: object,
    kind: object,
    total_usd: object,
    comment: object,
) -> ResponseResult:
    """Accept the rate or counter with a total for the whole period (contract 2.3, 3.2)."""
    ensure_db_ready()
    identity = _guide(guide_os_id)
    decision = _decision_id(decision_event_id)
    if kind not in KINDS:
        raise GuideExchangeValidationError("Invalid response kind.", "invalid_kind")
    try:
        total = _whole_usd(total_usd, minimum=1)
    except GuideExchangeValidationError:
        raise GuideExchangeValidationError("Invalid total.", "invalid_total") from None
    text = _normalize_comment(comment)

    def operation(conn):
        row = _own_row(conn, identity, recipient_id)
        prior = _prior_decision(conn, decision)
        if prior is not None:
            if (
                prior["recipient_id"] != recipient_id
                or prior["action"] != "respond"
                or prior["kind"] != kind
                or prior["total_usd"] != total
                or prior["comment"] != text
            ):
                raise GuideExchangeConflictError("Decision id was already used.")
            return row, True
        now = _now()
        user_id = _user_id(conn, identity)
        if user_id is None or not _connection_confirmed(conn, row):
            raise GuideExchangeNotFoundError("Request was not found.")
        if row["my_response_state"] == "active":
            raise GuideExchangeNotActionableError("A response is already active.", "response_exists")
        if (
            row["state"] != "open"
            or not _deadline_open(row, now)
            or not guide_free_on_dates(user_id, _dates(row))
        ):
            raise GuideExchangeNotAvailableError("The request is not available.")
        if kind == "accept_rate" and total != row["total_usd"]:
            raise GuideExchangeValidationError("Accepted total must equal the rate.", "invalid_total")
        if kind == "counter" and total == row["total_usd"]:
            raise GuideExchangeValidationError("A counter must differ from the rate.", "invalid_total")
        _emit(conn, row, action="respond", kind=kind, total=total, comment=text,
              decision_event_id=decision, now=now)
        return _own_row(conn, identity, recipient_id), False

    row, replayed = run_write_with_retry(operation)
    return ResponseResult(view=_view_for(row), replayed=replayed)


def withdraw(guide_os_id: str, recipient_id: str, *, decision_event_id: object) -> ResponseResult:
    """Withdraw the guide's active response while the request is open or another was chosen."""
    ensure_db_ready()
    identity = _guide(guide_os_id)
    decision = _decision_id(decision_event_id)

    def operation(conn):
        row = _own_row(conn, identity, recipient_id)
        prior = _prior_decision(conn, decision)
        if prior is not None:
            if prior["recipient_id"] != recipient_id or prior["action"] != "withdraw":
                raise GuideExchangeConflictError("Decision id was already used.")
            return row, True
        if not _connection_confirmed(conn, row):
            raise GuideExchangeNotFoundError("Request was not found.")
        if row["my_response_state"] != "active" or row["state"] not in LAPSABLE_STATES:
            raise GuideExchangeNotActionableError("Nothing to withdraw.")
        _emit(conn, row, action="withdraw", decision_event_id=decision, now=_now())
        return _own_row(conn, identity, recipient_id), False

    row, replayed = run_write_with_retry(operation)
    return ResponseResult(view=_view_for(row), replayed=replayed)


def _lapse_if_busy(recipient_id: str) -> bool:
    """Re-check under the write lock and emit exactly one lapse when the guide is busy."""

    def operation(conn):
        row = conn.execute(
            "SELECT * FROM guide_exchange_requests WHERE recipient_id=?", (recipient_id,)
        ).fetchone()
        if (
            row is None
            or row["my_response_state"] != "active"
            or row["state"] not in LAPSABLE_STATES
        ):
            return False
        user_id = _user_id(conn, row["guide_os_id"])
        if user_id is None or guide_free_on_dates(user_id, _dates(row)):
            return False
        _emit(conn, row, action="lapse", now=_now())
        return True

    return run_write_with_retry(operation)


def sweep_lapsed_responses(limit: int = SWEEP_LIMIT) -> int:
    """Bounded B7 sweep: lapse active answers of guides who are no longer free."""
    if not guide_exchange_enabled():
        return 0
    ensure_db_ready()
    with get_db_connection() as conn:
        candidates = [
            row["recipient_id"]
            for row in conn.execute(
                "SELECT recipient_id FROM guide_exchange_requests "
                "WHERE my_response_state='active' AND state IN ('open','guide_selected') "
                "ORDER BY updated_at, recipient_id LIMIT ?",
                (limit,),
            )
        ]
    return sum(1 for recipient_id in candidates if _lapse_if_busy(recipient_id))


# --- reads (Mini App) --------------------------------------------------------------------


def _average(total: int, count: int) -> float:
    return round(total / count, 2)


def _my_response(conn, row) -> dict[str, Any]:
    state = row["my_response_state"]
    empty = {"state": state, "kind": None, "totalUsd": None, "averageUsd": None,
             "comment": None, "at": None}
    if state == "none":
        return empty
    last = conn.execute(
        "SELECT created_at FROM guide_exchange_responses WHERE recipient_id=? "
        "ORDER BY response_seq DESC LIMIT 1",
        (row["recipient_id"],),
    ).fetchone()
    answer = conn.execute(
        "SELECT kind,total_usd,comment FROM guide_exchange_responses "
        "WHERE recipient_id=? AND action='respond' ORDER BY response_seq DESC LIMIT 1",
        (row["recipient_id"],),
    ).fetchone()
    if answer is not None:
        empty.update(
            kind=answer["kind"],
            totalUsd=answer["total_usd"],
            averageUsd=_average(answer["total_usd"], int(row["day_count"])),
            comment=answer["comment"],
        )
    empty["at"] = last["created_at"] if last is not None else None
    return empty


def _view(conn, row) -> dict[str, Any]:
    days = json.loads(row["days_json"])
    return {
        "recipientId": row["recipient_id"],
        "companyName": row["company_name"],
        "role": row["role"],
        "roleOtherLabel": row["role_other_label"],
        "days": [{"date": day["date"], "amountUsd": day["amount_usd"]} for day in days],
        "totalUsd": row["total_usd"],
        "averageUsd": round(int(row["average_usd_cents"]) / 100, 2),
        "dayCount": row["day_count"],
        "cityCodes": json.loads(row["city_codes_json"]),
        "customCities": json.loads(row["custom_cities_json"]),
        "language": row["language"],
        "groupSize": row["group_size"],
        "description": row["description"],
        "responseDeadline": row["response_deadline"],
        "state": row["state"],
        "closeReason": row["close_reason"],
        "assignmentId": row["assignment_id"],
        "myResponse": _my_response(conn, row),
    }


def _view_for(row) -> dict[str, Any]:
    with get_db_connection() as conn:
        return _view(conn, row)


def _lazy_lapse(conn, row, user_id: int) -> bool:
    return (
        row["my_response_state"] == "active"
        and row["state"] in LAPSABLE_STATES
        and not guide_free_on_dates(user_id, _dates(row))
    )


def list_requests(guide_os_id: str) -> list[dict[str, Any]]:
    """Visible rows of the session guide, newest first, bounded."""
    ensure_db_ready()
    identity = _guide(guide_os_id)
    now = _now()
    cutoff = _iso(now - timedelta(days=CLOSED_VISIBLE_DAYS))
    with get_db_connection() as conn:
        user_id = _user_id(conn, identity)
        if user_id is None:
            return []
        rows = conn.execute(
            "SELECT * FROM guide_exchange_requests WHERE guide_os_id=? AND (state!='closed' "
            "OR (my_response_state!='none' AND updated_at>=?)) "
            "ORDER BY published_at DESC, recipient_id LIMIT ?",
            (identity, cutoff, CANDIDATE_LIMIT),
        ).fetchall()
        lapsing = [row["recipient_id"] for row in rows if _lazy_lapse(conn, row, user_id)]
    for recipient_id in lapsing:
        _lapse_if_busy(recipient_id)
    result: list[dict[str, Any]] = []
    with get_db_connection() as conn:
        for recipient_id in [row["recipient_id"] for row in rows]:
            row = conn.execute(
                "SELECT * FROM guide_exchange_requests WHERE recipient_id=?", (recipient_id,)
            ).fetchone()
            if row is not None and _visible(conn, row, user_id, now):
                result.append(_view(conn, row))
                if len(result) >= LIST_LIMIT:
                    break
    return result


def get_request(guide_os_id: str, recipient_id: str) -> dict[str, Any]:
    """One visible row; unknown, foreign and invisible rows raise the same not-found."""
    ensure_db_ready()
    identity = _guide(guide_os_id)
    now = _now()
    with get_db_connection() as conn:
        row = _own_row(conn, identity, recipient_id)
        user_id = _user_id(conn, identity)
        lapse = user_id is not None and _lazy_lapse(conn, row, user_id)
    if lapse:
        _lapse_if_busy(recipient_id)
    with get_db_connection() as conn:
        row = _own_row(conn, identity, recipient_id)
        if not _visible(conn, row, user_id, now):
            raise GuideExchangeNotFoundError("Request was not found.")
        return _view(conn, row)


# --- notifications (read by the delivery worker) ----------------------------------------


def notification_request(guide_os_id: str, recipient_id: str) -> dict[str, Any] | None:
    """Recipient row of the notification's own guide, for message text."""
    ensure_db_ready()
    with get_db_connection() as conn:
        row = conn.execute(
            "SELECT * FROM guide_exchange_requests WHERE recipient_id=? AND guide_os_id=?",
            (recipient_id, guide_os_id),
        ).fetchone()
    return dict(row) if row is not None else None
