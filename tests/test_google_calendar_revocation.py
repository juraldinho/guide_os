"""GC3b2r: durable revocation uncertainty, barriers, and temp SQLite only."""
import asyncio
from dataclasses import replace, asdict
import sqlite3

import pytest

from test_google_calendar_connection_service import (
    stack, seed, stored, decoded, start, queue_connection, HookTransport, run,
)
from test_google_calendar_oauth_provider import Response, token
from database import db, google_calendar_queries as queries
from database.queries import create_tour
from services.google_calendar_connection_service import (
    GoogleCalendarConnectionService, GoogleCalendarConnectionError, GoogleCalendarRecoveryRequired,
)
from services.google_calendar_oauth_client import GoogleCalendarOAuthClient
from services.google_calendar_oauth_state import GoogleCalendarOAuthStateError


def fence(account='stable-user'):
    with db.get_db_connection() as conn:
        return queries.get_grant_fence(conn, queries.google_grant_key(account))


def recover(service, record):
    return service.recover_revocation(record['grant_key'], record['epoch'], record['operation_id'])


def other_owner(stack, account='stable-user', owner=202):
    service, _, transport, _, _ = stack
    queue_connection(transport, identity=account)
    return run(service.callback(start(service, owner), code='synthetic-code'))


def test_success_purges_locally_but_delayed_effect_keeps_fence(stack):
    service, _, transport, _, _ = stack
    seed(stack)
    before, _ = stored(stack)
    create_tour(101, 'synthetic', 'city', '2026-11-01', '2026-11-03', 'reserved', income=25)
    def content(conn):
        queries.upsert_calendar(conn, 101, 'stable-user', before['generation'], 'calendar',
                                selected=True, timezone_name='Asia/Tashkent')
        key = queries.upsert_source(conn, 101, 'stable-user', before['generation'], 'calendar', 'event', 'r')
        queries.store_candidate(conn, 101, 'stable-user', before['generation'], 'calendar', key, 'r',
                                source_snapshot={'description': 'synthetic-content'}, draft_content={})
        ignored = queries.upsert_source(conn, 101, 'stable-user', before['generation'], 'calendar', 'ignored', 'r')
        queries.suppress_source(conn, 101, 'stable-user', before['generation'], 'calendar', ignored, 'ignored')
        return ignored
    ignored = db.run_write_with_retry(content)
    transport.results.append(Response(raw=b''))
    result = run(service.disconnect(101, 'stable-user', revoke=True))
    assert asdict(result) == {'status': 'disconnected', 'revocation': 'confirmed_recovery_required'}
    assert stored(stack)[1] is None and stored(stack)[0]['status'] == 'disconnected'
    record = fence()
    assert record['phase'] == 'succeeded'
    assert recover(service, record).status == 'recovery_required'
    with db.get_db_connection() as conn:
        assert conn.execute('SELECT count(*) FROM tours WHERE user_id=101').fetchone()[0] == 1
        assert not conn.execute('SELECT 1 FROM google_calendar_candidates').fetchone()
        assert queries.get_source(conn, 101, 'stable-user', 'calendar', ignored)['disposition'] == 'ignored'
        assert not conn.execute('SELECT 1 FROM google_calendar_credential_publications').fetchone()
    assert 'stable-user' not in repr(record) and 'synthetic-' not in repr(record)


@pytest.mark.parametrize('response,phase', [
    (TimeoutError('synthetic-sensitive'), 'ambiguous'),
    (Response({'error': 'invalid_token'}, status=400), 'rejected'),
    (Response({'error': 'access_denied'}, status=403), 'rejected'),
    (Response({}, status=503), 'ambiguous'),
    (Response(raw=b'not-json'), 'ambiguous'),
    (RuntimeError('synthetic-sensitive-unknown-failure'), 'ambiguous'),
])
def test_local_purge_survives_provider_failures_no_retry(stack, response, phase, caplog):
    service, _, transport, _, clock = stack
    seed(stack)
    transport.results.append(response)
    calls = len(transport.calls)
    assert run(service.disconnect(101, 'stable-user', revoke=True)).status == 'disconnected'
    assert stored(stack)[1] is None and fence()['phase'] == phase
    clock['now'] += 10**7
    assert recover(service, fence()).status == 'recovery_required'
    assert len(transport.calls) == calls + 1 and caplog.text == ''


