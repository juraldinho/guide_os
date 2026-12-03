"""GC3c route tests: real router/auth/storage, fake Google transport, no sockets."""
import asyncio
import json
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from multidict import CIMultiDict

from database import db, google_calendar_queries as q
from database.queries import register_user, create_tour
from services.google_calendar_oauth_client import GoogleCalendarOAuthClient
from services.google_calendar_connection_service import GoogleCalendarConnectionService
from services.miniapp_api_settings import MiniAppApiSettings
from web_api.auth import create_miniapp_session, revoke_miniapp_session
from test_google_calendar_oauth_provider import config, token, Response, Transport


class HookTransport(Transport):
    hook = None

    async def request(self, *args, **kwargs):
        hook, self.hook = self.hook, None
        if hook:
            await hook()
        return await super().request(*args, **kwargs)


@pytest.fixture
def api(monkeypatch):
    import aiohttp
    monkeypatch.setattr(aiohttp.ClientSession, 'request', lambda *a, **kw: pytest.fail('Live Google forbidden'))
    from web_api.app import register_google_calendar_routes
    for owner in (101, 202):
        register_user(owner)
    now = int(time.time())
    from dataclasses import replace
    cfg = replace(config(), redirect_uri='https://staging.example.invalid/app/v1/google-calendar/oauth/callback')
    transport = HookTransport()
    provider = GoogleCalendarOAuthClient(cfg, transport=transport, clock=lambda: now)
    service = GoogleCalendarConnectionService(cfg, provider, clock=lambda: now)
    app = web.Application()
    app['miniapp_settings'] = MiniAppApiSettings(enabled=True)
    register_google_calendar_routes(app, google_settings=cfg, provider=provider, clock=lambda: now)
    sessions = {owner: create_miniapp_session(owner, 3600)[0] for owner in (101, 202)}

    async def call(method, path, data=None, owner=101, auth=True, raw_headers=None):
        headers = CIMultiDict(raw_headers or {})
        if auth:
            headers['Authorization'] = 'Bearer ' + sessions[owner]
        headers['Content-Type'] = 'application/json'
        req = make_mocked_request(method, '/app/v1/google-calendar' + path, headers=headers, app=app)
        req._read_bytes = json.dumps(data if data is not None else {}).encode()
        match = await app.router.resolve(req)
        match.add_app(app)
        req._match_info = match
        try:
            response = await match.handler(req)
        except web.HTTPException as exc:
            return exc.status, {}
        if response.content_type == 'text/html':
            return response.status, {'html': response.text, 'headers': dict(response.headers)}
        return response.status, json.loads(response.text)

    return call, transport, service, sessions, app


def run(coro):
    return asyncio.run(coro)


async def connect(api, owner=101):
    call, transport, _, _, _ = api
    status, data = await call('POST', '/oauth/start', owner=owner)
    assert status == 200
    state = parse_qs(urlsplit(data['data']['authorizationUrl']).query)['state'][0]
    transport.results.extend([Response(token()), Response({'id': 'account'})])
    status, data = await call('GET', '/oauth/callback?state=' + state + '&code=synthetic', auth=False)
    assert status == 200 and data['data']['status'] == 'connected'
    return state


def calendar_page(identifier='cal', **extra):
    return Response(dict(items=[{'id': identifier, 'summary': 'Calendar', 'timeZone': 'Asia/Tashkent',
                                'accessRole': 'owner'}], **extra))


def test_connection_owned_status_and_calendar_selection(api):
    async def scenario():
        call, transport, _, _, _ = api
        state = await connect(api)
        status, result = await call('GET', '/connections')
        assert status == 200 and result['data']['connections'][0]['ready']
        assert (await call('GET', '/connections', owner=202))[1]['data']['connections'] == []
        transport.results.append(calendar_page())
        status, result = await call('GET', '/accounts/account/calendars')
        assert status == 200
        item = result['data']['calendars'][0]
        assert item == {'id': 'cal', 'title': 'Calendar', 'timezone': 'Asia/Tashkent', 'selected': False}
        generation = result['data']['generation']
        transport.results.append(calendar_page())
        status, result = await call('PUT', '/accounts/account/calendars',
                                    {'generation': generation, 'calendarIds': ['cal']})
        assert status == 200 and result['data']['selectedCalendarIds'] == ['cal']
        assert (await call('GET', '/oauth/callback?state=' + state + '&code=x', auth=False))[0] == 409
        assert all('revoke' not in url for _, url, _ in transport.calls)
    run(scenario())


