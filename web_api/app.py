from __future__ import annotations

import logging

from aiohttp import web

from services.miniapp_api_settings import MiniAppApiSettings
from web_api.routes.analytics import register_analytics_routes
from web_api.routes.availability import register_availability_routes
from web_api.routes.daily_tips import register_daily_tips_routes
from web_api.routes.entries import register_entries_routes
from web_api.routes.guide_operator_assignments import (
    register_guide_operator_assignment_routes,
)
from web_api.routes.guide_operator_calendar_access import (
    register_guide_operator_calendar_access_routes,
)
from web_api.routes.guide_operator_connections import (
    register_guide_operator_connection_routes,
)
from web_api.routes.guide_operator_requests import register_guide_operator_request_routes
from web_api.routes.guideshop_companies import register_guideshop_companies_routes
from web_api.routes.guideshop_history import register_guideshop_history_routes
from web_api.routes.guideshop_points import register_guideshop_points_routes
from web_api.routes.guideshop_visits import register_guideshop_visits_routes
from web_api.routes.personal_commissions import register_personal_commissions_routes
from web_api.routes.personal_places import register_personal_places_routes
from web_api.routes.profile import register_profile_routes
from web_api.routes.reports import register_reports_routes
from web_api.routes.session import register_session_routes

logger = logging.getLogger(__name__)

MAX_REQUEST_BODY_BYTES = 65536

MINIAPP_CORS_MIDDLEWARE_REGISTERED_KEY = "miniapp_cors_middleware_registered"
_MINIAPP_REGISTRATION = web.AppKey("miniapp_registration", tuple)

CORS_ALLOWED_METHODS = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
CORS_ALLOWED_HEADERS = "Authorization, Content-Type, Idempotency-Key"


def _miniapp_cors_origin_allowed(settings: MiniAppApiSettings, origin: str) -> bool:
    allowed_origin = settings.allowed_origin
    return allowed_origin is not None and origin == allowed_origin


def _miniapp_cors_headers(settings: MiniAppApiSettings) -> dict[str, str]:
    allowed_origin = settings.allowed_origin
    if allowed_origin is None:
        return {}
    return {
        "Access-Control-Allow-Origin": allowed_origin,
        "Vary": "Origin",
    }


def _miniapp_cors_preflight_headers(settings: MiniAppApiSettings) -> dict[str, str]:
    headers = _miniapp_cors_headers(settings)
    headers["Access-Control-Allow-Methods"] = CORS_ALLOWED_METHODS
    headers["Access-Control-Allow-Headers"] = CORS_ALLOWED_HEADERS
    return headers


@web.middleware
async def miniapp_cors_middleware(request: web.Request, handler):
    settings = request.app.get("miniapp_settings")
    if settings is None:
        return await handler(request)

    origin = request.headers.get("Origin")
    path = request.path

    if request.method == "OPTIONS" and path.startswith("/app/v1"):
        if origin is None:
            return web.Response(status=200)
        if _miniapp_cors_origin_allowed(settings, origin):
            return web.Response(status=200, headers=_miniapp_cors_preflight_headers(settings))
        return web.Response(status=403)

    response = await handler(request)

    if origin is not None and _miniapp_cors_origin_allowed(settings, origin):
        for name, value in _miniapp_cors_headers(settings).items():
            response.headers[name] = value

    return response


def _ensure_miniapp_cors_middleware(app: web.Application) -> None:
    if app.get(MINIAPP_CORS_MIDDLEWARE_REGISTERED_KEY):
        return
    app.middlewares.insert(0, miniapp_cors_middleware)
    app[MINIAPP_CORS_MIDDLEWARE_REGISTERED_KEY] = True


async def health(_request: web.Request) -> web.Response:
    return web.json_response({"status": "ok"})


def create_miniapp_api_app(settings: MiniAppApiSettings, *, google_settings=None, clock=None) -> web.Application:
    app = web.Application(client_max_size=MAX_REQUEST_BODY_BYTES)
    app.router.add_get("/health", health)
    register_miniapp_api_on_app(app, settings, google_settings=google_settings, clock=clock)
    return app