def test_duplicate_disconnect_never_redispatches(stack):
    service, _, transport, _, _ = stack
    seed(stack)
    transport.results.append(Response(raw=b''))
    run(service.disconnect(101, 'stable-user', revoke=True))
    count = len(transport.calls)
    assert run(service.disconnect(101, 'stable-user', revoke=True)).revocation == 'recovery_required'
    assert len(transport.calls) == count


def test_concurrent_disconnect_single_dispatch(stack):
    service, _, transport, _, _ = stack
    seed(stack)
    transport.results.append(Response(raw=b''))
    async def scenario():
        waiting, resume = asyncio.Event(), asyncio.Event()
        async def pause():
            waiting.set()
            await resume.wait()
        transport.hook = pause
        first = asyncio.create_task(service.disconnect(101, 'stable-user', revoke=True))
        await waiting.wait()
        assert fence()['phase'] == 'in_flight'
        second = await service.disconnect(101, 'stable-user', revoke=True)
        assert second.revocation == 'recovery_required'
        resume.set()
        await first
    run(scenario())
    assert sum(call[1].endswith('/revoke') for call in transport.calls) == 1


def test_same_grant_two_owners_and_client_ids_share_fence(stack):
    service, _, transport, cfg, clock = stack
    seed(stack)
    other_owner(stack)
    transport.results.append(Response(raw=b''))
    run(service.disconnect(101, 'stable-user', revoke=True))
    calls = len(transport.calls)
    # No foreign owner detail; own refresh is simply not available pending recovery.
    assert run(service.refresh(202, 'stable-user')).status == 'recovery_required'
    assert len(transport.calls) == calls
    different_config = replace(cfg, client_id='different-project-or-client-unknown')
    alternate = HookTransport(Response(token()), Response({'id': 'stable-user'}))
    client = GoogleCalendarOAuthClient(different_config, transport=alternate, clock=lambda: clock['now'])
    different_client = GoogleCalendarConnectionService(different_config, client, clock=lambda: clock['now'])
    with pytest.raises(GoogleCalendarRecoveryRequired) as error:
        run(different_client.callback(start(different_client, 202), code='synthetic-code'))
    assert str(error.value) == 'Google Calendar recovery required'
    assert '101' not in str(error.value) and 'stable-user' not in str(error.value)


def test_different_google_account_independent(stack):
    service, _, transport, _, _ = stack
    seed(stack)
    other_owner(stack, 'different-user')
    transport.results.append(Response(raw=b''))
    run(service.disconnect(101, 'stable-user', revoke=True))
    queue_connection(transport, identity='different-user')
    assert run(service.refresh(202, 'different-user')).status == 'connected'
    assert fence('different-user') is None


def test_stale_authorization_before_and_during_fence_cannot_publish_after_clear(stack):
    service, _, transport, _, _ = stack
    seed(stack)
    before = start(service, 202)
    _, work = service._prepare_disconnect(101, 'stable-user', True)
    assert fence()['phase'] == 'not_dispatched'
    # A different owner's earlier receipt remains valid at GC3b1 but fails the grant barrier.
    assert recover(service, fence()).revocation == 'not_dispatched'
    queue_connection(transport)
    with pytest.raises(GoogleCalendarRecoveryRequired):
        run(service.callback(before, code='synthetic-code'))
    # Only a new authorization attempt after the durable recovery barrier can publish.
    queue_connection(transport)
    assert run(service.callback(start(service, 202), code='synthetic-fresh-code')).status == 'connected'
    count = len(transport.calls)
    assert run(service._dispatch_revocation(work)).revocation == 'recovery_required'
    assert len(transport.calls) == count  # Captured stale token is never sent after new publication.


def test_authorization_during_revocation_fails_final_guard(stack):
    service, _, transport, _, _ = stack
    seed(stack)
    # Complete provider processing for another owner, pause before its response is delivered.
    queue_connection(transport)
    async def scenario():
        waiting, resume = asyncio.Event(), asyncio.Event()
        async def pause():
            waiting.set()
            await resume.wait()
        transport.hook = pause
        task = asyncio.create_task(service.callback(start(service, 202), code='synthetic-code'))
        await waiting.wait()
        _, work = service._prepare_disconnect(101, 'stable-user', True)
        resume.set()
        with pytest.raises(GoogleCalendarRecoveryRequired):
            await task
        assert fence()['phase'] == 'not_dispatched'
    run(scenario())


