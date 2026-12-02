"""GC11c3b HTTP routes with real session records and isolated SQLite databases."""
import asyncio
import json
import sqlite3
from urllib.parse import quote

import pytest
from aiohttp.test_utils import TestClient, TestServer

from database import db, google_calendar_queries as queries
from database.queries import create_tour, register_user
from services import google_calendar_connection_service as connection
from services.google_calendar_crypto import (
    CredentialContext, CredentialPayload, GoogleCalendarCredentialCipher,
)
from services.google_calendar_settings import GoogleCalendarSettings
from services.miniapp_api_settings import MiniAppApiSettings
from test_google_calendar_runtime import google_config, probe
from web_api.app import create_miniapp_api_app
from web_api.auth import create_miniapp_session, revoke_miniapp_session


PREFIX = '/app/v1/google-calendar'
DISCOVERY = PREFIX + '/integration-data/accounts'
ACCOUNT = 'synthetic-account'
REQUEST_ID = 'synthetic-deletion-http'


def deletion_path(account=ACCOUNT):
    return f'{PREFIX}/accounts/{quote(account, safe="")}/delete-integration-data'


def headers(token):
    return {'Authorization': f'Bearer {token}', 'X-Request-Id': REQUEST_ID}


def make_app(cfg=None, **access):
    return create_miniapp_api_app(MiniAppApiSettings(enabled=True, **access),
                                  google_settings=cfg or GoogleCalendarSettings.from_env({
                                      'GOOGLE_CALENDAR_INTEGRATION_ENABLED': 'false',
                                  }))


def session(owner=101):
    register_user(owner)
    return create_miniapp_session(owner, 3600)[0]


def seed_account(owner=101, account=ACCOUNT, *, disconnected=False, expired=None):
    def write(conn):
        generation = queries.create_connection(conn, owner, account)
        if expired is not None:
            queries.store_credentials(conn, owner, account, generation, expired.ciphertext, expired.key_version)
        if disconnected:
            return queries.disconnect(conn, owner, account, generation)
        return generation

    return db.run_write_with_retry(write)


async def assert_error(response, status, code):
    assert response.status == status
    assert response.headers['Cache-Control'] == 'no-store'
    assert response.headers['Referrer-Policy'] == 'no-referrer'
    body = await response.json()
    assert set(body) == {'error', 'meta'}
    assert body['error']['code'] == code and body['error']['details'] == {}
    return body['error']


@pytest.mark.parametrize('enabled', [True, False])
@pytest.mark.parametrize('disconnected', [True, False])
def test_delete_and_discover_without_provider_requests(probe, monkeypatch, enabled, disconnected):
    _, providers, workers, _ = probe
    token = session()
    account = 'synthetic + account'
    cfg = google_config()
    expired = GoogleCalendarCredentialCipher(cfg).encrypt(
        CredentialPayload('synthetic-expired-token', 'synthetic-refresh-token', expires_at=1),
        CredentialContext(cfg.app_env, 101, account),
    )
    generation = seed_account(account=account, disconnected=disconnected, expired=expired)

    def unexpected(*_args, **_kwargs):
        pytest.fail('Deletion and discovery require no Google client work or credential decryption')

    monkeypatch.setattr(GoogleCalendarCredentialCipher, 'decrypt', unexpected)
    if not enabled:
        monkeypatch.setattr(GoogleCalendarCredentialCipher, '__init__', unexpected)

    async def scenario():
        async with TestClient(TestServer(make_app(cfg if enabled else None))) as client:
            response = await client.get(DISCOVERY, headers=headers(token))
            assert response.status == 200 and response.headers['Cache-Control'] == 'no-store'
            assert (await response.json())['data'] == {'accounts': [{
                'accountId': account, 'status': 'disconnected' if disconnected else 'connected',
                'generation': generation,
            }]}
            response = await client.post(deletion_path(account), headers=headers(token),
                                         json={'generation': generation})
            assert response.status == 200 and response.headers['Cache-Control'] == 'no-store'
            assert await response.json() == {'data': {}, 'meta': {'request_id': REQUEST_ID}}
            response = await client.get(DISCOVERY, headers=headers(token))
            assert (await response.json())['data'] == {'accounts': []}
            if not enabled:
                response = await client.get(PREFIX + '/connections', headers=headers(token))
                await assert_error(response, 503, 'integration_disabled')
        assert len(providers) == len(workers) == int(enabled)

    asyncio.run(scenario())


def test_auth_requires_real_session_and_current_allowlist(probe):
    allowed, excluded = session(), session(202)
    expired = create_miniapp_session(101, 3600, now_timestamp=1)[0]
    revoked = create_miniapp_session(101, 3600)[0]
    revoke_miniapp_session(revoked)
    generation = seed_account()

    async def scenario():
        settings = {'allowlist': frozenset({101}), 'dev_auth': True}
        async with TestClient(TestServer(make_app(**settings))) as client:
            for auth, code, status in (
                ({}, 'auth_required', 401),
                (headers('synthetic-invalid-session'), 'auth_required', 401),
                (headers(expired), 'auth_required', 401),
                (headers(revoked), 'auth_required', 401),
                (headers('dev:101'), 'auth_required', 401),
                ({'X-Dev-User-Id': '101'}, 'auth_required', 401),
                (headers(excluded), 'forbidden', 403),
            ):
                await assert_error(await client.get(DISCOVERY, headers=auth), status, code)
                response = await client.post(deletion_path(), headers=auth, json={'generation': generation})
                await assert_error(response, status, code)
            response = await client.get(DISCOVERY, headers=headers(allowed))
            assert (await response.json())['data']['accounts'][0]['generation'] == generation

    asyncio.run(scenario())


