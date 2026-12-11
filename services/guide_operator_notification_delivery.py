"""GO10A2A: deliver one queued Guide Operator guide notification via Telegram.

Reusable deliver_one_notification() boundary only. No worker/scheduler, no
getUpdates, and no changes to bot polling lifecycle.
"""

from __future__ import annotations

import json
import logging
import socket
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from database.db import ensure_db_ready
from database.queries import (
    claim_guide_operator_guide_notification_for_delivery,
    finish_guide_operator_guide_notification_delivery,
    get_user_id_by_guide_os_id,
    get_guide_operator_assignment_version,
    is_guide_operator_guide_notification_current,
)
from services.guide_operator_cancellation_service import list_cancellations
from services.guide_operator_notification_delivery_settings import (
    GuideOperatorNotificationDeliveryConfigurationError,
    GuideOperatorNotificationDeliverySettings,
)
from services.guide_exchange_service import guide_exchange_enabled, notification_request
from services.guide_operator_notification_outbox import (
    GUIDE_REQUEST_NOTIFICATION_TYPES,
    NOTIFICATION_TYPES,
)
from services.guide_operator_assignment_service import get_assignment_projection_for_guide, GuideOperatorAssignmentError
from utils.guide_os_identity import GuideOsIdentityError, validate_guide_os_id

logger = logging.getLogger("guide_os.guide_operator_notification_delivery")

ERROR_TIMEOUT = "timeout"
ERROR_NETWORK = "network"
ERROR_UNAVAILABLE = "unavailable"
ERROR_AUTHENTICATION = "authentication"
ERROR_RECIPIENT = "recipient"
ERROR_VALIDATION = "validation"
ERROR_CONTRACT = "contract"
ERROR_RETRY_EXHAUSTED = "retry_exhausted"
ERROR_SUPERSEDED = "superseded"
ERROR_LOCAL_STATE = "local_state"

PERMANENT_ERROR_CODES = frozenset(
    {
        ERROR_AUTHENTICATION,
        ERROR_RECIPIENT,
        ERROR_VALIDATION,
        ERROR_CONTRACT,
        ERROR_RETRY_EXHAUSTED,
        ERROR_SUPERSEDED,
        ERROR_LOCAL_STATE,
    }
)

CLAIM_LEASE = timedelta(seconds=30)
MAX_DELIVERY_ATTEMPTS = 10
BASE_RETRY_DELAY = timedelta(seconds=15)
MAX_RETRY_DELAY = timedelta(minutes=15)
RETRY_JITTER_FRACTION = 0.2
CONNECT_TIMEOUT_SECONDS = 2.0
READ_TIMEOUT_SECONDS = 5.0
MAX_RESPONSE_BYTES = 16 * 1024

BUTTON_TEXT = "Открыть Guide Operator"

DeliveryOutcome = Literal["delivered", "retrying", "failed"]

_MESSAGE_TEMPLATES = {
    "connection_invitation": (
        "Новое приглашение от {company}. Откройте Guide Operator, "
        "чтобы подтвердить или отклонить."
    ),
    "assignment_offer": (
        "Новое предложение тура от {company}. Откройте Guide Operator, "
        "чтобы ответить."
    ),
    "ordinary_version_change": (
        "Обновление по туру от {company}. Откройте Guide Operator, "
        "чтобы ознакомиться."
    ),
    "critical_confirmation_required": (
        "Требуется подтверждение изменений от {company}. "
        "Откройте Guide Operator."
    ),
    "assignment_cancellation": "Тур от {company} отменён оператором.",
    "connection_disconnection": "Подключение к {company} отключено.",
}


@dataclass(frozen=True)
class NotificationDeliveryResult:
    source_event_id: str
    notification_type: str
    outcome: DeliveryOutcome
    error_code: str | None
    attempt_count: int = 0
    mini_app_button_url: str | None = None
    notification_id: int | None = None


@dataclass(frozen=True)
class TelegramHttpResult:
    status_code: int | None
    ok: bool
    telegram_error_code: int | None
    transport_error: str | None


class GuideOperatorNotificationTelegramClient(Protocol):
    def send_webapp_message(
        self,
        *,
        bot_token: str,
        api_base_url: str,
        chat_id: int,
        text: str,
        web_app_url: str,
        button_text: str,
    ) -> TelegramHttpResult: ...


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