@pytest.mark.parametrize('cancel_without_dispatch', [False, True])
def test_cross_owner_refresh_waiting_during_revocation_cannot_write_back(stack, cancel_without_dispatch):
    service, _, transport, _, _ = stack
    seed(stack)
    other_owner(stack)
    queue_connection(transport, payload=token(access_token='synthetic-stale-refresh'))
    async def scenario():
        waiting, resume = asyncio.Event(), asyncio.Event()
        async def pause():
            waiting.set()
            await resume.wait()
        transport.hook = pause
        task = asyncio.create_task(service.refresh(202, 'stable-user'))
        await waiting.wait()
        service._prepare_disconnect(101, 'stable-user', True)
        if cancel_without_dispatch:
            recover(service, fence())
        resume.set()
        assert (await task).status == 'stale'
    run(scenario())
    with db.get_db_connection() as conn:
        row = queries.get_credentials(conn, 202, 'stable-user')
        assert row is not None  # Another owner's private rows are not purged by this owner.


def test_crash_before_dispatch_restart_can_cancel_only_then_fresh_authorize(stack):
    service, _, transport, cfg, clock = stack
    seed(stack)
    _, work = service._prepare_disconnect(101, 'stable-user', True)
    record = fence()
    assert record['phase'] == 'not_dispatched' and stored(stack)[1] is None
    restarted = GoogleCalendarConnectionService(cfg, stack[1], clock=lambda: clock['now'])
    clock['now'] += 10000
    assert recover(restarted, record).revocation == 'not_dispatched'
    assert fence()['phase'] == 'clear'
    queue_connection(transport)
    assert run(restarted.callback(start(restarted), code='synthetic-fresh-code')).status == 'connected'
    calls = len(transport.calls)
    run(restarted._dispatch_revocation(work))
    assert len(transport.calls) == calls


def test_crash_after_dispatch_is_ambiguous_forever_until_external_resolution(stack):
    service, _, _, cfg, clock = stack
    seed(stack)
    _, work = service._prepare_disconnect(101, 'stable-user', True)
    db.run_write_with_retry(lambda c: queries.dispatch_grant_revocation(
        c, work.grant_key, work.epoch, work.operation_id, clock['now']))
    restarted = GoogleCalendarConnectionService(cfg, stack[1], clock=lambda: clock['now'])
    assert recover(restarted, fence()).status == 'recovery_required'
    assert fence()['phase'] == 'ambiguous'
    clock['now'] += 10000000
    assert recover(restarted, fence()).status == 'recovery_required'
    assert fence()['phase'] == 'ambiguous'


def test_success_then_database_completion_failure_remains_blocking(stack, monkeypatch):
    service, _, transport, _, _ = stack
    seed(stack)
    transport.results.append(Response(raw=b''))
    def failure(*args):
        raise sqlite3.IntegrityError('synthetic-sensitive-completion-failure')
    monkeypatch.setattr(queries, 'finish_grant_revocation', failure)
    result = run(service.disconnect(101, 'stable-user', revoke=True))
    assert result.revocation == 'recovery_required' and stored(stack)[1] is None
    assert fence()['phase'] == 'in_flight'
    assert recover(service, fence()).status == 'recovery_required'
    assert fence()['phase'] == 'ambiguous'
    assert sum(call[1].endswith('/revoke') for call in transport.calls) == 1


def test_delayed_success_after_recovery_never_unfences(stack):
    service, _, transport, _, _ = stack
    seed(stack)
    transport.results.append(Response(raw=b''))
    async def scenario():
        waiting, resume = asyncio.Event(), asyncio.Event()
        async def pause():
            waiting.set()
            await resume.wait()
        transport.hook = pause
        task = asyncio.create_task(service.disconnect(101, 'stable-user', revoke=True))
        await waiting.wait()
        assert recover(service, fence()).status == 'recovery_required'
        assert fence()['phase'] == 'ambiguous'
        resume.set()
        assert (await task).revocation == 'recovery_required'
    run(scenario())
    assert fence()['phase'] == 'ambiguous'


