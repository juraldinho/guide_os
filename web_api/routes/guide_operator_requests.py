"""Mini App API for Guide Exchange requests (EX-2, contract 4.2).

Identity comes only from the validated session; identity fields in the body are ignored.
Unknown, foreign and invisible requests answer the same 404. The guide never sees other
recipients, their number or their responses. Unavailable while the flag is off.
"""

from __future__ import annotations

from typing import Any

from aiohttp import web

from services.guide_exchange_service import (
    GuideExchangeConflictError,
    GuideExchangeError,
    GuideExchangeNotActionableError,
    GuideExchangeNotAvailableError,
    GuideExchangeNotFoundError,
    get_request,
    guide_exchange_enabled,
    list_requests,
    respond,
    withdraw,
)
from web_api.auth import read_json_body
from web_api.errors import error_response, success_response
from web_api.routes.guide_operator_assignments import (
    _parse_decision_event_id,
    _session_guide_os_id,
)

_MSG_OFF = "Запросы компаний пока недоступны."
_MSG_NOT_FOUND = "Запрос не найден."
_MSG_NOT_AVAILABLE = "Запрос больше недоступен: даты заняты, срок ответа истёк или гид уже выбран."
_MSG_NOT_ACTIONABLE = "Это действие сейчас недоступно."
_MSG_RESPONSE_EXISTS = "Вы уже откликнулись на этот запрос."
_MSG_IDEMPOTENCY = "Конфликт идемпотентности запроса."
_MSG_VALIDATION = "Некорректные данные запроса."
_MSG_DECISION_ID = "Укажите decisionEventId."
_MSG_TOTAL = "Проверьте сумму: при согласии — ставка компании, при своей цене — другая сумма от 1 $."
_MSG_COMMENT = "Комментарий не длиннее 500 символов."

_SPOOF_KEYS = ("guide_os_id", "guideOsId", "user_id", "userId", "telegram_id", "telegramId")


def _no_store(response: web.Response) -> web.Response:
    response.headers["Cache-Control"] = "no-store"
    return response


def _map_error(exc: GuideExchangeError, rid: str) -> web.Response:
    if isinstance(exc, GuideExchangeNotFoundError):
        return error_response("not_found", _MSG_NOT_FOUND, rid, 404)
    if isinstance(exc, GuideExchangeNotAvailableError):
        return error_response("request_not_available", _MSG_NOT_AVAILABLE, rid, 409)
    if isinstance(exc, GuideExchangeConflictError):
        return error_response("idempotency_conflict", _MSG_IDEMPOTENCY, rid, 409)
    if isinstance(exc, GuideExchangeNotActionableError):
        if exc.code == "response_exists":
            return error_response("response_exists", _MSG_RESPONSE_EXISTS, rid, 409)
        return error_response("not_actionable", _MSG_NOT_ACTIONABLE, rid, 409)
    message = {"invalid_total": _MSG_TOTAL, "invalid_comment": _MSG_COMMENT}.get(
        exc.code, _MSG_VALIDATION
    )
    return error_response("validation_error", message, rid, 400)


async def _read_body(
    request: web.Request, rid: str
) -> tuple[dict[str, Any] | None, web.Response | None]:
    try:
        data = await read_json_body(request, request.app["max_body_bytes"])
    except (ValueError, TypeError):
        return None, error_response("validation_error", _MSG_VALIDATION, rid, 400)
    if not isinstance(data, dict):
        return None, error_response("validation_error", _MSG_VALIDATION, rid, 400)
    for key in _SPOOF_KEYS:
        data.pop(key, None)
    decision = _parse_decision_event_id(data.get("decisionEventId"))
    if decision is None:
        return None, error_response("validation_error", _MSG_DECISION_ID, rid, 400)
    data["decisionEventId"] = decision
    return data, None


def register_guide_operator_request_routes(app: web.Application) -> None:
    def _session(request: web.Request):
        rid, _user_id, guide_os_id, failure = _session_guide_os_id(request)
        if failure is None and not guide_exchange_enabled():
            failure = error_response("integration_unavailable", _MSG_OFF, rid, 503)
        return rid, guide_os_id, failure

    async def list_handler(request: web.Request) -> web.Response:
        rid, guide_os_id, failure = _session(request)
        if failure is not None:
            return failure
        assert guide_os_id is not None
        return _no_store(success_response({"requests": list_requests(guide_os_id)}, rid))

    async def detail_handler(request: web.Request) -> web.Response:
        rid, guide_os_id, failure = _session(request)
        if failure is not None:
            return failure
        assert guide_os_id is not None
        try:
            view = get_request(guide_os_id, request.match_info["recipientId"])
        except GuideExchangeError as exc:
            return _map_error(exc, rid)
        return _no_store(success_response(view, rid))

    async def respond_handler(request: web.Request) -> web.Response:
        rid, guide_os_id, failure = _session(request)
        if failure is not None:
            return failure
        assert guide_os_id is not None
        data, failure = await _read_body(request, rid)
        if failure is not None:
            return failure
        assert data is not None
        try:
            result = respond(
                guide_os_id,
                request.match_info["recipientId"],
                decision_event_id=data["decisionEventId"],
                kind=data.get("kind"),
                total_usd=data.get("totalUsd"),
                comment=data.get("comment"),
            )
        except GuideExchangeError as exc:
            return _map_error(exc, rid)
        return _no_store(success_response({**result.view, "replayed": result.replayed}, rid))

    async def withdraw_handler(request: web.Request) -> web.Response:
        rid, guide_os_id, failure = _session(request)
        if failure is not None:
            return failure
        assert guide_os_id is not None
        data, failure = await _read_body(request, rid)
        if failure is not None:
            return failure
        assert data is not None
        try:
            result = withdraw(
                guide_os_id,
                request.match_info["recipientId"],
                decision_event_id=data["decisionEventId"],
            )
        except GuideExchangeError as exc:
            return _map_error(exc, rid)
        return _no_store(success_response({**result.view, "replayed": result.replayed}, rid))

    app.router.add_get("/app/v1/guide-operator/requests", list_handler)
    app.router.add_get("/app/v1/guide-operator/requests/{recipientId}", detail_handler)
    app.router.add_post(
        "/app/v1/guide-operator/requests/{recipientId}/respond", respond_handler
    )
    app.router.add_post(
        "/app/v1/guide-operator/requests/{recipientId}/withdraw", withdraw_handler
    )
