"""Mini App API for guide-controlled calendar access (GC-2B).

The guide chooses, per confirmed company connection, whether that company may
see which days are busy: month by month, or the whole calendar at once. Identity comes only from the
validated session; the client addresses a company by the CONNECTION ID that
belongs to the session guide. Grants are applied exclusively through the
GC-2A ``set_calendar_grants`` service.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from aiohttp import web

from database.queries import (
    get_guide_operator_calendar_full_access_from_month,
    get_latest_confirmed_guide_operator_connection,
    list_active_guide_operator_calendar_grant_months,
    list_guide_operator_connections_for_guide,
)
from services.guide_operator_calendar_access_service import (
    MAX_MASK_MONTHS,
    current_calendar_month,
    set_calendar_grants,
)
from services.guide_operator_discovery_service import (
    GuideOperatorDiscoveryNotFoundError,
    GuideOperatorDiscoveryValidationError,
)
from web_api.auth import read_json_body
from web_api.errors import error_response, success_response
from web_api.routes.guide_operator_connections import _session_guide_os_id

logger = logging.getLogger("guide_os.guide_operator_calendar_access")

_CONNECTION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_MONTH_KEYS = frozenset({"grantMonths", "revokeMonths"})

_MSG_NOT_FOUND = "Подключение не найдено."
_MSG_VALIDATION = "Некорректные данные запроса."
_MSG_PAST_MONTH = "Нельзя открыть прошедший месяц."
_MSG_TOO_MANY = "Слишком много месяцев в одном запросе."
_MSG_FULL_OPEN = "Открыт весь календарь. Сначала закройте доступ."
_MSG_MONTH = "Месяц должен быть в формате ГГГГ-ММ, без повторов и пересечений."


def _no_store(response: web.Response) -> web.Response:
    response.headers["Cache-Control"] = "no-store"
    return response


def _confirmed_connection_of_guide(
    guide_os_id: str, connection_id: str
) -> dict[str, Any] | None:
    """The guide's own confirmed connection that is the current one for its company."""
    for row in list_guide_operator_connections_for_guide(guide_os_id):
        if row["connection_id"] != connection_id:
            continue
        if row["status"] != "confirmed":
            return None
        latest = get_latest_confirmed_guide_operator_connection(
            guide_os_id, row["company_id"]
        )
        if latest is None or latest["connection_id"] != connection_id:
            return None
        return row
    return None


def _validation_message(exc: GuideOperatorDiscoveryValidationError) -> str:
    code = exc.details.get("code") if isinstance(exc.details, dict) else None
    if code == "past_month":
        return _MSG_PAST_MONTH
    if code == "too_many_months":
        return _MSG_TOO_MANY
    if code == "full_access_open":
        return _MSG_FULL_OPEN
    return _MSG_MONTH


def register_guide_operator_calendar_access_routes(app: web.Application) -> None:
    async def list_handler(request: web.Request) -> web.Response:
        rid, _user_id, guide_os_id, failure = _session_guide_os_id(request)
        if failure is not None:
            return failure
        assert guide_os_id is not None
        connections: list[dict[str, Any]] = []
        seen_companies: set[str] = set()
        for row in list_guide_operator_connections_for_guide(guide_os_id):
            if row["status"] != "confirmed" or row["company_id"] in seen_companies:
                continue
            latest = get_latest_confirmed_guide_operator_connection(
                guide_os_id, row["company_id"]
            )
            if latest is None:
                continue
            seen_companies.add(row["company_id"])
            connections.append(
                {
                    "connectionId": latest["connection_id"],
                    "companyName": latest["company_name"],
                    "grantedMonths": list_active_guide_operator_calendar_grant_months(
                        guide_os_id,
                        latest["company_id"],
                        latest["connection_id"],
                    ),
                    "fullAccess": get_guide_operator_calendar_full_access_from_month(
                        guide_os_id,
                        latest["company_id"],
                        latest["connection_id"],
                    )
                    is not None,
                }
            )
        return _no_store(
            success_response(
                {
                    "connections": connections,
                    "currentMonth": current_calendar_month(),
                    "maxMonths": MAX_MASK_MONTHS,
                },
                rid,
            )
        )

    async def update_handler(request: web.Request) -> web.Response:
        rid, _user_id, guide_os_id, failure = _session_guide_os_id(request)
        if failure is not None:
            return failure
        assert guide_os_id is not None
        connection_id = request.match_info.get("connectionId", "")
        if _CONNECTION_ID_RE.fullmatch(connection_id) is None:
            return error_response("validation_error", _MSG_VALIDATION, rid, 400)
        try:
            body = await read_json_body(request, request.app["max_body_bytes"])
        except (ValueError, TypeError):
            return error_response("validation_error", _MSG_VALIDATION, rid, 400)
        # Either {"fullAccess": bool} alone or the month lists.
        if not isinstance(body, dict) or not body:
            return error_response("validation_error", _MSG_VALIDATION, rid, 400)
        if set(body) == {"fullAccess"}:
            valid = isinstance(body["fullAccess"], bool)
        else:
            valid = set(body) <= _MONTH_KEYS and all(
                isinstance(body[key], list) for key in body
            )
        if not valid:
            return error_response("validation_error", _MSG_VALIDATION, rid, 400)
        connection = _confirmed_connection_of_guide(guide_os_id, connection_id)
        if connection is None:
            return error_response("not_found", _MSG_NOT_FOUND, rid, 404)
        grants = body.get("grantMonths", [])
        revokes = body.get("revokeMonths", [])
        full_access = body.get("fullAccess")
        try:
            result = set_calendar_grants(
                guide_os_id, connection["company_id"], grants, revokes, full_access
            )
        except GuideOperatorDiscoveryValidationError as exc:
            return error_response("validation_error", _validation_message(exc), rid, 400)
        except GuideOperatorDiscoveryNotFoundError:
            return error_response("not_found", _MSG_NOT_FOUND, rid, 404)
        if full_access is None:
            logger.info(
                "calendar access updated grants=%d revokes=%d months=%s",
                len(grants),
                len(revokes),
                ",".join(sorted({*map(str, grants), *map(str, revokes)})),
            )
        else:
            logger.info("calendar access updated full_access=%s", full_access)
        return _no_store(
            success_response(
                {
                    "connectionId": connection_id,
                    "grantedMonths": result["granted_months"],
                    "fullAccess": result["full_access"],
                },
                rid,
            )
        )

    app.router.add_get("/app/v1/guide-operator/calendar-access", list_handler)
    app.router.add_put(
        "/app/v1/guide-operator/connections/{connectionId}/calendar-access",
        update_handler,
    )