def test_cancellation_before_and_after_dispatch(stack):
    service, _, transport, _, _ = stack
    seed(stack)
    _, work = service._prepare_disconnect(101, 'stable-user', True)
    async def cancel_before():
        task = asyncio.create_task(service._dispatch_revocation(work))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    run(cancel_before())
    assert fence()['phase'] == 'not_dispatched'
    recover(service, fence())
    queue_connection(transport)
    run(service.callback(start(service), code='synthetic-fresh-code'))
    async def cancel_after():
        waiting = asyncio.Event()
        async def pause():
            waiting.set()
            await asyncio.Event().wait()
        transport.hook = pause
        task = asyncio.create_task(service.disconnect(101, 'stable-user', revoke=True))
        await waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    run(cancel_after())
    assert stored(stack)[1] is None and fence()['phase'] == 'ambiguous'


def test_old_recovery_holder_cannot_release_new_fence(stack):
    service, _, transport, _, _ = stack
    seed(stack)
    service._prepare_disconnect(101, 'stable-user', True)
    old = fence()
    recover(service, old)
    queue_connection(transport)
    run(service.callback(start(service), code='synthetic-fresh-code'))
    service._prepare_disconnect(101, 'stable-user', True)
    newer = fence()
    assert newer['epoch'] != old['epoch'] and newer['operation_id'] != old['operation_id']
    with pytest.raises(GoogleCalendarRecoveryRequired):
        recover(service, old)
    assert fence() == newer


def test_integration_delete_keeps_only_pseudonym_and_cannot_aba_unfence(stack):
    service, _, transport, _, _ = stack
    seed(stack)
    transport.results.append(Response(raw=b''))
    run(service.disconnect(101, 'stable-user', revoke=True))
    current, _ = stored(stack)
    db.run_write_with_retry(lambda c: queries.delete_integration_data(c, 101, 'stable-user', current['generation']))
    assert stored(stack) == (None, None)
    record = fence()
    assert record['phase'] == 'succeeded'
    assert set(record) == {'grant_key', 'epoch', 'phase', 'operation_id', 'updated_at'}
    assert 'stable-user' not in repr(record) and 'synthetic-' not in repr(record)
    queue_connection(transport)
    with pytest.raises(GoogleCalendarRecoveryRequired):
        run(service.callback(start(service), code='synthetic-code'))
    assert stored(stack) == (None, None)


def test_prepare_transaction_failure_rolls_back_both_purge_and_fence(stack, monkeypatch):
    service, _, transport, _, _ = stack
    seed(stack)
    previous = stored(stack)
    count = len(transport.calls)
    def failure(*args):
        raise sqlite3.IntegrityError('synthetic-sensitive-prepare-failure')
    monkeypatch.setattr(queries, 'begin_grant_revocation', failure)
    with pytest.raises(GoogleCalendarConnectionError):
        run(service.disconnect(101, 'stable-user', revoke=True))
    assert stored(stack) == previous and fence() is None
    assert len(transport.calls) == count


def test_cross_owner_management_cannot_establish_fence_or_see_details(stack):
    service, _, transport, _, _ = stack
    seed(stack)
    count = len(transport.calls)
    with pytest.raises(GoogleCalendarConnectionError) as error:
        run(service.disconnect(202, 'stable-user', revoke=True))
    assert 'stable-user' not in str(error.value) and '101' not in str(error.value)
    assert fence() is None and len(transport.calls) == count


def test_provider_never_holds_database_write_lock(stack):
    service, _, transport, _, _ = stack
    seed(stack)
    transport.results.append(Response(raw=b''))
    original = transport.request
    async def probe(method, url, **kwargs):
        with sqlite3.connect(db.DB_PATH, timeout=0) as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.rollback()
        assert stored(stack)[1] is None  # Purge committed before provider entry.
        return await original(method, url, **kwargs)
    transport.request = probe
    assert run(service.disconnect(101, 'stable-user', revoke=True)).status == 'disconnected'
    assert fence()['phase'] == 'succeeded'


