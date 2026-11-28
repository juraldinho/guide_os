"""GC10b2 lifecycle checks. No live provider, listener or Telegram calls."""
import asyncio
import base64
from dataclasses import replace
import json

from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from database import db
from database.queries import register_user
from services import google_calendar_connection_service as connection
from services import google_calendar_oauth_client as oauth
from services.google_calendar_settings import GoogleCalendarSettings, GoogleCalendarSettingsError
from services.guide_shop_link_provider import start_guide_shop_link_provider
from services.miniapp_api_settings import MiniAppApiSettings, MiniAppApiSettingsError
from test_google_calendar_connection_service import stack
from test_google_calendar_loading import select_seed
from test_google_calendar_oauth_provider import config
from web_api.app import create_miniapp_api_app, register_google_calendar_routes, register_miniapp_api_on_app, start_miniapp_api
from web_api.auth import create_miniapp_session


def google_config(base=None):
    return replace(base or config(), redirect_uri='https://staging.example.invalid/app/v1/google-calendar/oauth/callback')


def google_values():
    cfg = google_config()
    return {
        'APP_ENV': cfg.app_env,
        'GOOGLE_CALENDAR_INTEGRATION_ENABLED': 'true',
        'GOOGLE_CALENDAR_CLIENT_ID': cfg.client_id,
        'GOOGLE_CALENDAR_CLIENT_SECRET': cfg.client_secret,
        'GOOGLE_CALENDAR_REDIRECT_URI': cfg.redirect_uri,
        'GOOGLE_CALENDAR_ENCRYPTION_ACTIVE_KEY_VERSION': cfg.active_key_version,
        'GOOGLE_CALENDAR_ENCRYPTION_KEYRING': json.dumps({
            version: base64.b64encode(key).decode() for version, key in cfg.keyring
        }),
    }


@pytest.fixture
def probe(monkeypatch):
    register_user(101)
    events, providers, workers = [], [], []
    behavior = {'fail_create': False, 'fail_task': False}

    class Provider(oauth.GoogleCalendarOAuthClient):
        def __init__(self, settings, *, clock=None):
            super().__init__(settings, clock=clock)
            providers.append(self)
            events.append(('client_created', self))

        def authorization_url(self, issued):
            events.append(('route_used_client', self))
            return super().authorization_url(issued)

        async def close(self):
            events.append(('client_closed', self))
            await super().close()

    class Worker:
        def __init__(self, service, miniapp):
            if behavior['fail_create']:
                raise RuntimeError('synthetic constructor failure')
            self.provider = service._provider
            self.miniapp = miniapp
            self.stop = asyncio.Event()
            self.task = None
            self.started = asyncio.Event()
            workers.append(self)

        def start(self):
            with db.get_db_connection() as conn:
                conn.execute('SELECT 1 FROM google_calendar_schedule LIMIT 1')
            self.task = asyncio.create_task(self.run())
            return self.task

        async def run(self):
            events.append(('worker_started', self.provider))
            self.started.set()
            try:
                if behavior['fail_task']:
                    raise RuntimeError('private token and calendar payload')
                await self.stop.wait()
            finally:
                events.append(('worker_exited', self.provider))

        async def shutdown(self):
            events.append(('stop_requested', self.provider))
            self.stop.set()
            if self.task:
                await asyncio.gather(self.task, return_exceptions=True)
            return True

    monkeypatch.setattr(oauth, 'GoogleCalendarOAuthClient', Provider)
    monkeypatch.setattr(connection, 'GoogleCalendarSyncWorker', Worker)
    async def no_provider_io(*args, **kwargs):
        pytest.fail('No live Google requests')
    monkeypatch.setattr(oauth.GoogleCalendarOAuthClient, '_request', no_provider_io)
    return events, providers, workers, behavior


async def request(app, method, path, *, headers=None):
    req = make_mocked_request(method, path, headers={'Content-Type': 'application/json', **(headers or {})}, app=app)
    match = await app.router.resolve(req)
    match.add_app(app)
    req._match_info = match
    req._read_bytes = b'{}'
    return await match.handler(req)


def test_disabled_integration_starts_without_credentials_or_resources(probe):
    events, providers, workers, _ = probe
    async def scenario():
        app = create_miniapp_api_app(MiniAppApiSettings(enabled=True), google_settings=GoogleCalendarSettings())
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            session, _ = create_miniapp_session(101, 3600)
            res = await request(app, 'POST', '/app/v1/google-calendar/oauth/start',
                                headers={'Authorization': 'Bearer ' + session})
            assert res.status == 503 and (json.loads(res.body))['error']['code'] == 'integration_disabled'
            assert (await request(app, 'GET', '/health')).status == 200
        finally:
            await runner.cleanup()
        assert not events and not providers and not workers
    asyncio.run(scenario())