@pytest.mark.parametrize('method,path,data', [
    ('GET', '/connections', None), ('POST', '/oauth/start', {}),
    ('GET', '/accounts/account/calendars', None),
    ('PUT', '/accounts/account/calendars', {'generation': 1, 'calendarIds': []}),
    ('POST', '/accounts/account/disconnect', {}),
])
def test_auth_required(api, method, path, data):
    assert run(api[0](method, path, data, auth=False))[0] == 401
    assert not api[1].calls


@pytest.mark.parametrize('method,path,data', [
    ('POST', '/oauth/start', {'user_id': 202}),
    ('POST', '/accounts/account/disconnect', {'revoke': True}),
    ('POST', '/accounts/account/disconnect?revoke=true', {}),
    ('PUT', '/accounts/account/calendars', {'user_id': 202, 'generation': 1, 'calendarIds': []}),
])
def test_no_identity_or_revoke_options(api, method, path, data):
    assert run(api[0](method, path, data))[0] == 400
    assert not api[1].calls


@pytest.mark.parametrize('method', ['GET', 'POST', 'PUT', 'DELETE'])
def test_remote_revocation_and_recovery_routes_absent(api, method):
    for suffix in ('/revoke', '/recover', '/accounts/account/revoke', '/accounts/account/recovery'):
        assert run(api[0](method, suffix))[0] == 404
    assert not api[1].calls


def test_cross_owner_denial(api):
    async def scenario():
        await connect(api)
        call, transport, _, _, _ = api
        before = len(transport.calls)
        for method, suffix, body in [('GET', '/calendars', None), ('POST', '/disconnect', {}),
                                     ('PUT', '/calendars', {'generation': 1, 'calendarIds': []})]:
            assert (await call(method, '/accounts/account' + suffix, body, owner=202))[0] == 409
        assert len(transport.calls) == before
        assert (await call('GET', '/connections'))[1]['data']['connections'][0]['ready']
    run(scenario())


def test_disconnect_purge_stale_writes_and_new_oauth(api):
    async def scenario():
        await connect(api)
        call, transport, _, _, _ = api
        group = create_tour(101, '2030-01-01', 'Retained', 'confirmed', 'unpaid', 10)
        def seed(conn):
            state = q.get_connection_state(conn, 101, 'account')
            gen = state['generation']
            q.upsert_calendar(conn, 101, 'account', gen, 'cal', selected=True, timezone_name='Asia/Tashkent')
            occurrence = q.upsert_source(conn, 101, 'account', gen, 'cal', 'event', 'r1')
            q.store_candidate(conn, 101, 'account', gen, 'cal', occurrence, 'r1',
                              source_snapshot={}, draft_content={})
            return gen, occurrence
        gen, occurrence = db.run_write_with_retry(seed)
        _, start = await call('POST', '/oauth/start')
        stale = parse_qs(urlsplit(start['data']['authorizationUrl']).query)['state'][0]
        count = len(transport.calls)
        assert (await call('POST', '/accounts/account/disconnect', {}))[0] == 200
        assert len(transport.calls) == count
        with db.get_db_connection() as conn:
            assert q.get_credentials(conn, 101, 'account') is None
            assert q.get_candidate(conn, 101, 'account', 'cal', occurrence) is None
            assert q.get_source(conn, 101, 'account', 'cal', occurrence)
            assert conn.execute('SELECT 1 FROM tours WHERE id=?', (group,)).fetchone()
        with pytest.raises(q.GoogleCalendarStorageError):
            db.run_write_with_retry(lambda c: q.upsert_calendar(c, 101, 'account', gen, 'late',
                                                                selected=True, timezone_name='UTC'))
        assert (await call('GET', '/oauth/callback?state=' + stale + '&code=x', auth=False))[0] == 409
        await connect(api)
        assert (await call('GET', '/connections'))[1]['data']['connections'][0]['ready']
    run(scenario())


def test_existing_fence_blocks_reconnect_and_survives_local_disconnect(api):
    async def scenario():
        await connect(api)
        call, transport, _, _, _ = api
        key = q.google_grant_key('account')
        db.run_write_with_retry(lambda c: q.begin_grant_revocation(c, key, b'o' * 32, 1))
        status = (await call('GET', '/connections'))[1]['data']['connections'][0]
        assert status['status'] == 'recovery_required' and not status['ready']
        assert (await call('GET', '/accounts/account/calendars'))[0] == 409
        assert (await call('POST', '/accounts/account/disconnect', {}))[1]['data']['recoveryRequired']
        _, start = await call('POST', '/oauth/start')
        state = parse_qs(urlsplit(start['data']['authorizationUrl']).query)['state'][0]
        transport.results.extend([Response(token()), Response({'id': 'account'})])
        status, result = await call('GET', '/oauth/callback?state=' + state + '&code=x', auth=False)
        assert status == 409 and result['error']['code'] == 'recovery_required'
        with db.get_db_connection() as conn:
            assert q.get_grant_fence(conn, key)['phase'] == 'not_dispatched'
            assert q.get_credentials(conn, 101, 'account') is None
        assert all('revoke' not in url for _, url, _ in transport.calls)
    run(scenario())


