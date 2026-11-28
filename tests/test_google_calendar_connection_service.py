"""Guarded orchestration tests: fake Google transport and isolated SQLite only."""
import asyncio
from dataclasses import asdict
import hashlib
from urllib.parse import parse_qs, urlsplit
import sqlite3

import pytest

from test_google_calendar_oauth_provider import Response, Transport, config, token
from database import db, google_calendar_queries as queries
from database.queries import register_user, create_tour
from services.google_calendar_crypto import CredentialContext, GoogleCalendarCredentialCipher
from services.google_calendar_oauth_state import GoogleCalendarOAuthStateError
from services.google_calendar_oauth_client import (
    GoogleCalendarOAuthClient, GoogleOAuthRevokedCredentials, GoogleOAuthTransientError,
    GoogleOAuthProtocolError, GoogleOAuthInsufficientGrants,
)
from services.google_calendar_connection_service import (
    GoogleCalendarConnectionService, GoogleCalendarConnectionError,
)


def run(value):
    return asyncio.run(value)


class HookTransport(Transport):
    hook = None

    async def request(self, method, url, **kwargs):
        hook, self.hook = self.hook, None
        if hook is not None:
            await hook()
        return await super().request(method, url, **kwargs)


@pytest.fixture
def stack(monkeypatch):
    import aiohttp
    def blocked(*args, **kwargs):
        raise AssertionError('Real Google calls forbidden')
    monkeypatch.setattr(aiohttp.ClientSession, 'request', blocked)
    register_user(101)
    register_user(202)
    cfg = config()
    clock = {'now': 1800000000}
    transport = HookTransport()
    provider = GoogleCalendarOAuthClient(cfg, transport=transport, clock=lambda: clock['now'])
    service = GoogleCalendarConnectionService(cfg, provider, clock=lambda: clock['now'])
    return service, provider, transport, cfg, clock


def start(service, owner=101):
    authorization = service.start(owner, hashlib.sha256(f'synthetic-session-{owner}'.encode()).digest())
    return parse_qs(urlsplit(authorization.url).query)['state'][0]


def queue_connection(transport, *, payload=None, identity='stable-user'):
    transport.results.extend([Response(payload if payload is not None else token()), Response({'id': identity})])


def seed(stack):
    service, _, transport, _, _ = stack
    queue_connection(transport)
    return run(service.callback(start(service), code='synthetic-code'))


def stored(stack):
    with db.get_db_connection() as conn:
        state = queries.get_connection_state(conn, 101, 'stable-user')
        row = queries.get_credentials(conn, 101, 'stable-user')
    return state, row


def decoded(stack):
    _, _, _, cfg, _ = stack
    _, row = stored(stack)
    return GoogleCalendarCredentialCipher(cfg).decrypt(row['ciphertext'],
        CredentialContext('staging', 101, 'stable-user'), key_version=row['key_version'])


def test_first_connection_encrypted_sanitized_and_owned(stack, caplog):
    service, provider, transport, _, _ = stack
    result = seed(stack)
    assert asdict(result) == {'status': 'connected', 'revocation': 'not_requested'}
    state, row = stored(stack)
    assert state['status'] == 'connected' and row['ciphertext'] != b'synthetic-refresh'
    assert decoded(stack).refresh_token == 'synthetic-refresh'
    with db.get_db_connection() as conn:
        assert queries.get_credentials(conn, 202, 'stable-user') is None
    assert 'synthetic-' not in repr(result) + repr(service) + repr(provider)
    assert caplog.text == '' and len(transport.calls) == 2


def test_reconnect_missing_refresh_preserves_same_account_and_suppression(stack):
    service, _, transport, _, _ = stack
    seed(stack)
    original, _ = stored(stack)
    def suppress(conn):
        gen = original['generation']
        queries.upsert_calendar(conn, 101, 'stable-user', gen, 'synthetic-calendar',
                                selected=True, timezone_name='Asia/Tashkent')
        key = queries.upsert_source(conn, 101, 'stable-user', gen, 'synthetic-calendar', 'event', 'r1')
        queries.suppress_source(conn, 101, 'stable-user', gen, 'synthetic-calendar', key, 'ignored')
        return key
    key = db.run_write_with_retry(suppress)
    value = token(access_token='synthetic-new-access')
    value.pop('refresh_token')
    queue_connection(transport, payload=value)
    # Existing refresh capability must be verified independently before retaining it.
    refreshed = token(access_token='synthetic-refresh-validated-access')
    refreshed.pop('refresh_token')
    queue_connection(transport, payload=refreshed)
    assert run(service.callback(start(service), code='synthetic-new-code')).status == 'connected'
    assert decoded(stack).refresh_token == 'synthetic-refresh'
    assert stored(stack)[0]['generation'] != original['generation']
    with db.get_db_connection() as conn:
        assert queries.get_source(conn, 101, 'stable-user', 'synthetic-calendar', key)['disposition'] == 'ignored'