def register_miniapp_api_on_app(app: web.Application, settings: MiniAppApiSettings, *, google_settings=None, clock=None) -> None:
    registration = (settings, google_settings, clock)
    if _MINIAPP_REGISTRATION in app:
        if app[_MINIAPP_REGISTRATION] != registration:
            raise ValueError("Mini App API already configured")
        return
    app["miniapp_settings"] = settings
    app["max_body_bytes"] = MAX_REQUEST_BODY_BYTES
    if app._client_max_size < MAX_REQUEST_BODY_BYTES:
        app._client_max_size = MAX_REQUEST_BODY_BYTES
    _ensure_miniapp_cors_middleware(app)

    register_google_calendar_routes(app, google_settings=google_settings, clock=clock)
    register_session_routes(app)
    register_analytics_routes(app)
    register_entries_routes(app)
    register_profile_routes(app)
    register_personal_places_routes(app)
    register_personal_commissions_routes(app)
    register_guide_operator_assignment_routes(app)
    register_guide_operator_connection_routes(app)
    register_guide_operator_calendar_access_routes(app)
    register_guide_operator_request_routes(app)
    register_guideshop_companies_routes(app)
    register_guideshop_visits_routes(app)
    register_guideshop_points_routes(app)
    register_guideshop_history_routes(app)
    register_daily_tips_routes(app)
    register_reports_routes(app)
    register_availability_routes(app)
    app[_MINIAPP_REGISTRATION] = registration


async def start_miniapp_api(values=None, *, clock=None):
    settings = MiniAppApiSettings.from_env(values)
    if not settings.enabled:
        return None

    from services.google_calendar_settings import GoogleCalendarSettings
    runner = web.AppRunner(create_miniapp_api_app(
        settings, google_settings=GoogleCalendarSettings.from_env(values), clock=clock,
    ))
    try:
        await runner.setup()
        site = web.TCPSite(runner, settings.host, settings.port)
        await site.start()
        logger.info(
            "Mini App API listening on %s:%s (dev_auth=%s)",
            settings.host,
            settings.port,
            settings.dev_auth,
        )
        return runner
    except BaseException:
        await runner.cleanup()
        raise