def test_calendar_response_after_disconnect_cannot_publish(api):
    async def scenario():
        await connect(api)
        call, transport, service, _, _ = api
        async def disconnect():
            await service.disconnect(101, 'account')
        transport.hook = disconnect
        transport.results.append(calendar_page())
        assert (await call('GET', '/accounts/account/calendars'))[0] == 409
        with db.get_db_connection() as conn:
            assert q.list_calendars(conn, 101, 'account') == []
    run(scenario())


def test_callback_requires_original_session_still_live(api):
    async def scenario():
        call, transport, _, sessions, _ = api
        _, data = await call('POST', '/oauth/start')
        state = parse_qs(urlsplit(data['data']['authorizationUrl']).query)['state'][0]
        revoke_miniapp_session(sessions[101])
        assert (await call('GET', '/oauth/callback?state=' + state + '&code=x', auth=False))[0] == 409
        assert not transport.calls
    run(scenario())


def test_callback_session_revoked_during_exchange(api):
    async def scenario():
        call, transport, _, sessions, _ = api
        _, data = await call('POST', '/oauth/start')
        state = parse_qs(urlsplit(data['data']['authorizationUrl']).query)['state'][0]
        async def logout():
            revoke_miniapp_session(sessions[101])
        transport.hook = logout
        transport.results.extend([Response(token()), Response({'id': 'account'})])
        assert (await call('GET', '/oauth/callback?state=' + state + '&code=x', auth=False))[0] == 409
        with db.get_db_connection() as conn:
            assert q.get_credentials(conn, 101, 'account') is None
    run(scenario())


def test_disabled_and_invalid_config_fail_closed(api, monkeypatch):
    from web_api.app import create_miniapp_api_app
    from services.google_calendar_settings import GoogleCalendarSettings, GoogleCalendarSettingsError
    app = create_miniapp_api_app(MiniAppApiSettings(), google_settings=GoogleCalendarSettings())
    assert any(r.name == 'gc_start' for r in app.router.routes())
    monkeypatch.setenv('GOOGLE_CALENDAR_INTEGRATION_ENABLED', 'true')
    monkeypatch.delenv('GOOGLE_CALENDAR_CLIENT_SECRET', raising=False)
    with pytest.raises(GoogleCalendarSettingsError):
        create_miniapp_api_app(MiniAppApiSettings())


def test_calendar_pagination_is_fixed_readonly_and_selection_explicit(api):
    async def scenario():
        await connect(api)
        call, transport, _, _, _ = api
        transport.results.extend([calendar_page('cal1', nextPageToken='page2'), calendar_page('cal2')])
        status, result = await call('GET', '/accounts/account/calendars')
        assert status == 200 and len(result['data']['calendars']) == 2
        assert not any(c['selected'] for c in result['data']['calendars'])
        for method, url, kwargs in transport.calls[-2:]:
            assert method == 'GET' and url == 'https://www.googleapis.com/calendar/v3/users/me/calendarList'
            assert kwargs['allow_redirects'] is False
            assert kwargs['headers']['Authorization'].startswith('Bearer ')
            assert 'access_token' not in kwargs['params']
        assert transport.calls[-1][2]['params']['pageToken'] == 'page2'
    run(scenario())


@pytest.mark.parametrize('last', [Response({'error': 'busy'}, status=503),
                                 Response({'items': [], 'nextPageToken': 'same'}),
                                 Response({'items': [{'id': 'bad'}]})])
def test_incomplete_calendar_listing_never_publishes(api, last):
    async def scenario():
        await connect(api)
        call, transport, _, _, _ = api
        transport.results.extend([calendar_page(nextPageToken='same'), last])
        status, result = await call('GET', '/accounts/account/calendars')
        assert status in (409, 502)
        with db.get_db_connection() as conn:
            assert q.list_calendars(conn, 101, 'account') == []
        assert 'synthetic-access' not in json.dumps(result)
    run(scenario())