@pytest.mark.parametrize('existing', ['none', 'disconnected', 'other-account'])
def test_missing_refresh_cannot_create_unattended_connection(stack, existing):
    service, _, transport, _, _ = stack
    if existing != 'none':
        seed(stack)
        if existing == 'disconnected':
            run(service.disconnect(101, 'stable-user'))
    value = token()
    value.pop('refresh_token')
    queue_connection(transport, payload=value, identity='different-account' if existing == 'other-account' else 'stable-user')
    with pytest.raises(GoogleOAuthRevokedCredentials):
        run(service.callback(start(service), code='synthetic-code'))
    if existing == 'none':
        assert stored(stack) == (None, None)
    elif existing == 'disconnected':
        assert stored(stack)[1] is None


def test_denied_consent_consumes_state_no_calls(stack):
    service, _, transport, _, _ = stack
    state = start(service)
    assert run(service.callback(state, error='access_denied')).status == 'denied'
    assert not transport.calls and stored(stack) == (None, None)
    with pytest.raises(GoogleCalendarOAuthStateError):
        run(service.callback(state, code='synthetic-code'))


@pytest.mark.parametrize('kind', ['malformed', 'grants', 'identity'])
def test_callback_bad_provider_never_writes_connection(stack, kind):
    service, _, transport, _, _ = stack
    if kind == 'malformed':
        transport.results.append(Response(raw=b'not-json'))
        expected = GoogleOAuthProtocolError
    elif kind == 'grants':
        transport.results.append(Response(token(scope='not-enough')))
        expected = GoogleOAuthInsufficientGrants
    else:
        transport.results.extend([Response(token()), Response({'email': 'not-identity@example.invalid'})])
        expected = GoogleOAuthProtocolError
    state = start(service)
    with pytest.raises(expected):
        run(service.callback(state, code='synthetic-code'))
    assert stored(stack) == (None, None)
    with pytest.raises(GoogleCalendarOAuthStateError):
        run(service.callback(state, code='synthetic-code'))


def test_callback_timeout_consumed_no_retry(stack):
    service, _, transport, _, _ = stack
    transport.results.append(TimeoutError('synthetic-sensitive'))
    state = start(service)
    with pytest.raises(GoogleOAuthTransientError):
        run(service.callback(state, code='synthetic-code'))
    with pytest.raises(GoogleCalendarOAuthStateError):
        run(service.callback(state, code='synthetic-code'))
    assert len(transport.calls) == 1


def test_concurrent_callbacks_single_provider_exchange(stack):
    service, _, transport, _, _ = stack
    queue_connection(transport)
    state = start(service)
    async def scenario():
        results = await asyncio.gather(service.callback(state, code='synthetic-code'),
                                       service.callback(state, code='synthetic-code'), return_exceptions=True)
        assert sum(not isinstance(result, Exception) for result in results) == 1
        assert sum(isinstance(result, GoogleCalendarOAuthStateError) for result in results) == 1
    run(scenario())
    assert len(transport.calls) == 2


@pytest.mark.parametrize('action', ['disconnect', 'delete', 'reconnect', 'new-attempt'])
def test_callback_final_guard_after_provider_wait(stack, action):
    service, _, transport, _, _ = stack
    seed(stack)
    queue_connection(transport)
    state = start(service)
    async def scenario():
        waiting, resume = asyncio.Event(), asyncio.Event()
        async def pause():
            waiting.set()
            await resume.wait()
        transport.hook = pause
        task = asyncio.create_task(service.callback(state, code='synthetic-code'))
        await waiting.wait()
        current, _ = stored(stack)
        if action == 'new-attempt':
            start(service)
        else:
            operation = {'disconnect': queries.disconnect, 'delete': queries.delete_integration_data,
                         'reconnect': queries.reconnect}[action]
            db.run_write_with_retry(lambda c: operation(c, 101, 'stable-user', current['generation']))
        resume.set()
        with pytest.raises(GoogleCalendarOAuthStateError):
            await task
    run(scenario())
    if action in ('disconnect', 'delete'):
        assert stored(stack)[1] is None


@pytest.mark.parametrize('reconnecting', [False, True])
def test_callback_atomic_rollback_after_connection_write(stack, monkeypatch, reconnecting):
    service, _, transport, _, _ = stack
    if reconnecting:
        seed(stack)
    previous = stored(stack)
    queue_connection(transport)
    state = start(service)
    def fail(*args):
        raise sqlite3.IntegrityError('synthetic-sensitive-database-details')
    monkeypatch.setattr(queries, 'store_credentials', fail)
    with pytest.raises(GoogleCalendarConnectionError) as caught:
        run(service.callback(state, code='synthetic-code'))
    assert stored(stack) == previous
    assert 'synthetic-sensitive' not in str(caught.value)
    with pytest.raises(GoogleCalendarOAuthStateError):
        run(service.callback(state, code='synthetic-code'))