# GC3c HTTP contract: authenticated POST oauth/start; capability-bound GET oauth/callback;
# authenticated GET connections, GET accounts/{account}/calendars,
# PUT accounts/{account}/calendars (generation, calendarIds),
# POST accounts/{account}/disconnect (empty JSON). No revoke/recovery routes.
def register_google_calendar_routes(app, *, google_settings=None, provider=None, clock=None):
    if 'gc_start' in app.router:
        return
    import hashlib
    import json
    import sqlite3
    import asyncio
    from urllib.parse import urlsplit
    from dataclasses import asdict
    from services.google_calendar_settings import GoogleCalendarSettings, GoogleCalendarSettingsError
    from services.google_calendar_connection_service import (
        GoogleCalendarConnectionService, GoogleCalendarConnectionError, GoogleCalendarRecoveryRequired, GoogleCalendarCandidateStale,
        GoogleCalendarSyncWorker, _candidate_integer,
    )
    from services.google_calendar_oauth_client import (
        GoogleCalendarOAuthClient, GoogleOAuthError, GoogleOAuthRevokedCredentials,
        GoogleOAuthTransientError,
    )
    from services.google_calendar_oauth_state import GoogleCalendarOAuthStateError
    from services.google_calendar_crypto import GoogleCalendarCryptoError
    from database.google_calendar_queries import GoogleCalendarStorageError, GoogleGrantFenceError
    from web_api.auth import _extract_bearer_token, resolve_session_user_id, read_json_body
    from web_api.routes.session import _auth_or_error
    from web_api.errors import request_id, success_response, error_response

    class SuppressOAuthCallback(logging.Filter):
        def filter(self, record):
            return '/google-calendar/oauth/callback' not in record.getMessage()
    access_logger = logging.getLogger('aiohttp.access')
    if not any(type(f).__name__ == 'SuppressOAuthCallback' for f in access_logger.filters):
        access_logger.addFilter(SuppressOAuthCallback())

    cfg = google_settings if google_settings is not None else GoogleCalendarSettings.from_env()
    if cfg.enabled and urlsplit(cfg.redirect_uri).path != '/app/v1/google-calendar/oauth/callback':
        raise GoogleCalendarSettingsError('Google Calendar callback route mismatch')
    # An explicitly injected provider stays caller-owned. Its service is also
    # available to callers exercising the routes without starting an AppRunner.
    service = (GoogleCalendarConnectionService(cfg, provider, clock=clock, require_session=True)
               if cfg.enabled and provider is not None else None)
    active = False

    async def google_lifecycle(application):
        nonlocal service, active
        miniapp = application.get("miniapp_settings")
        if active or miniapp is None or not miniapp.enabled:
            yield
            return
        active = True
        client, worker, task = provider, None, None
        stopping = False

        def report_exit(finished):
            if not finished.cancelled() and finished.exception() is not None:
                logger.error("Google Calendar synchronization worker failed")
            elif not stopping:
                logger.error("Google Calendar synchronization worker stopped unexpectedly")

        async def close_owned_client():
            nonlocal active, service
            try:
                if provider is None and client is not None:
                    await client.close()
            except Exception:
                logger.error("Google Calendar provider cleanup failed")
            finally:
                service = None
                active = False

        def close_later(_finished):
            asyncio.create_task(close_owned_client(), name="google_calendar_provider_cleanup")

        try:
            if client is None:
                client = GoogleCalendarOAuthClient(cfg, clock=clock)
            if service is None:
                service = GoogleCalendarConnectionService(cfg, client, clock=clock, require_session=True)
            worker = GoogleCalendarSyncWorker(service, miniapp)
            task = worker.start()
            if task is None:
                raise RuntimeError("Google Calendar synchronization worker did not start")
            task.add_done_callback(report_exit)
            logger.info("Google Calendar synchronization worker started")
            yield
        finally:
            stopping = True
            try:
                if worker is not None:
                    await worker.shutdown()
            except asyncio.CancelledError:
                if task is not None and not task.done():
                    task.cancel()
                raise
            except Exception:
                logger.error("Google Calendar worker shutdown failed")
                if task is not None and not task.done():
                    task.cancel()
                    await asyncio.wait({task}, timeout=1)
            finally:
                if task is not None and not task.done():
                    logger.error("Google Calendar worker still stopping; provider cleanup deferred")
                    task.add_done_callback(close_later)
                else:
                    await close_owned_client()

    if cfg.enabled:
        app.cleanup_ctx.append(google_lifecycle)

    source_actions = {'gc_linked_sources', 'gc_source_review', 'gc_source_apply'}

    def authenticated_owner(request):
        rid, owner, failure = _auth_or_error(request)
        if failure is not None:
            return rid, None, None, failure
        # Require a durable Mini App session even when dev auth is enabled.
        bearer = _extract_bearer_token(request)
        if bearer is None or resolve_session_user_id(bearer) != owner:
            return rid, None, None, error_response(
                'auth_required', 'Требуется сессия Mini App.', rid, 401)
        return rid, owner, bearer, None

    def unique_fields(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Duplicate field')
            result[key] = value
        return result

    async def deletion_generation(request):
        account = request.match_info['account']
        if (request.content_type != 'application/json' or not 1 <= len(account) <= 1024
                or account != account.strip() or any(ord(c) < 32 or ord(c) == 127 for c in account)):
            raise ValueError()
        raw = await request.read()
        if len(raw) > 4096:
            raise web.HTTPRequestEntityTooLarge(max_size=4096, actual_size=len(raw))
        data = json.loads(raw.decode('utf-8'), object_pairs_hook=unique_fields)
        if not isinstance(data, dict) or set(data) != {'generation'} or type(data['generation']) is not int:
            raise ValueError()
        return _candidate_integer(data['generation'])

    async def execute_integration_data(request, owner, rid):
        is_discovery = request.match_info.route.name == 'gc_deletion_accounts'
        try:
            if request.query or (is_discovery and request.can_read_body):
                raise ValueError()
            if not is_discovery:
                generation = await deletion_generation(request)
        except web.HTTPRequestEntityTooLarge:
            return error_response('validation_error', 'Некорректный запрос.', rid, 413)
        except (ValueError, RecursionError):
            return error_response('validation_error', 'Некорректный запрос.', rid, 400)
        if is_discovery:
            return success_response(GoogleCalendarConnectionService.deletion_accounts(owner), rid)
        try:
            await asyncio.to_thread(GoogleCalendarConnectionService.delete_integration_data,
                                    owner, request.match_info['account'], generation)
        except GoogleCalendarConnectionError:
            return error_response('connection_unavailable', 'Операция недоступна.', rid, 409)
        return success_response({}, rid)

    async def handle_integration_data(request):
        rid = request_id(request)
        try:
            rid, owner, _, failure = authenticated_owner(request)
            response = failure if failure is not None else await execute_integration_data(request, owner, rid)
        except Exception:
            response = error_response('internal_error', 'Внутренняя ошибка сервера.', rid, 500)
        response.headers.update({'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'})
        return response

    def linked_source_query(request):
        query = request.query
        if (request.can_read_body or 'generation' not in query
                or not set(query) <= {'generation', 'pageSize', 'cursor'}
                or any(len(query.getall(key)) != 1 for key in query)):
            raise ValueError()
        generation = _candidate_integer(query['generation'])
        page_size = _candidate_integer(query.get('pageSize', '20'))
        cursor = query.get('cursor')
        if page_size > 50 or (cursor is not None and not 1 <= len(cursor) <= 2048):
            raise ValueError()
        return generation, page_size, cursor

    async def execute(request):
        rid = request_id(request)
        headers = {'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'}
        action = request.match_info.route.name
        try:
            if action != 'gc_callback':
                rid, owner, bearer, failure = authenticated_owner(request)
                if failure is not None:
                    return failure
            if not cfg.enabled or service is None:
                return error_response('integration_disabled', 'Интеграция отключена.', rid, 503)
            if action == 'gc_callback':
                query = request.query
                # OAuth response extensions are advisory. Only the stored attempt binds an owner.
                if (len(query) != len(set(query))
                        or ('iss' in query and query['iss'] != 'https://accounts.google.com')
                        or 'state' not in query or (('code' in query) == ('error' in query))):
                    raise ValueError()
                result = asdict(await service.callback(query['state'], code=query.get('code'), error=query.get('error')))
            else:
                account = request.match_info.get('account')
                if action == 'gc_linked_sources':
                    try:
                        generation, page_size, cursor = linked_source_query(request)
                    except ValueError:
                        return error_response('validation_error', 'Некорректный запрос.', rid, 400)
                    return success_response(service.linked_sources(
                        owner, account, generation, page_size=page_size, cursor=cursor), rid)
                if action == 'gc_source_review':
                    query = request.query
                    if set(query) != {'generation'} or len(query.getall('generation')) != 1:
                        raise ValueError()
                    result = service.source_change_review(owner, account, request.match_info['source'], query['generation'])
                elif action in ('gc_candidates', 'gc_candidate'):
                    query = request.query
                    allowed = {'generation', 'after'} if action == 'gc_candidates' else {'generation'}
                    if 'generation' not in query or not set(query) <= allowed or any(len(query.getall(k)) != 1 for k in query):
                        raise ValueError()
                    return success_response(service.candidates(owner, account, query['generation'],
                        candidate_id=request.match_info.get('candidate'), after=query.get('after', '0')), rid)
                if action == 'gc_source_review':
                    response = success_response(result, rid)
                    response.headers.update(headers)
                    return response
                if request.query:
                    raise ValueError()
                if action == 'gc_status':
                    result = await service.status(owner)
                elif action == 'gc_calendars':
                    result = await service.calendars(owner, account)
                else:
                    data = await read_json_body(request, 65536)
                    if action == 'gc_source_apply':
                        data = json.loads(await request.read(), object_pairs_hook=unique_fields)
                        # Domain command key is authoritative; never use the generic cache.
                        keys = request.headers.getall('Idempotency-Key', [])
                        if keys and (len(keys) != 1 or keys[0] != data.get('commandKey')):
                            raise ValueError()
                        result = service.apply_source_changes(owner, account, request.match_info['source'], data)
                        errors = {
                            'conflict': (409, 'conflict_ack_required', 'Подтвердите занятую дату.'),
                            'blocked': (409, 'calendar_conflict', 'Измените даты или время.'),
                            'review_required': (409, 'review_required', 'Требуется новый просмотр.'),
                            'correction_required': (422, 'correction_required', 'Исправьте интервал источника.'),
                        }
                        if result['status'] in errors:
                            status, code, message = errors[result['status']]
                            response = error_response(code, message, rid, status, details=result)
                            response.headers.update(headers)
                            return response
                        if result['status'] != 'applied':
                            raise RuntimeError('Unexpected apply outcome')
                    elif action == 'gc_confirm_batch':
                        result = await asyncio.to_thread(service.confirm_batch, owner, account, data)
                    elif action == 'gc_confirm_candidate':
                        result = service.confirm_candidate(owner, account, request.match_info['candidate'], data)
                    elif action in ('gc_edit_candidate', 'gc_ignore_candidate'):
                        result = service.mutate_candidate(owner, account, request.match_info['candidate'], data,
                                                          ignore=action == 'gc_ignore_candidate')
                    elif action == 'gc_load':
                        if set(data) != {'generation'}:
                            raise ValueError()
                        result = await service.load_events(owner, account, data['generation'])
                    elif action == 'gc_select':
                        if set(data) != {'generation', 'calendarIds'}:
                            raise ValueError()
                        result = await service.select_calendars(owner, account, data['generation'], data['calendarIds'])
                    else:
                        if data:
                            raise ValueError()
                        if action == 'gc_start':
                            start = service.start(owner, hashlib.sha256(bearer.encode()).digest())
                            result = {'authorizationUrl': start.url, 'expiresAt': start.expires_at}
                        else:
                            outcome = await service.disconnect(owner, account)
                            result = {'status': outcome.status,
                                      'recoveryRequired': outcome.revocation == 'recovery_required'}
            response = success_response(result, rid)
        except GoogleCalendarCandidateStale:
            message = ('Список источников изменился или недоступен. Обновите список.'
                       if action == 'gc_linked_sources' else 'Черновик изменился или недоступен. Обновите список.')
            response = error_response('candidate_stale', message, rid, 409)
        except (GoogleCalendarRecoveryRequired, GoogleGrantFenceError):
            response = error_response('recovery_required', 'Подключение требует восстановления.', rid, 409)
        except GoogleOAuthRevokedCredentials:
            response = error_response('reauthorization_required', 'Подключите Google заново.', rid, 409)
        except GoogleOAuthTransientError:
            response = error_response('provider_unavailable', 'Google временно недоступен.', rid, 502)
        except (GoogleCalendarConnectionError, GoogleCalendarStorageError, GoogleCalendarCryptoError,
                GoogleCalendarOAuthStateError, GoogleOAuthError, sqlite3.Error) as exc:
            response = (error_response('internal_error', 'Внутренняя ошибка сервера.', rid, 500)
                        if action in source_actions and isinstance(exc, sqlite3.Error)
                        else error_response('connection_unavailable', 'Операция недоступна.', rid, 409))
        except (ValueError, TypeError):
            response = (error_response('internal_error', 'Внутренняя ошибка сервера.', rid, 500)
                        if action == 'gc_linked_sources'
                        else error_response('validation_error', 'Некорректный запрос.', rid, 400))
        except web.HTTPException as exc:
            if action not in source_actions:
                raise
            response = (error_response('internal_error', 'Внутренняя ошибка сервера.', rid, 500)
                        if action == 'gc_linked_sources'
                        else error_response('validation_error', 'Некорректный запрос.', rid, exc.status))
        except Exception:
            if action not in source_actions:
                raise
            response = error_response('internal_error', 'Внутренняя ошибка сервера.', rid, 500)
        response.headers.update(headers)
        return response

    async def handle(request):
        response = await execute(request)
        if request.match_info.route.name == 'gc_callback' and 'text/html' in request.headers.get('Accept', ''):
            # Fixed return document: never echo code, state, provider text, identity or credentials.
            import base64
            import json
            script = "history.replaceState(null,'',location.pathname);"
            digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
            payload = json.loads(response.text)
            result = payload.get('data', {}).get('status')
            code = payload.get('error', {}).get('code')
            title = ('Google Calendar подключён' if result == 'connected' else
                     'Подключение отменено' if result == 'denied' else
                     'Требуется восстановление' if code == 'recovery_required' else
                     'Подключение не завершено')
            body = ('<!doctype html><html lang="ru"><meta charset="utf-8">'
                    '<meta name="viewport" content="width=device-width,initial-scale=1">'
                    '<title>Google Calendar — Guide OS</title><body><main><h1>' + title + '</h1>'
                    '<p>Вернитесь в окно Mini App и нажмите «Я вернулся — проверить подключение».</p>'
                    '<p>Если вы открыли эту страницу в отдельной вкладке, её можно закрыть.</p>'
                    '<p>Готовность подключения проверяется в Mini App. Новый OAuth и отзыв разрешений '
                    'в Google Account не снимают существующую блокировку восстановления.</p>'
                    '</main><script>' + script + '</script></body></html>')
            response = web.Response(text=body, status=response.status, content_type='text/html', headers={
                'Content-Security-Policy': "default-src 'none'; script-src 'sha256-" + digest + "'; "
                                           "frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
                'X-Content-Type-Options': 'nosniff',
            })
        response.headers.update({'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'})
        return response

    prefix = '/app/v1/google-calendar'
    app.router.add_route('GET', prefix + '/integration-data/accounts', handle_integration_data,
                         name='gc_deletion_accounts')
    app.router.add_route('POST', prefix + '/accounts/{account}/delete-integration-data',
                         handle_integration_data, name='gc_delete_integration_data')
    for method, path, name in (
        ('POST', '/oauth/start', 'gc_start'), ('GET', '/oauth/callback', 'gc_callback'),
        ('GET', '/connections', 'gc_status'), ('GET', '/accounts/{account}/calendars', 'gc_calendars'),
        ('PUT', '/accounts/{account}/calendars', 'gc_select'),
        ('POST', '/accounts/{account}/disconnect', 'gc_disconnect'),
        ('POST', '/accounts/{account}/load', 'gc_load'),
        ('GET', '/accounts/{account}/sources', 'gc_linked_sources'),
        ('GET', '/accounts/{account}/sources/{source}/review', 'gc_source_review'),
        ('POST', '/accounts/{account}/sources/{source}/apply', 'gc_source_apply'),
        ('POST', '/accounts/{account}/candidates/confirm-batch', 'gc_confirm_batch'),
        ('GET', '/accounts/{account}/candidates', 'gc_candidates'),
        ('GET', '/accounts/{account}/candidates/{candidate}', 'gc_candidate'),
        ('PUT', '/accounts/{account}/candidates/{candidate}', 'gc_edit_candidate'),
        ('POST', '/accounts/{account}/candidates/{candidate}/ignore', 'gc_ignore_candidate'),
        ('POST', '/accounts/{account}/candidates/{candidate}/confirm', 'gc_confirm_candidate'),
    ):
        app.router.add_route(method, prefix + path, handle, name=name)