class UrllibTelegramNotificationClient:
    """Strict Telegram Bot API POST: timeouts, bounded body, no redirects, no retries."""

    def send_webapp_message(
        self,
        *,
        bot_token: str,
        api_base_url: str,
        chat_id: int,
        text: str,
        web_app_url: str,
        button_text: str,
    ) -> TelegramHttpResult:
        payload = {
            "chat_id": chat_id,
            "text": text,
            "reply_markup": {
                "inline_keyboard": [
                    [
                        {
                            "text": button_text,
                            "web_app": {"url": web_app_url},
                        }
                    ]
                ]
            },
        }
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        # Token is only used to build the request URL; never log it.
        url = f"{api_base_url}/bot{bot_token}/sendMessage"
        request = Request(
            url,
            data=body,
            method="POST",
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )
        opener = build_opener(_NoRedirectHandler)
        try:
            with opener.open(
                request,
                timeout=CONNECT_TIMEOUT_SECONDS + READ_TIMEOUT_SECONDS,
            ) as response:
                status_code = int(getattr(response, "status", None) or response.getcode())
                content = _read_limited(response)
        except HTTPError as exc:
            status_code = int(exc.code)
            try:
                content = _read_limited(exc)
            except Exception:
                content = b""
            return _parse_telegram_result(status_code, content)
        except TimeoutError:
            _opaque_log("Guide Operator notification delivery timed out")
            return TelegramHttpResult(
                status_code=None, ok=False, telegram_error_code=None, transport_error=ERROR_TIMEOUT
            )
        except socket.timeout:
            _opaque_log("Guide Operator notification delivery timed out")
            return TelegramHttpResult(
                status_code=None, ok=False, telegram_error_code=None, transport_error=ERROR_TIMEOUT
            )
        except (URLError, ssl.SSLError, OSError):
            _opaque_log("Guide Operator notification delivery failed")
            return TelegramHttpResult(
                status_code=None, ok=False, telegram_error_code=None, transport_error=ERROR_NETWORK
            )
        except Exception:
            _opaque_log("Guide Operator notification delivery failed")
            return TelegramHttpResult(
                status_code=None, ok=False, telegram_error_code=None, transport_error=ERROR_NETWORK
            )
        return _parse_telegram_result(status_code, content)


def render_notification_text(notification_type: str, company_name: str) -> str:
    template = _MESSAGE_TEMPLATES.get(notification_type)
    if template is None:
        raise ValueError("unsupported notification type")
    company = company_name.strip()
    if not company:
        raise ValueError("company_name required")
    return template.format(company=company)


_ROLE_LABELS = {
    "main_guide": "Основной гид", "assistant_guide": "Помощник гида",
    "accompanying_guide": "Сопровождающий гид", "local_guide": "Местный гид",
    "meet_and_greet": "Встреча и проводы", "other": "Другая роль",
}


def _short_date(value: object) -> str:
    text = str(value or "")
    return f"{text[8:10]}.{text[5:7]}" if len(text) >= 10 and text[4] == "-" else text


def _explicit_days_lines(scope: dict[str, Any], package: dict[str, Any]) -> str:
    """Role, selected working days and (when complete) proposed pay for an explicit-day offer."""
    lines = ""
    role = _ROLE_LABELS.get(str(scope.get("role") or ""))
    if role:
        lines += f"\nРоль: {role}"
    days = package.get("days")
    if isinstance(days, list) and days:
        dates = [_short_date(day.get("date")) for day in days if isinstance(day, dict) and day.get("date")]
        if dates:
            shown = ", ".join(dates[:6]) + (f" и ещё {len(dates) - 6}" if len(dates) > 6 else "")
            lines += f"\nРабочие дни ({len(dates)}): {shown}"
    remuneration = package.get("remuneration")
    if isinstance(remuneration, dict) and isinstance(remuneration.get("days"), list) and remuneration["days"]:
        amounts = [row.get("amount_usd") for row in remuneration["days"] if isinstance(row, dict)]
        if amounts and all(isinstance(amount, int) and not isinstance(amount, bool) for amount in amounts):
            lines += f"\nПредложенная оплата: {sum(amounts)} USD"
    return lines