def test_enabled_starts_one_worker_and_routes_share_the_owned_client(probe):
    events, providers, workers, _ = probe
    async def scenario():
        settings = MiniAppApiSettings(enabled=True, allowlist=frozenset({101}))
        cfg = google_config()
        app = create_miniapp_api_app(settings, google_settings=cfg)
        register_miniapp_api_on_app(app, settings, google_settings=cfg)
        register_google_calendar_routes(app, google_settings=cfg)
        assert not providers and not workers and len(app.cleanup_ctx) == 1
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            await app.startup()  # Even a second startup signal cannot create another worker.
            [client], [sync_worker] = providers, workers
            await sync_worker.started.wait()
            assert sync_worker.miniapp is settings and sync_worker.provider is client
            session, _ = create_miniapp_session(101, 3600)
            res = await request(app, 'POST', '/app/v1/google-calendar/oauth/start',
                                headers={'Authorization': 'Bearer ' + session})
            assert res.status == 200
            assert ('route_used_client', client) in events
        finally:
            await runner.cleanup()
            await runner.cleanup()
        assert [event for event, _ in events] == [
            'client_created', 'worker_started', 'route_used_client', 'stop_requested', 'worker_exited', 'client_closed',
        ]
        assert sync_worker.task.done()
    asyncio.run(scenario())


def test_separate_apps_are_isolated_and_injected_client_is_not_closed(probe):
    events, providers, workers, _ = probe
    async def scenario():
        cfg = google_config()
        settings = MiniAppApiSettings(enabled=True)
        borrowed = oauth.GoogleCalendarOAuthClient(cfg)
        first = web.Application()
        first['miniapp_settings'] = settings
        register_google_calendar_routes(first, google_settings=cfg, provider=borrowed)
        second = create_miniapp_api_app(settings, google_settings=cfg)
        runners = [web.AppRunner(app) for app in (first, second)]
        for runner in runners:
            await runner.setup()
        try:
            await asyncio.gather(*(entry.started.wait() for entry in workers))
            assert len(providers) == len(workers) == 2
            assert workers[0].provider is borrowed and workers[1].provider is providers[1]
            await runners[0].cleanup()
            assert workers[0].task.done() and not workers[1].task.done()
            assert ('client_closed', borrowed) not in events
        finally:
            for runner in runners:
                await runner.cleanup()
        assert ('client_closed', providers[1]) in events
        assert ('client_closed', borrowed) not in events
        await borrowed.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('failure', ['worker_create', 'later_startup', 'listener'])
def test_startup_failure_closes_acquired_client_after_any_started_worker(probe, monkeypatch, failure):
    import web_api.app as app_module
    events, providers, workers, behavior = probe
    real_builder = app_module.create_miniapp_api_app

    def builder(*args, **kwargs):
        app = real_builder(*args, **kwargs)
        if failure == 'later_startup':
            async def fail(_app):
                await workers[0].started.wait()
                raise RuntimeError('synthetic startup failure')
            app.on_startup.append(fail)
        return app

    class Site:
        def __init__(self, *args):
            pass

        async def start(self):
            await workers[0].started.wait()
            raise RuntimeError('synthetic listener failure')

    if failure == 'worker_create':
        behavior['fail_create'] = True
    monkeypatch.setattr(app_module, 'create_miniapp_api_app', builder)
    monkeypatch.setattr(app_module.web, 'TCPSite', Site)
    with pytest.raises(RuntimeError, match='synthetic'):
        asyncio.run(start_miniapp_api(dict(google_values(), MINI_APP_API_ENABLED='true')))
    [client] = providers
    assert events.count(('client_closed', client)) == 1
    if failure == 'worker_create':
        assert not workers
    else:
        assert workers[0].task.done()
        assert events.index(('worker_exited', client)) < events.index(('client_closed', client))


def test_unexpected_worker_exit_is_visible_and_http_stays_up(probe, caplog):
    _, _, workers, behavior = probe
    behavior['fail_task'] = True
    async def scenario():
        app = create_miniapp_api_app(MiniAppApiSettings(enabled=True), google_settings=google_config())
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            await asyncio.gather(workers[0].task, return_exceptions=True)
            assert 'synchronization worker failed' in caplog.text
            assert 'private token' not in caplog.text and 'calendar payload' not in caplog.text
            assert (await request(app, 'GET', '/health')).status == 200
        finally:
            await runner.cleanup()
    asyncio.run(scenario())