def test_fence_during_calendar_listing_blocks_publication(api):
    async def scenario():
        await connect(api)
        call, transport, _, _, _ = api
        async def fence():
            db.run_write_with_retry(lambda c: q.begin_grant_revocation(c, q.google_grant_key('account'), b'f'*32, 1))
        transport.hook = fence
        transport.results.append(calendar_page())
        assert (await call('GET', '/accounts/account/calendars'))[0] == 409
        with db.get_db_connection() as conn:
            assert q.list_calendars(conn, 101, 'account') == []
    run(scenario())


def test_missing_and_stale_selection_cannot_change_selection(api):
    async def scenario():
        await connect(api)
        call, transport, _, _, _ = api
        for generation, ids, expected in [(True, [], 400), (1, ['cal', 'cal'], 400)]:
            assert (await call('PUT', '/accounts/account/calendars',
                               {'generation': generation, 'calendarIds': ids}))[0] == expected
        transport.results.append(calendar_page())
        assert (await call('PUT', '/accounts/account/calendars',
                           {'generation': -1, 'calendarIds': ['cal']}))[0] == 409
        transport.results.append(calendar_page())
        assert (await call('PUT', '/accounts/account/calendars',
                           {'generation': 1, 'calendarIds': ['foreign']}))[0] == 400
        with db.get_db_connection() as conn:
            assert not any(r['selected'] for r in q.list_calendars(conn, 101, 'account'))
    run(scenario())


def test_callback_cannot_rebind_to_other_session(api):
    async def scenario():
        call, transport, _, _, _ = api
        _, data = await call('POST', '/oauth/start')
        state = parse_qs(urlsplit(data['data']['authorizationUrl']).query)['state'][0]
        transport.results.extend([Response(token()), Response({'id': 'account'})])
        assert (await call('GET', '/oauth/callback?state=' + state + '&code=x', owner=202))[0] == 200
        assert (await call('GET', '/connections', owner=202))[1]['data']['connections'] == []
        assert len((await call('GET', '/connections'))[1]['data']['connections']) == 1
    run(scenario())


def test_google_callback_accepts_provider_metadata_and_validates_issuer(api):
    async def scenario():
        call, transport, _, _, _ = api
        _, started = await call('POST', '/oauth/start')
        state = parse_qs(urlsplit(started['data']['authorizationUrl']).query)['state'][0]
        callback = '/oauth/callback?state=' + state + '&code=synthetic'
        for invalid in ('&iss=https://other.invalid', '&iss=', '&code=another',
                        '&state=another', '&error=access_denied',
                        '&iss=https://accounts.google.com&iss=https://accounts.google.com'):
            status, data = await call('GET', callback + invalid, auth=False)
            assert (status, data['error']['code']) == (400, 'validation_error')
        assert not transport.calls

        transport.results.extend([Response(token()), Response({'id': 'account'})])
        metadata = '&iss=https%3A%2F%2Faccounts.google.com&hd=example.invalid&extra=opaque'
        status, data = await call('GET', callback + metadata, auth=False)
        assert status == 200 and data['data']['status'] == 'connected'
        assert len(transport.calls) == 2
        assert (await call('GET', callback + metadata, auth=False))[0] == 409
        assert len(transport.calls) == 2
    run(scenario())


def test_denied_callback_burns_state_without_provider_call(api):
    async def scenario():
        call, transport, _, _, _ = api
        _, data = await call('POST', '/oauth/start')
        state = parse_qs(urlsplit(data['data']['authorizationUrl']).query)['state'][0]
        status, result = await call('GET', '/oauth/callback?state=' + state + '&error=access_denied', auth=False)
        assert status == 200 and result['data']['status'] == 'denied'
        assert (await call('GET', '/oauth/callback?state=' + state + '&code=x', auth=False))[0] == 409
        assert not transport.calls
    run(scenario())


def test_default_access_log_does_not_emit_callback_query(api, caplog):
    import logging
    logger = logging.getLogger('aiohttp.access')
    with caplog.at_level(logging.INFO, logger='aiohttp.access'):
        logger.info('GET /app/v1/google-calendar/oauth/callback?code=synthetic-sensitive&state=secret')
        logger.info('GET /health')
    assert 'synthetic-sensitive' not in caplog.text and '/health' in caplog.text