def _request_dates(dates: list[str]) -> str:
    shown = ", ".join(_short_date(value) for value in dates[:6])
    return shown + (f" и ещё {len(dates) - 6}" if len(dates) > 6 else "")


def guide_request_notification_content(
    row: dict[str, Any], public_url: str
) -> tuple[str, str, str]:
    """Guide Exchange messages (contract 8); text is read from the guide's own row."""
    if not guide_exchange_enabled():
        raise ValueError("guide exchange is disabled")
    request = notification_request(
        str(row["guide_os_id"]), str(row.get("guide_request_recipient_id") or "")
    )
    if request is None:
        raise ValueError("guide request unavailable")
    company = str(row["company_name"]).strip()
    dates = _request_dates([day["date"] for day in json.loads(request["days_json"])])
    if row["notification_type"] == "guide_request_received":
        total, count = int(request["total_usd"]), int(request["day_count"])
        average = (2 * total + count) // (2 * count)
        approx = "" if total % count == 0 else "≈ "
        text = (
            f"{company} ищет гида на {dates}, оплата {total} $ ({approx}{average} $ в день). "
            "Откройте запрос в приложении."
        )
    elif request["state"] == "closed" and request["close_reason"] == "cancelled":
        text = f"Запрос {company} на {dates} отменён."
    else:
        text = f"По запросу {company} на {dates} выбран другой гид."
    return text, public_url, BUTTON_TEXT


def assignment_notification_content(row: dict[str, Any], public_url: str) -> tuple[str, str, str]:
    """Read the immutable snapshot only after binding the notification to its guide."""
    kind = row["notification_type"]
    if kind in GUIDE_REQUEST_NOTIFICATION_TYPES:
        return guide_request_notification_content(row, public_url)
    text = render_notification_text(kind, row["company_name"])
    if kind == "assignment_cancellation" and any(
        item["event_id"] == row.get("source_event_id") and not item["whole"]
        for item in list_cancellations(row.get("assignment_id") or "")
    ):
        text = (
            f"Оператор {row['company_name'].strip()} отменил часть дней тура. "
            "Откройте Guide Operator."
        )
    if not row.get("assignment_id"):
        return text, public_url, BUTTON_TEXT
    assignment = get_assignment_projection_for_guide(row["guide_os_id"], row["assignment_id"])
    number = int(row["version_number"])
    version = get_guide_operator_assignment_version(row["assignment_id"], number)
    if version is None:
        raise ValueError("immutable notification version unavailable")
    package = json.loads(version["working_package_json"])
    if not isinstance(package, dict):
        raise ValueError("invalid immutable working package")
    tour = package.get("tour", {})
    if not isinstance(tour, dict):
        raise ValueError("invalid tour snapshot")
    title = str(tour.get("title") or tour.get("reference") or "Тур")[:200]
    scope = package.get("assignment", {})
    if not isinstance(scope, dict):
        raise ValueError("invalid assignment snapshot")
    start = scope.get("start_date") or assignment["start_date"]
    end = scope.get("end_date") or assignment["end_date"]
    text += f"\n{title}\n{start} — {end}"
    if assignment.get("projection_mode") == "explicit_days":
        text += _explicit_days_lines(scope, package)
    is_change = kind in {"ordinary_version_change", "critical_confirmation_required"}
    if is_change:
        labels = {
            "assignment_role": "Роль гида", "assignment_dates": "Даты назначения",
            "city_or_route": "Маршрут", "day_removed": "Удалён день", "day_added": "Добавлен день",
            "occupancy_envelope": "Время занятости", "event_reordered": "Порядок событий",
            "event_time_inside_envelope": "Время событий", "driver": "Водитель",
            "contact": "Контакты", "group_summary": "Группа", "working_conditions": "Условия работы",
        }
        changes = json.loads(version.get("change_summary_json") or "[]")
        if not isinstance(changes, list) or any(not isinstance(item, dict) for item in changes):
            raise ValueError("invalid change summary")
        summary = list(dict.fromkeys(labels.get(item.get("code"), "Данные тура") for item in changes))
        text += f"\nВерсия {number}: " + "; ".join(summary[:5])
    parts = urlsplit(public_url)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k not in {"go_assignment", "go_version"}]
    query.append(("go_assignment", row["assignment_id"]))
    if is_change:
        query.append(("go_version", str(number)))
    url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
    return text, url, "Посмотреть изменения" if is_change else "Посмотреть назначение"