def test_stale_foreign_and_repeat_are_indistinguishable_and_preserve_core_data(probe):
    owner, other = session(), session(202)
    generation = seed_account()
    secondary = seed_account(account='secondary-account')
    shared_grant = seed_account(owner=202)
    foreign_generation = seed_account(owner=202, account='foreign-account')
    create_tour(101, 'Saved source title', 'city', '2027-02-01', '2027-02-02', 'confirmed', income=45)
    db.run_write_with_retry(lambda conn: conn.execute(
        "INSERT INTO daily_tips(user_id, tip_date, amount) VALUES (101,'2027-02-01',11)"))
    grant = queries.google_grant_key(ACCOUNT)
    db.run_write_with_retry(lambda conn: queries.begin_grant_revocation(conn, grant, b'g' * 32, 100))

    def snapshot():
        with db.get_db_connection() as conn:
            return (
                [tuple(row) for row in conn.execute("SELECT * FROM tours")],
                [tuple(row) for row in conn.execute("SELECT * FROM daily_tips")],
                queries.list_connections(conn, 202),
                queries.get_grant_fence(conn, grant),
            )

    before = snapshot()
    auth = {**headers(owner), 'Idempotency-Key': 'synthetic-key'}

    async def scenario():
        async with TestClient(TestServer(make_app())) as client:
            response = await client.get(DISCOVERY, headers=headers(other))
            assert (await response.json())['data']['accounts'] == [
                {'accountId': 'foreign-account', 'status': 'connected', 'generation': foreign_generation},
                {'accountId': ACCOUNT, 'status': 'connected', 'generation': shared_grant},
            ]
            errors = []
            for account, version in ((ACCOUNT, generation + 1), ('foreign-account', foreign_generation),
                                     ('missing-account', generation)):
                res = await client.post(deletion_path(account), headers=auth, json={'generation': version})
                errors.append(await assert_error(res, 409, 'connection_unavailable'))
            response = await client.post(deletion_path(), headers=auth, json={'generation': generation})
            assert response.status == 200
            response = await client.post(deletion_path(), headers=auth, json={'generation': generation})
            errors.append(await assert_error(response, 409, 'connection_unavailable'))
            assert errors.count(errors[0]) == len(errors)
            response = await client.get(DISCOVERY, headers=auth)
            assert (await response.json())['data']['accounts'] == [
                {'accountId': 'secondary-account', 'status': 'connected', 'generation': secondary},
            ]

    asyncio.run(scenario())
    assert snapshot() == before
    with db.get_db_connection() as conn:
        with pytest.raises(queries.GoogleGrantFenceError):
            queries.grant_publication_epoch(conn, ACCOUNT)


def test_rejects_forged_identity_malformed_and_oversized_requests(probe):
    token = session()
    generation = seed_account()

    async def scenario():
        async with TestClient(TestServer(make_app())) as client:
            auth = {**headers(token), 'Content-Type': 'application/json'}
            valid = json.dumps({'generation': generation}).encode()
            for body in (
                b'', b'{', b'[]', b'{}', b'\xff', valid.decode().encode('utf-16'), b'{"generation":null}',
                b'{"generation":true}', b'{"generation":"1"}', b'{"generation":1.0}',
                b'{"generation":0}', b'{"generation":-1}', b'{"generation":9223372036854775808}',
                b'{"generation":1,"generation":1}',
                json.dumps({'generation': generation, 'user_id': 202}).encode(),
                json.dumps({'generation': generation, 'accountId': ACCOUNT}).encode(),
                json.dumps({'generation': generation, 'revoke': True}).encode(),
            ):
                res = await client.post(deletion_path(), headers=auth, data=body)
                await assert_error(res, 400, 'validation_error')
            for path in (deletion_path(' padded'), deletion_path('a' * 1025), deletion_path() + '?owner=202'):
                res = await client.post(path, headers=auth, data=valid)
                await assert_error(res, 400, 'validation_error')
            res = await client.post(deletion_path(), headers=headers(token), data=valid)
            await assert_error(res, 400, 'validation_error')
            for size in (4097, 65537):
                res = await client.post(deletion_path(), headers=auth, data=valid.ljust(size, b' '))
                await assert_error(res, 413, 'validation_error')
            await assert_error(await client.get(DISCOVERY + '?owner=202', headers=auth), 400, 'validation_error')
            await assert_error(await client.get(DISCOVERY, headers=auth, data=b'{}'), 400, 'validation_error')
            response = await client.get(DISCOVERY, headers=auth)
            assert (await response.json())['data']['accounts'][0]['generation'] == generation

    asyncio.run(scenario())


@pytest.mark.parametrize('operation', ['delete_integration_data', 'deletion_accounts'])
def test_unexpected_failure_is_safe_and_not_retried(probe, monkeypatch, operation):
    token = session()
    generation = seed_account()
    calls = []

    def fail(*args):
        calls.append(args)
        raise sqlite3.OperationalError('synthetic private SQLite details and account identifiers')

    monkeypatch.setattr(connection.GoogleCalendarConnectionService, operation, staticmethod(fail))

    async def scenario():
        async with TestClient(TestServer(make_app())) as client:
            if operation == 'delete_integration_data':
                response = await client.post(deletion_path(), headers=headers(token), json={'generation': generation})
            else:
                response = await client.get(DISCOVERY, headers=headers(token))
            error = await assert_error(response, 500, 'internal_error')
            assert error['message'] == 'Внутренняя ошибка сервера.'

    asyncio.run(scenario())
    assert calls == ([(101, ACCOUNT, generation)] if operation == 'delete_integration_data' else [(101,)])