@pytest.mark.parametrize('refresh_value', ['omitted', 'rotated'])
def test_refresh_success_without_generation_change(stack, refresh_value):
    service, _, transport, _, _ = stack
    seed(stack)
    previous = stored(stack)
    value = token(access_token='synthetic-refreshed-access', refresh_token='synthetic-rotated-refresh')
    if refresh_value == 'omitted':
        value.pop('refresh_token')
    queue_connection(transport, payload=value)
    assert run(service.refresh(101, 'stable-user')).status == 'connected'
    assert stored(stack)[0]['generation'] == previous[0]['generation']
    assert decoded(stack).access_token == 'synthetic-refreshed-access'
    assert decoded(stack).refresh_token == ('synthetic-refresh' if refresh_value == 'omitted' else 'synthetic-rotated-refresh')


@pytest.mark.parametrize('case', ['revoked', 'timeout', 'wrong-identity'])
def test_refresh_failure_keeps_tours_and_credentials(stack, case):
    service, _, transport, _, _ = stack
    seed(stack)
    create_tour(101, 'synthetic', 'city', '2026-11-01', '2026-11-02', 'reserved', income=10)
    previous = stored(stack)
    if case == 'revoked':
        transport.results.append(Response({'error': 'invalid_grant'}, status=400))
        assert run(service.refresh(101, 'stable-user')).status == 'reauthorization_required'
    else:
        if case == 'timeout':
            transport.results.append(TimeoutError('synthetic-timeout'))
            expected = GoogleOAuthTransientError
        else:
            queue_connection(transport, identity='other-identity')
            expected = GoogleOAuthProtocolError
        with pytest.raises(expected):
            run(service.refresh(101, 'stable-user'))
    assert stored(stack) == previous
    with db.get_db_connection() as conn:
        assert conn.execute('SELECT count(*) FROM tours WHERE user_id=101').fetchone()[0] == 1


@pytest.mark.parametrize('action', ['disconnect', 'reconnect', 'delete', 'new-credentials'])
def test_refresh_snapshot_and_generation_races(stack, action):
    service, _, transport, _, _ = stack
    seed(stack)
    queue_connection(transport, payload=token(access_token='synthetic-stale-access'))
    async def scenario():
        waiting, resume = asyncio.Event(), asyncio.Event()
        async def pause():
            waiting.set()
            await resume.wait()
        transport.hook = pause
        task = asyncio.create_task(service.refresh(101, 'stable-user'))
        await waiting.wait()
        current, row = stored(stack)
        if action == 'new-credentials':
            cfg = stack[3]
            previous = decoded(stack)
            encrypted = GoogleCalendarCredentialCipher(cfg).encrypt(previous,
                CredentialContext('staging', 101, 'stable-user'))
            db.run_write_with_retry(lambda c: queries.store_credentials(c, 101, 'stable-user',
                current['generation'], encrypted.ciphertext, encrypted.key_version))
        else:
            operation = {'disconnect': queries.disconnect, 'reconnect': queries.reconnect,
                         'delete': queries.delete_integration_data}[action]
            db.run_write_with_retry(lambda c: operation(c, 101, 'stable-user', current['generation']))
        protected = stored(stack)
        resume.set()
        assert (await task).status == 'stale'
        assert stored(stack) == protected
    run(scenario())


def test_concurrent_refresh_first_response_cannot_overwrite_newer(stack):
    service, _, transport, _, _ = stack
    seed(stack)
    # The first request pauses; the second response wins and changes the ciphertext snapshot.
    queue_connection(transport, payload=token(access_token='synthetic-newer-access'))
    queue_connection(transport, payload=token(access_token='synthetic-older-access'))
    async def scenario():
        waiting, resume = asyncio.Event(), asyncio.Event()
        async def pause():
            waiting.set()
            await resume.wait()
        transport.hook = pause
        first = asyncio.create_task(service.refresh(101, 'stable-user'))
        await waiting.wait()
        assert (await service.refresh(101, 'stable-user')).status == 'connected'
        resume.set()
        assert (await first).status == 'stale'
    run(scenario())
    assert decoded(stack).access_token == 'synthetic-newer-access'


def test_local_disconnect_does_not_attempt_unsafe_remote_revoke(stack):
    service, _, transport, _, _ = stack
    seed(stack)
    before = len(transport.calls)
    transport.results.append(TimeoutError('revocation would fail'))
    result = run(service.disconnect(101, 'stable-user'))
    assert result.status == 'disconnected' and result.revocation == 'deferred_guard_required'
    assert len(transport.calls) == before
    assert stored(stack)[1] is None and stored(stack)[0]['status'] == 'disconnected'