def retry_delay(attempt_count: int, *, jitter_unit: float = 0.0) -> timedelta:
    exponent = max(attempt_count - 1, 0)
    delay = BASE_RETRY_DELAY * (2**exponent)
    if delay > MAX_RETRY_DELAY:
        delay = MAX_RETRY_DELAY
    unit = min(max(jitter_unit, 0.0), 1.0)
    jittered = delay + timedelta(
        seconds=delay.total_seconds() * RETRY_JITTER_FRACTION * unit
    )
    return jittered if jittered < MAX_RETRY_DELAY else MAX_RETRY_DELAY


def deliver_one_notification(
    *,
    settings: GuideOperatorNotificationDeliverySettings | None = None,
    clock: Callable[[], datetime] | None = None,
    http_client: GuideOperatorNotificationTelegramClient | None = None,
    source_event_id: str | None = None,
    notification_id: int | None = None,
    jitter_unit: float | Callable[[], float] | None = None,
) -> NotificationDeliveryResult | None:
    """Claim and deliver exactly one eligible pending guide notification."""
    ensure_db_ready()
    try:
        resolved = (
            settings
            if settings is not None
            else GuideOperatorNotificationDeliverySettings.from_env()
        )
    except GuideOperatorNotificationDeliveryConfigurationError:
        _opaque_log("Guide Operator notification delivery configuration is invalid")
        return None
    if (
        not resolved.enabled
        or resolved.bot_token is None
        or resolved.mini_app_public_url is None
    ):
        _opaque_log("Guide Operator notification delivery is disabled")
        return None

    now = _utc_now(clock)
    claimed = claim_guide_operator_guide_notification_for_delivery(
        now_iso=now.isoformat(),
        lease_until_iso=(now + CLAIM_LEASE).isoformat(),
        permanent_error_codes=tuple(sorted(PERMANENT_ERROR_CODES)),
        source_event_id=source_event_id,
        notification_id=notification_id,
    )
    if claimed is None:
        return None
    resolved_jitter = 0.0
    if callable(jitter_unit):
        resolved_jitter = float(jitter_unit())
    elif jitter_unit is not None:
        resolved_jitter = float(jitter_unit)
    return _deliver_claimed(
        claimed,
        settings=resolved,
        http_client=http_client or UrllibTelegramNotificationClient(),
        now=now,
        jitter_unit=resolved_jitter,
    )


