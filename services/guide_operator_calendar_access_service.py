"""GC-2A: guide-controlled calendar sharing for Guide Operator.

A guide opens whole calendar months, or the whole calendar from the current
month onwards, to one connected company. The company may then learn only which
days of those months are busy. Nothing else about an
entry (type, title, time, place, company, income, notes, partial status) ever
leaves this module.

Consent is bound to the confirmed ``connection_id`` it was granted under, so a
disconnect -> decline -> re-invite cycle (a new ``connection_id``) starts with
no months granted. Unknown guide, missing/unconfirmed connection and wrong
company are indistinguishable (``GuideOperatorDiscoveryNotFoundError``).
"""

from __future__ import annotations

import calendar
import re
from datetime import date, datetime, timezone
from typing import Any, Iterable

from database.db import ensure_db_ready, run_write_with_retry
from database.queries import (
    apply_guide_operator_calendar_grants,
    close_guide_operator_calendar_access,
    get_guide_operator_calendar_full_access_from_month,
    get_latest_confirmed_guide_operator_connection,
    get_tours_in_range,
    get_user_id_by_guide_os_id,
    list_active_guide_operator_calendar_grant_months,
    open_guide_operator_calendar_full_access,
)
from services.guide_operator_discovery_service import (
    GuideOperatorDiscoveryNotFoundError,
    GuideOperatorDiscoveryValidationError,
)
from utils.date_utils import today_tz
from utils.guide_os_identity import GuideOsIdentityError, validate_guide_os_id

MAX_MONTHS_PER_GRANT_CALL = 24
MAX_MASK_MONTHS = 12

_MONTH_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
_COMPANY_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_DATE_FMT = "%Y-%m-%d"


def _today() -> date:
    """Current business date (Asia/Tashkent); a seam for tests."""
    return today_tz()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_identity(guide_os_id: object) -> str:
    try:
        return validate_guide_os_id(guide_os_id)
    except GuideOsIdentityError as exc:
        raise GuideOperatorDiscoveryValidationError(
            "guide_os_id must be a canonical UUIDv4."
        ) from exc


def _validate_company_id(company_id: object) -> str:
    if not isinstance(company_id, str) or _COMPANY_ID_RE.fullmatch(company_id) is None:
        raise GuideOperatorDiscoveryValidationError("company_id is invalid.")
    return company_id


def parse_month(value: object, field: str = "month") -> str:
    """Strict canonical YYYY-MM (year 2000..2999)."""
    if not isinstance(value, str):
        raise GuideOperatorDiscoveryValidationError(f"{field} must be YYYY-MM.")
    match = _MONTH_RE.fullmatch(value)
    if match is None or not 2000 <= int(match.group(1)) <= 2999:
        raise GuideOperatorDiscoveryValidationError(f"{field} must be YYYY-MM.")
    return value


def _month_index(month: str) -> int:
    return int(month[:4]) * 12 + int(month[5:7]) - 1


def _month_from_index(index: int) -> str:
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def _month_span(from_month: str, to_month: str) -> list[str]:
    start, end = _month_index(from_month), _month_index(to_month)
    return [_month_from_index(i) for i in range(start, end + 1)]


def _current_month() -> str:
    today = _today()
    return f"{today.year:04d}-{today.month:02d}"


def current_calendar_month() -> str:
    """Current Asia/Tashkent month (YYYY-MM) for guide-facing clients."""
    return _current_month()


def _month_list(values: Iterable[object] | None, field: str) -> list[str]:
    if values is None:
        return []
    if isinstance(values, (str, bytes)):
        raise GuideOperatorDiscoveryValidationError(f"{field} must be a list.")
    try:
        items = list(values)
    except TypeError as exc:
        raise GuideOperatorDiscoveryValidationError(f"{field} must be a list.") from exc
    return sorted({parse_month(item, field) for item in items})


def require_confirmed_calendar_connection(
    guide_os_id: object, company_id: object
) -> dict[str, Any]:
    """Return the newest confirmed (guide, company) connection or fail closed.

    Raises ``GuideOperatorDiscoveryNotFoundError`` identically for an unknown
    guide, no connection, an unconfirmed connection and a different company.
    """
    identity = _validate_identity(guide_os_id)
    company = _validate_company_id(company_id)
    connection = get_latest_confirmed_guide_operator_connection(identity, company)
    if connection is None or get_user_id_by_guide_os_id(identity) is None:
        raise GuideOperatorDiscoveryNotFoundError("Connection was not found.")
    return connection