@pytest.mark.parametrize('defer_close', [False, True])
def test_runtime_waits_for_cancelled_inflight_worker_before_closing_client(stack, probe, monkeypatch, defer_close):
    select_seed(stack, ('cal', 'next'))
    events, providers, _, _ = probe
    real_worker = _REAL_WORKER
    async def scenario():
        entered, cancelling, finish, closed = (asyncio.Event() for _ in range(4))
        dispatch = []
        original_close = oauth.GoogleCalendarOAuthClient.close

        async def close(self):
            await original_close(self)
            closed.set()

        async def synchronize(owner, account, gen, calendar, *, max_pages):
            dispatch.append(calendar)
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cancelling.set()
                await finish.wait()
                events.append(('inflight_exited', providers[0]))

        class ImmediateShutdownWorker(real_worker):
            def __init__(self, service, miniapp):
                super().__init__(service, miniapp, synchronize=synchronize)

            async def shutdown(self):
                return await super().shutdown(timeout=0)

        monkeypatch.setattr(oauth.GoogleCalendarOAuthClient, 'close', close)
        monkeypatch.setattr(connection, 'GoogleCalendarSyncWorker', ImmediateShutdownWorker)
        app = create_miniapp_api_app(MiniAppApiSettings(enabled=True), google_settings=google_config(stack[3]),
                                    clock=lambda: stack[4]['now'])
        runner = web.AppRunner(app)
        await runner.setup()
        await asyncio.wait_for(entered.wait(), timeout=3)
        cleanup = asyncio.create_task(runner.cleanup())
        try:
            await asyncio.wait_for(cancelling.wait(), timeout=3)
            assert not closed.is_set()
            if defer_close:
                await asyncio.wait_for(cleanup, timeout=3)
                assert not closed.is_set()
            else:
                assert not cleanup.done()
        finally:
            finish.set()
            await asyncio.wait_for(cleanup, timeout=3)
            await asyncio.wait_for(closed.wait(), timeout=3)
        assert dispatch == ['cal']
        assert events.index(('inflight_exited', providers[0])) < events.index(('client_closed', providers[0]))
    asyncio.run(scenario())


_REAL_WORKER = connection.GoogleCalendarSyncWorker


def _combined_values():
    pem = Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode()
    return {
        **google_values(),
        'GUIDESHOP_LINK_PROVIDER_ENABLED': 'true',
        'GUIDESHOP_LINK_PROVIDER_STAGING_ENABLED': 'true',
        'GUIDESHOP_LINK_PROVIDER_HOST': '0.0.0.0',
        'PORT': '8080',
        'GUIDESHOP_LINK_JWT_PUBLIC_KEYS': json.dumps({'synthetic': pem}),
        'MINI_APP_API_ENABLED': 'true',
        'BOT_TOKEN': 'synthetic-bot-token',
    }


def test_combined_listener_uses_its_explicit_google_settings_and_attached_lifecycle(probe, monkeypatch):
    events, providers, workers, _ = probe
    monkeypatch.setenv('GOOGLE_CALENDAR_INTEGRATION_ENABLED', 'false')
    class Site:
        def __init__(self, *args):
            pass

        async def start(self):
            pass

    monkeypatch.setattr(web, 'TCPSite', Site)
    async def scenario():
        runner = await start_guide_shop_link_provider(_combined_values(), attach_miniapp_api=True)
        await workers[0].started.wait()
        await runner.cleanup()
        [client] = providers
        assert events.index(('worker_exited', client)) < events.index(('client_closed', client))

        # An app without attached Mini App has no Google lifecycle, even with a flag in its values.
        runner = await start_guide_shop_link_provider(_combined_values(), attach_miniapp_api=False)
        await runner.cleanup()
        assert len(providers) == len(workers) == 1
    asyncio.run(scenario())


def test_startup_validates_google_and_preserves_combined_token_gate(probe):
    values = dict(google_values(), MINI_APP_API_ENABLED='true')
    values.pop('GOOGLE_CALENDAR_CLIENT_SECRET')
    with pytest.raises(GoogleCalendarSettingsError):
        asyncio.run(start_miniapp_api(values))
    combined = _combined_values()
    combined.pop('BOT_TOKEN')
    with pytest.raises(MiniAppApiSettingsError, match='BOT_TOKEN'):
        asyncio.run(start_guide_shop_link_provider(combined, attach_miniapp_api=True))
    assert not probe[1] and not probe[2]