def test_disabled_remote_disconnect_zero_calls(stack):
    from services.google_calendar_settings import GoogleCalendarSettings
    service, _, transport, _, _ = stack
    seed(stack)
    cfg = GoogleCalendarSettings()
    client = GoogleCalendarOAuthClient(cfg, transport=transport)
    disabled = GoogleCalendarConnectionService(cfg, client)
    count = len(transport.calls)
    with pytest.raises(GoogleCalendarConnectionError):
        run(disabled.disconnect(101, 'stable-user', revoke=True))
    assert len(transport.calls) == count and fence() is None and stored(stack)[1]


def test_credential_query_guard_cannot_bypass_fenced_account(stack):
    service, _, transport, _, _ = stack
    seed(stack)
    other_owner(stack)
    with db.get_db_connection() as conn:
        foreign = queries.get_connection_state(conn, 202, 'stable-user')
        row = queries.get_credentials(conn, 202, 'stable-user')
    service._prepare_disconnect(101, 'stable-user', True)
    with pytest.raises(queries.GoogleGrantFenceError):
        db.run_write_with_retry(lambda c: queries.store_credentials(c, 202, 'stable-user',
            foreign['generation'], row['ciphertext'], row['key_version']))
    # Even after safe non-dispatch recovery the old publication epoch is not current.
    recover(service, fence())
    assert run(service.refresh(202, 'stable-user')).status == 'recovery_required'


def test_repeated_initialization_keeps_fence(stack):
    service, _, _, _, _ = stack
    seed(stack)
    service._prepare_disconnect(101, 'stable-user', True)
    before = fence()
    db.init_db()
    db.init_db()
    assert fence() == before
    with db.get_db_connection() as conn:
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()



def test_fallback_refresh_validation_racing_cross_owner_revocation(stack):
    service, _, transport, _, _ = stack
    seed(stack)
    other_owner(stack)
    missing = token()
    missing.pop('refresh_token')
    queue_connection(transport, payload=missing)
    queue_connection(transport, payload=missing)
    async def scenario():
        waiting, resume = asyncio.Event(), asyncio.Event()
        original = transport.request
        async def request(method, url, **kwargs):
            if kwargs.get('data', {}).get('grant_type') == 'refresh_token':
                waiting.set()
                await resume.wait()
            return await original(method, url, **kwargs)
        transport.request = request
        task = asyncio.create_task(service.callback(start(service, 202), code='synthetic-code'))
        await waiting.wait()
        service._prepare_disconnect(101, 'stable-user', True)
        resume.set()
        with pytest.raises(GoogleCalendarRecoveryRequired):
            await task
    run(scenario())
    assert fence()['phase'] == 'not_dispatched'


def test_caller_transaction_rollback_does_not_release_fence(stack):
    service, _, _, _, clock = stack
    seed(stack)
    service._prepare_disconnect(101, 'stable-user', True)
    before = fence()
    with db.get_db_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        assert queries.recover_grant_revocation(conn, before['grant_key'], before['epoch'],
            before['operation_id'], clock['now']) == 'not_dispatched'
        assert conn.in_transaction
        conn.rollback()
    assert fence() == before


def test_cannot_decrypt_credentials_still_purges_without_dispatch(stack):
    service, _, transport, _, _ = stack
    seed(stack)
    state, _ = stored(stack)
    db.run_write_with_retry(lambda c: queries.store_credentials(c, 101, 'stable-user',
        state['generation'], b'synthetic-not-an-envelope', 'unknown-key'))
    count = len(transport.calls)
    assert run(service.disconnect(101, 'stable-user', revoke=True)).revocation == 'not_dispatched'
    assert stored(stack)[1] is None and len(transport.calls) == count and fence() is None


def test_stale_credential_from_previous_barrier_is_not_dispatched(stack):
    service, _, transport, _, _ = stack
    seed(stack)
    other_owner(stack)
    service._prepare_disconnect(101, 'stable-user', True)
    recover(service, fence())
    # Owner 202's old credentials predate the cancelled operation's publication barrier.
    count = len(transport.calls)
    result = run(service.disconnect(202, 'stable-user', revoke=True))
    assert result.revocation == 'not_dispatched' and len(transport.calls) == count
    assert fence()['phase'] == 'clear'