def set_calendar_grants(
    guide_os_id: object,
    company_id: object,
    grant_months: Iterable[object] | None = None,
    revoke_months: Iterable[object] | None = None,
    full_access: bool | None = None,
) -> dict[str, Any]:
    """Change what one company may see (used by GC-2B).

    Either grant and/or revoke whole months, or switch full access:
    ``True`` opens every month from the current one onwards, ``False`` closes
    everything, month grants included.

    Idempotent. Past months (before the current Asia/Tashkent month) cannot be
    granted; the current month can. Revoking an ungranted month is a no-op and
    revocation applies on the next read. A single month cannot be revoked while
    full access is open: that would look closed and stay visible.
    """
    identity = _validate_identity(guide_os_id)
    company = _validate_company_id(company_id)
    grants = _month_list(grant_months, "grant_months")
    revokes = _month_list(revoke_months, "revoke_months")
    if full_access is not None and (not isinstance(full_access, bool) or grants or revokes):
        raise GuideOperatorDiscoveryValidationError(
            "full_access must be a boolean sent without months."
        )
    if set(grants) & set(revokes):
        raise GuideOperatorDiscoveryValidationError(
            "A month cannot be granted and revoked in one call."
        )
    if len(grants) + len(revokes) > MAX_MONTHS_PER_GRANT_CALL:
        raise GuideOperatorDiscoveryValidationError(
            "Too many months in one call.", details={"code": "too_many_months"}
        )
    current = _current_month()
    if any(month < current for month in grants):
        raise GuideOperatorDiscoveryValidationError(
            "Past months cannot be granted.", details={"code": "past_month"}
        )

    ensure_db_ready()
    if get_user_id_by_guide_os_id(identity) is None:
        raise GuideOperatorDiscoveryNotFoundError("Connection was not found.")
    now = _utc_now()

    def operation(conn):
        connection = get_latest_confirmed_guide_operator_connection(
            identity, company, conn=conn
        )
        if connection is None:
            raise GuideOperatorDiscoveryNotFoundError("Connection was not found.")
        if full_access is True:
            open_guide_operator_calendar_full_access(
                conn,
                guide_os_id=identity,
                company_id=company,
                connection_id=connection["connection_id"],
                from_month=current,
                now=now,
            )
        elif full_access is False:
            close_guide_operator_calendar_access(
                conn, guide_os_id=identity, company_id=company, now=now
            )
        else:
            if revokes and get_guide_operator_calendar_full_access_from_month(
                identity, company, connection["connection_id"], conn=conn
            ):
                raise GuideOperatorDiscoveryValidationError(
                    "Full access is open.", details={"code": "full_access_open"}
                )
            apply_guide_operator_calendar_grants(
                conn,
                guide_os_id=identity,
                company_id=company,
                connection_id=connection["connection_id"],
                grant_months=grants,
                revoke_months=revokes,
                now=now,
            )
        return connection["connection_id"]

    connection_id = run_write_with_retry(operation)
    return {
        "guide_os_id": identity,
        "company_id": company,
        "granted_months": list_active_guide_operator_calendar_grant_months(
            identity, company, connection_id
        ),
        "full_access": get_guide_operator_calendar_full_access_from_month(
            identity, company, connection_id
        )
        is not None,
    }


def _busy_days_for_month(user_id: int, month: str) -> list[int]:
    year, month_number = int(month[:4]), int(month[5:7])
    last_day = calendar.monthrange(year, month_number)[1]
    first = f"{month}-01"
    last = f"{month}-{last_day:02d}"
    busy: set[int] = set()
    # Per-row ranges, not collapsed entries: a tour_group_id may hold separated
    # intervals ("5-7, 10-12") and the gap days between them are free.
    for row in get_tours_in_range(user_id, first, last):
        start, end = row.get("start_date"), row.get("end_date")
        if not isinstance(start, str) or not isinstance(end, str):
            continue
        # ISO dates compare lexicographically; clamp to this month so a row
        # crossing a month boundary marks the right days in each month.
        clamped_start, clamped_end = max(start, first), min(end, last)
        if clamped_start > clamped_end:
            continue
        for day in range(
            datetime.strptime(clamped_start, _DATE_FMT).day,
            datetime.strptime(clamped_end, _DATE_FMT).day + 1,
        ):
            busy.add(day)
    return sorted(busy)


def calendar_mask_for_operator(
    guide_os_id: object,
    company_id: object,
    from_month: object,
    to_month: object,
) -> dict[str, Any]:
    """Busy-day mask per month: days only for months the guide opened."""
    identity = _validate_identity(guide_os_id)
    company = _validate_company_id(company_id)
    start = parse_month(from_month, "from_month")
    end = parse_month(to_month, "to_month")
    if start > end:
        raise GuideOperatorDiscoveryValidationError(
            "from_month must not be after to_month."
        )
    months = _month_span(start, end)
    if len(months) > MAX_MASK_MONTHS:
        raise GuideOperatorDiscoveryValidationError(
            "Month range exceeds the maximum allowed length.",
            details={"code": "range_too_large"},
        )

    connection = require_confirmed_calendar_connection(identity, company)
    user_id = get_user_id_by_guide_os_id(identity)
    granted = set(
        list_active_guide_operator_calendar_grant_months(
            identity,
            company,
            connection["connection_id"],
            from_month=start,
            to_month=end,
        )
    )
    full_from = get_guide_operator_calendar_full_access_from_month(
        identity, company, connection["connection_id"]
    )
    result_months: list[dict[str, Any]] = []
    for month in months:
        opened = month in granted or (full_from is not None and month >= full_from)
        if opened and user_id is not None:
            result_months.append(
                {
                    "month": month,
                    "access": "granted",
                    "busyDays": _busy_days_for_month(user_id, month),
                }
            )
        else:
            result_months.append({"month": month, "access": "not_granted"})
    return {
        "guide_os_id": identity,
        "company_id": company,
        "months": result_months,
    }