def test_real_http_registration_disabled_and_cache_headers(monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer
    from web_api.app import create_miniapp_api_app
    from services.google_calendar_settings import GoogleCalendarSettings
    async def scenario():
        app = create_miniapp_api_app(MiniAppApiSettings(enabled=True), google_settings=GoogleCalendarSettings())
        register_user(101)
        session, _ = create_miniapp_session(101, 3600)
        async with TestClient(TestServer(app)) as client:
            response = await client.post('/app/v1/google-calendar/oauth/start', json={},
                                         headers={'Authorization': 'Bearer ' + session})
            assert response.status == 503
            assert (await response.json())['error']['code'] == 'integration_disabled'
            response = await client.get('/app/v1/google-calendar/connections')
            assert response.status == 401
    run(scenario())


def test_expired_access_refreshes_before_calendar_listing(api):
    from dataclasses import replace
    async def scenario():
        await connect(api)
        call, transport, service, _, _ = api
        snapshot = service._snapshot(101, 'account')
        payload = service._cipher.decrypt(snapshot.ciphertext, service._context(101, 'account'),
                                          key_version=snapshot.key_version)
        encrypted = service._cipher.encrypt(replace(payload, expires_at=int(time.time()) - 60),
                                             service._context(101, 'account'))
        db.run_write_with_retry(lambda c: q.store_credentials(c, 101, 'account', snapshot.generation,
                                 encrypted.ciphertext, encrypted.key_version, snapshot.grant_epoch))
        transport.results.extend([Response(token()), Response({'id': 'account'}), calendar_page()])
        assert (await call('GET', '/accounts/account/calendars'))[0] == 200
        assert transport.calls[-3][2]['data']['grant_type'] == 'refresh_token'
        assert (await call('GET', '/connections'))[1]['data']['connections'][0]['ready']
    run(scenario())


def test_corrupt_credentials_are_not_effectively_ready_but_local_purge_works(api):
    async def scenario():
        await connect(api)
        call, transport, service, _, _ = api
        snapshot = service._snapshot(101, 'account')
        db.run_write_with_retry(lambda c: q.store_credentials(c, 101, 'account', snapshot.generation,
                                                               b'corrupt', 'v1', snapshot.grant_epoch))
        result = (await call('GET', '/connections'))[1]['data']['connections'][0]
        assert not result['ready'] and result['status'] == 'reauthorization_required'
        before = len(transport.calls)
        assert (await call('POST', '/accounts/account/disconnect', {}))[0] == 200
        assert len(transport.calls) == before
    run(scenario())


def test_registration_is_idempotent_and_does_not_add_cleanup_handlers(api):
    from web_api.app import register_google_calendar_routes
    app = api[4]
    route_count, cleanup_count = len(list(app.router.routes())), len(app.on_cleanup)
    register_google_calendar_routes(app)
    assert len(list(app.router.routes())) == route_count
    assert len(app.on_cleanup) == cleanup_count


@pytest.mark.parametrize('outcome', ['connected', 'denied', 'recovery_required', 'invalid'])
def test_browser_callback_return_is_sanitized_and_keeps_fences(api, outcome):
    async def scenario():
        call, transport, _, _, _ = api
        _, started = await call('POST', '/oauth/start')
        state = parse_qs(urlsplit(started['data']['authorizationUrl']).query)['state'][0]
        if outcome == 'recovery_required':
            db.run_write_with_retry(lambda c: q.begin_grant_revocation(c, q.google_grant_key('account'), b'h'*32, 1))
        if outcome == 'invalid':
            state = 'invalid-sensitive-state'
        elif outcome != 'denied':
            transport.results.extend([Response(token()), Response({'id': 'account'})])
        query = '&error=access_denied' if outcome == 'denied' else '&code=synthetic-sensitive-code'
        status, result = await call('GET', '/oauth/callback?state=' + state + query, auth=False,
                                    raw_headers={'Accept': 'text/html,application/xhtml+xml'})
        assert status == (200 if outcome in ('connected', 'denied') else 409)
        html, headers = result['html'], result['headers']
        assert 'Вернитесь в окно Mini App' in html
        assert 'history.replaceState' in html
        for sensitive in (state, 'synthetic-sensitive-code', 'synthetic-access', 'synthetic-refresh',
                          'invalid-sensitive-state', 'authorizationUrl', 'session_token'):
            assert sensitive not in html
        assert headers['Cache-Control'] == 'no-store'
        assert headers['Referrer-Policy'] == 'no-referrer'
        assert "default-src 'none'" in headers['Content-Security-Policy']
        assert "script-src 'sha256-" in headers['Content-Security-Policy']
        assert headers['X-Content-Type-Options'] == 'nosniff'
        assert '<iframe' not in html and 'postMessage' not in html
        if outcome == 'recovery_required':
            assert 'Требуется восстановление' in html
            with db.get_db_connection() as conn:
                assert q.get_grant_fence(conn, q.google_grant_key('account'))['phase'] == 'not_dispatched'
                assert q.get_credentials(conn, 101, 'account') is None
    run(scenario())