def _deliver_claimed(
    row: dict[str, Any],
    *,
    settings: GuideOperatorNotificationDeliverySettings,
    http_client: GuideOperatorNotificationTelegramClient,
    now: datetime,
    jitter_unit: float = 0.0,
) -> NotificationDeliveryResult:
    attempt_count = int(row["attempt_count"])
    source_event_id = str(row["source_event_id"])
    notification_type = str(row["notification_type"])
    notification_id = int(row["id"])
    company_name = str(row.get("company_name") or "")

    if attempt_count > MAX_DELIVERY_ATTEMPTS:
        return _finish(
            notification_id=notification_id,
            source_event_id=source_event_id,
            notification_type=notification_type,
            attempt_count=attempt_count,
            outcome="failed",
            error_code=ERROR_RETRY_EXHAUSTED,
            now=now,
            mini_app_button_url=settings.mini_app_public_url,
            jitter_unit=jitter_unit,
        )

    if notification_type not in NOTIFICATION_TYPES or not company_name.strip():
        _opaque_log("Guide Operator notification delivery skipped malformed record")
        return _finish(
            notification_id=notification_id,
            source_event_id=source_event_id,
            notification_type=notification_type,
            attempt_count=attempt_count,
            outcome="failed",
            error_code=ERROR_VALIDATION,
            now=now,
            mini_app_button_url=settings.mini_app_public_url,
            jitter_unit=jitter_unit,
        )

    is_current = is_guide_operator_guide_notification_current(
        notification_id=notification_id,
        now_iso=now.isoformat(),
    )
    if is_current is False:
        _opaque_log("Guide Operator notification delivery skipped superseded record")
        return _finish(
            notification_id=notification_id,
            source_event_id=source_event_id,
            notification_type=notification_type,
            attempt_count=attempt_count,
            outcome="failed",
            error_code=ERROR_SUPERSEDED,
            now=now,
            mini_app_button_url=settings.mini_app_public_url,
            jitter_unit=jitter_unit,
        )
    if is_current is not True:
        _opaque_log("Guide Operator notification delivery skipped unverified local state")
        return _finish(
            notification_id=notification_id,
            source_event_id=source_event_id,
            notification_type=notification_type,
            attempt_count=attempt_count,
            outcome="failed",
            error_code=ERROR_LOCAL_STATE,
            now=now,
            mini_app_button_url=settings.mini_app_public_url,
            jitter_unit=jitter_unit,
        )

    try:
        guide_os_id = validate_guide_os_id(row["guide_os_id"])
    except GuideOsIdentityError:
        return _finish(
            notification_id=notification_id,
            source_event_id=source_event_id,
            notification_type=notification_type,
            attempt_count=attempt_count,
            outcome="failed",
            error_code=ERROR_VALIDATION,
            now=now,
            mini_app_button_url=settings.mini_app_public_url,
            jitter_unit=jitter_unit,
        )

    telegram_user_id = get_user_id_by_guide_os_id(guide_os_id)
    if telegram_user_id is None:
        _opaque_log("Guide Operator notification delivery recipient unavailable")
        return _finish(
            notification_id=notification_id,
            source_event_id=source_event_id,
            notification_type=notification_type,
            attempt_count=attempt_count,
            outcome="failed",
            error_code=ERROR_RECIPIENT,
            now=now,
            mini_app_button_url=settings.mini_app_public_url,
            jitter_unit=jitter_unit,
        )

    try:
        text, button_url, button_text = assignment_notification_content(row, settings.mini_app_public_url)
    except (ValueError, TypeError, KeyError, GuideOperatorAssignmentError):
        return _finish(
            notification_id=notification_id,
            source_event_id=source_event_id,
            notification_type=notification_type,
            attempt_count=attempt_count,
            outcome="failed",
            error_code=ERROR_VALIDATION,
            now=now,
            mini_app_button_url=settings.mini_app_public_url,
            jitter_unit=jitter_unit,
        )

    assert settings.bot_token is not None
    assert settings.mini_app_public_url is not None
    response = http_client.send_webapp_message(
        bot_token=settings.bot_token,
        api_base_url=settings.telegram_api_base_url,
        chat_id=int(telegram_user_id),
        text=text,
        web_app_url=button_url,
        button_text=button_text,
    )
    return _apply_telegram_result(
        notification_id=notification_id,
        source_event_id=source_event_id,
        notification_type=notification_type,
        attempt_count=attempt_count,
        response=response,
        now=now,
        mini_app_button_url=button_url,
        jitter_unit=jitter_unit,
    )