def test_disabled_and_cross_owner_management_make_zero_calls(stack):
    _, _, transport, _, _ = stack
    cfg = config(False)
    provider = GoogleCalendarOAuthClient(cfg, transport=transport)
    service = GoogleCalendarConnectionService(cfg, provider)
    for action in [lambda: service.callback('invalid', code='synthetic-code'),
                   lambda: service.refresh(101, 'stable-user'), lambda: service.disconnect(101, 'stable-user')]:
        with pytest.raises(GoogleCalendarConnectionError):
            run(action())
    with pytest.raises(GoogleCalendarConnectionError):
        service.start(101, hashlib.sha256(b'synthetic').digest())
    assert not transport.calls
    seed(stack)
    previous = len(transport.calls)
    with pytest.raises(GoogleCalendarConnectionError):
        run(stack[0].refresh(202, 'stable-user'))
    assert len(transport.calls) == previous



def test_missing_refresh_reconnect_cannot_reuse_revoked_token(stack):
    service, _, transport, _, _ = stack
    seed(stack)
    previous = stored(stack)
    value = token()
    value.pop('refresh_token')
    queue_connection(transport, payload=value)
    transport.results.append(Response({'error': 'invalid_grant'}, status=400))
    with pytest.raises(GoogleOAuthRevokedCredentials):
        run(service.callback(start(service), code='synthetic-code'))
    assert stored(stack) == previous


def test_missing_refresh_reconnect_checks_snapshot_after_validation(stack):
    service, _, transport, _, _ = stack
    seed(stack)
    previous = stored(stack)
    value = token()
    value.pop('refresh_token')
    queue_connection(transport, payload=value)
    queue_connection(transport, payload=value)
    async def scenario():
        # First identity read completes, then refresh verification pauses.
        original = transport.request
        waiting, resume = asyncio.Event(), asyncio.Event()
        async def request(method, url, **kwargs):
            if kwargs.get('data', {}).get('grant_type') == 'refresh_token':
                waiting.set()
                await resume.wait()
            return await original(method, url, **kwargs)
        transport.request = request
        task = asyncio.create_task(service.callback(start(service), code='synthetic-code'))
        await waiting.wait()
        encrypted = GoogleCalendarCredentialCipher(stack[3]).encrypt(decoded(stack),
            CredentialContext('staging', 101, 'stable-user'))
        db.run_write_with_retry(lambda c: queries.store_credentials(c, 101, 'stable-user',
            previous[0]['generation'], encrypted.ciphertext, encrypted.key_version))
        protected = stored(stack)
        resume.set()
        with pytest.raises(GoogleCalendarConnectionError):
            await task
        assert stored(stack) == protected
    run(scenario())


def test_authorization_output_redacted_and_not_persisted(stack):
    service, _, _, _, _ = stack
    authorization = service.start(101, hashlib.sha256(b'synthetic-session').digest())
    assert authorization.url not in repr(authorization)
    with db.get_db_connection() as conn:
        row = dict(conn.execute('SELECT * FROM google_calendar_oauth_attempts').fetchone())
        assert authorization.url not in repr(row)
        assert 'synthetic-secret' not in repr(row)


def test_refresh_write_failure_rolls_back_snapshot(stack, monkeypatch):
    service, _, transport, _, _ = stack
    seed(stack)
    previous = stored(stack)
    queue_connection(transport, payload=token(access_token='synthetic-not-stored'))
    def fail(*args):
        raise sqlite3.IntegrityError('synthetic-sensitive-details')
    monkeypatch.setattr(queries, 'store_credentials', fail)
    with pytest.raises(GoogleCalendarConnectionError):
        run(service.refresh(101, 'stable-user'))
    assert stored(stack) == previous


def test_revoked_refresh_outcome_cannot_mark_newer_credentials_invalid(stack):
    service, _, transport, _, _ = stack
    seed(stack)
    transport.results.append(Response({'error': 'invalid_grant'}, status=400))
    async def scenario():
        waiting, resume = asyncio.Event(), asyncio.Event()
        async def pause():
            waiting.set()
            await resume.wait()
        transport.hook = pause
        task = asyncio.create_task(service.refresh(101, 'stable-user'))
        await waiting.wait()
        state, _ = stored(stack)
        encrypted = GoogleCalendarCredentialCipher(stack[3]).encrypt(decoded(stack),
            CredentialContext('staging', 101, 'stable-user'))
        db.run_write_with_retry(lambda c: queries.store_credentials(c, 101, 'stable-user',
            state['generation'], encrypted.ciphertext, encrypted.key_version))
        resume.set()
        assert (await task).status == 'stale'
    run(scenario())