def _apply_telegram_result(
    *,
    notification_id: int,
    source_event_id: str,
    notification_type: str,
    attempt_count: int,
    response: TelegramHttpResult,
    now: datetime,
    mini_app_button_url: str,
    jitter_unit: float = 0.0,
) -> NotificationDeliveryResult:
    if response.transport_error == ERROR_TIMEOUT:
        return _finish(
            notification_id=notification_id,
            source_event_id=source_event_id,
            notification_type=notification_type,
            attempt_count=attempt_count,
            outcome="retrying",
            error_code=ERROR_TIMEOUT,
            now=now,
            mini_app_button_url=mini_app_button_url,
            jitter_unit=jitter_unit,
        )
    if response.transport_error is not None:
        return _finish(
            notification_id=notification_id,
            source_event_id=source_event_id,
            notification_type=notification_type,
            attempt_count=attempt_count,
            outcome="retrying",
            error_code=response.transport_error,
            now=now,
            mini_app_button_url=mini_app_button_url,
            jitter_unit=jitter_unit,
        )
    status = response.status_code
    telegram_error = response.telegram_error_code
    if response.ok and status == 200:
        return _finish(
            notification_id=notification_id,
            source_event_id=source_event_id,
            notification_type=notification_type,
            attempt_count=attempt_count,
            outcome="delivered",
            error_code=None,
            now=now,
            mini_app_button_url=mini_app_button_url,
            delivered_at=now,
            jitter_unit=jitter_unit,
        )
    if status in {401, 403} or telegram_error in {401, 403}:
        # 401 = invalid bot token; 403 = chat forbidden / bot blocked.
        error = (
            ERROR_AUTHENTICATION
            if status == 401 or telegram_error == 401
            else ERROR_RECIPIENT
        )
        return _finish(
            notification_id=notification_id,
            source_event_id=source_event_id,
            notification_type=notification_type,
            attempt_count=attempt_count,
            outcome="failed",
            error_code=error,
            now=now,
            mini_app_button_url=mini_app_button_url,
            jitter_unit=jitter_unit,
        )
    if status == 429 or (status is not None and status >= 500):
        return _finish(
            notification_id=notification_id,
            source_event_id=source_event_id,
            notification_type=notification_type,
            attempt_count=attempt_count,
            outcome="retrying",
            error_code=ERROR_UNAVAILABLE,
            now=now,
            mini_app_button_url=mini_app_button_url,
            jitter_unit=jitter_unit,
        )
    if status in {400, 404} or telegram_error in {400, 404}:
        return _finish(
            notification_id=notification_id,
            source_event_id=source_event_id,
            notification_type=notification_type,
            attempt_count=attempt_count,
            outcome="failed",
            error_code=ERROR_RECIPIENT,
            now=now,
            mini_app_button_url=mini_app_button_url,
            jitter_unit=jitter_unit,
        )
    return _finish(
        notification_id=notification_id,
        source_event_id=source_event_id,
        notification_type=notification_type,
        attempt_count=attempt_count,
        outcome="failed",
        error_code=ERROR_CONTRACT,
        now=now,
        mini_app_button_url=mini_app_button_url,
            jitter_unit=jitter_unit,
    )


def _finish(
    *,
    notification_id: int,
    source_event_id: str,
    notification_type: str,
    attempt_count: int,
    outcome: DeliveryOutcome,
    error_code: str | None,
    now: datetime,
    mini_app_button_url: str | None,
    delivered_at: datetime | None = None,
    jitter_unit: float = 0.0,
) -> NotificationDeliveryResult:
    next_attempt: str | None = None
    failed_at: str | None = None
    if outcome == "retrying":
        next_attempt = (
            now + retry_delay(attempt_count, jitter_unit=jitter_unit)
        ).isoformat()
    elif outcome == "failed":
        next_attempt = now.isoformat()
        failed_at = now.isoformat()
    finish_guide_operator_guide_notification_delivery(
        notification_id=notification_id,
        attempt_count=attempt_count,
        outcome=outcome,
        now_iso=now.isoformat(),
        next_attempt_at=next_attempt,
        last_error_code=error_code,
        delivered_at=delivered_at.isoformat() if delivered_at is not None else None,
        failed_at=failed_at,
    )
    return NotificationDeliveryResult(
        source_event_id=source_event_id,
        notification_type=notification_type,
        outcome=outcome,
        error_code=error_code,
        attempt_count=attempt_count,
        mini_app_button_url=mini_app_button_url,
        notification_id=notification_id,
    )


def _utc_now(clock: Callable[[], datetime] | None) -> datetime:
    now = (clock or (lambda: datetime.now(timezone.utc)))()
    if not isinstance(now, datetime):
        raise GuideOperatorNotificationDeliveryConfigurationError(
            "Guide Operator notification delivery configuration is invalid"
        )
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _opaque_log(message: str) -> None:
    logger.warning(message)


def _read_limited(stream) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = stream.read(4096)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            raise OSError("response too large")
        chunks.append(chunk)
    return b"".join(chunks)


def _parse_telegram_result(status_code: int, content: bytes) -> TelegramHttpResult:
    try:
        data = json.loads(content.decode("utf-8")) if content else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        data = None
    if not isinstance(data, dict):
        return TelegramHttpResult(
            status_code=status_code,
            ok=False,
            telegram_error_code=None,
            transport_error=None,
        )
    ok = data.get("ok") is True
    error_code = data.get("error_code")
    telegram_error_code = int(error_code) if isinstance(error_code, int) else None
    return TelegramHttpResult(
        status_code=status_code,
        ok=ok,
        telegram_error_code=telegram_error_code,
        transport_error=None,
    )
