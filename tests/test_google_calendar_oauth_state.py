"""GC3b1 acceptance: synthetic sessions, ephemeral keys, fake time, temp DB."""
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import json
import secrets
import socket
import sqlite3
from threading import Barrier, Event

import pytest

from database import db, google_calendar_queries as queries
from database.queries import register_user, create_tour
from services.google_calendar_settings import GoogleCalendarSettings
from services.google_calendar_crypto import (
    CredentialContext, CredentialPayload, GoogleCalendarCredentialCipher, GoogleCalendarCryptoError,
)
from services.google_calendar_oauth_state import (
    ATTEMPT_TTL_SECONDS, GoogleCalendarOAuthStateService, GoogleCalendarOAuthStateError,
)
from services import google_calendar_connection_service as connection
from test_google_calendar_candidates import body, confirm, confirm_body, core_snapshot, seeded
from test_google_calendar_connection_service import queue_connection, seed, stack, start, stored
from test_google_calendar_source_apply import apply, command, setup_apply
from test_google_calendar_sync_storage import claim, provision, publish


def session(label='initiating-session'):
    return hashlib.sha256(label.encode()).digest()


def digest(issued):
    return hashlib.sha256(issued.state.encode('ascii')).digest()


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    real_socket = socket.socket

    def forbidden(*args, **kwargs):
        raise AssertionError('Google Calendar lifecycle tests must not use network')

    def local_socket(family=socket.AF_INET, *args, **kwargs):
        # asyncio uses a local socketpair to wake its event loop.
        if family != socket.AF_UNIX:
            forbidden()
        return real_socket(family, *args, **kwargs)

    monkeypatch.setattr(socket, 'socket', local_socket)
    monkeypatch.setattr(socket, 'getaddrinfo', forbidden)


@pytest.fixture
def foundation():
    register_user(101)
    register_user(202)
    config = GoogleCalendarSettings(
        True, 'staging', 'synthetic-client', 'synthetic-secret',
        'https://staging.example.invalid/google/callback', 'old', (('old', secrets.token_bytes(32)),))
    clock = {'now': 1800000000}
    service = GoogleCalendarOAuthStateService(config, clock=lambda: clock['now'])
    return service, config, clock


def row_for(issued):
    with db.get_db_connection() as conn:
        row = conn.execute('SELECT * FROM google_calendar_oauth_attempts WHERE state_digest=?',
                           (digest(issued),)).fetchone()
        return dict(row) if row else None


def assert_current(service, attempt):
    db.run_write_with_retry(lambda conn: service.assert_current(conn, attempt))


def test_fresh_repeated_init_preserves_attempt_and_tour(foundation):
    service, _, _ = foundation
    tour_id = create_tour(101, 'synthetic', 'city', '2026-11-01', '2026-11-02', 'reserved', income=25)
    issued = service.issue(101, session())
    db.init_db()
    db.init_db()
    consumed = service.consume(issued.state)
    assert consumed.owner_user_id == 101
    with db.get_db_connection() as conn:
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        assert conn.execute('SELECT income FROM tours WHERE id=?', (tour_id,)).fetchone()[0] == 25


def test_issue_digest_only_encrypted_and_single_use(foundation):
    service, _, clock = foundation
    issued = service.issue(101, session())
    assert issued.expires_at == clock['now'] + ATTEMPT_TTL_SECONDS
    assert len(issued.state) == 43
    assert issued.code_challenge_method == 'S256'
    row = row_for(issued)
    assert row['state_digest'] == digest(issued)
    assert row['session_binding'] == session()
    assert row['status'] == 'pending'
    assert issued.state.encode() not in row['verifier_ciphertext']
    assert not any('account' in name or name in {'state', 'verifier', 'code', 'bearer'} for name in row)
    consumed = service.consume(issued.state)
    assert consumed.session_binding == session()
    assert len(consumed.verifier) == 43
    expected = base64.urlsafe_b64encode(hashlib.sha256(consumed.verifier.encode()).digest()).rstrip(b'=').decode()
    assert issued.code_challenge == expected
    assert consumed.verifier.encode() not in row['verifier_ciphertext']
    assert consumed.verifier not in repr(row)
    assert_current(service, consumed)
    terminal = row_for(issued)
    assert terminal['status'] == 'consumed'
    assert terminal['verifier_ciphertext'] is None and terminal['key_version'] is None
    with pytest.raises(GoogleCalendarOAuthStateError):
        service.consume(issued.state)


def test_pkce_rfc7636_s256_vector(foundation, monkeypatch):
    service, _, _ = foundation
    # Public RFC 7636 Appendix B fixture, not an application credential/key.
    verifier = 'dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk'
    random_values = iter([b's' * 32, base64.urlsafe_b64decode(verifier + '=')])
    monkeypatch.setattr(secrets, 'token_bytes', lambda n: next(random_values) if n == 32 else b'n' * n)
    issued = service.issue(101, session())
    assert issued.code_challenge == 'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM'
    assert service.consume(issued.state).verifier == verifier


def test_independent_owner_attempts_and_durability(foundation):
    service, config, clock = foundation
    first = service.issue(101, session('first'))
    second = service.issue(202, session('second'))
    assert first.state != second.state and first.code_challenge != second.code_challenge
    restarted = GoogleCalendarOAuthStateService(config, clock=lambda: clock['now'])
    assert restarted.consume(first.state).owner_user_id == 101
    assert restarted.consume(second.state).owner_user_id == 202


@pytest.mark.parametrize('offset,valid', [(0, True), (599, True), (600, False), (601, False), (-1, False)])
def test_expiry_boundaries(foundation, offset, valid):
    service, _, clock = foundation
    issued = service.issue(101, session())
    clock['now'] += offset
    if valid:
        assert_current(service, service.consume(issued.state))
    else:
        with pytest.raises(GoogleCalendarOAuthStateError):
            service.consume(issued.state)


@pytest.mark.parametrize('bad', ['', 'wrong', 'A' * 43, 'A' * 10000, None, b'bad', 'a' * 42 + '='])
def test_invalid_state_fail_closed(foundation, bad):
    service, _, _ = foundation
    issued = service.issue(101, session())
    with pytest.raises(GoogleCalendarOAuthStateError):
        service.consume(bad)
    assert service.consume(issued.state).owner_user_id == 101


def test_wrong_environment_redirect_and_client(foundation):
    service, config, clock = foundation
    issued = service.issue(101, session())
    for changed in [replace(config, app_env='production'),
                    replace(config, redirect_uri='https://staging.example.invalid/changed'),
                    replace(config, client_id='different-synthetic-client')]:
        other = GoogleCalendarOAuthStateService(changed, clock=lambda: clock['now'])
        with pytest.raises(GoogleCalendarOAuthStateError):
            other.consume(issued.state)
    assert service.consume(issued.state).owner_user_id == 101


@pytest.mark.parametrize('field', ['session_binding', 'redirect_uri', 'created_at', 'guard_epoch', 'environment'])
def test_authenticated_row_context_tampering_rejected(foundation, field):
    service, config, clock = foundation
    issued = service.issue(101, session())
    consuming = service
    def tamper(conn):
        nonlocal consuming
        if field == 'session_binding':
            conn.execute('UPDATE google_calendar_oauth_attempts SET session_binding=?', (session('other'),))
        elif field == 'redirect_uri':
            changed = replace(config, redirect_uri='https://staging.example.invalid/changed')
            conn.execute('UPDATE google_calendar_oauth_attempts SET redirect_uri=?', (changed.redirect_uri,))
            consuming = GoogleCalendarOAuthStateService(changed, clock=lambda: clock['now'])
        elif field == 'created_at':
            conn.execute('UPDATE google_calendar_oauth_attempts SET created_at=created_at+1,expires_at=expires_at+1')
        elif field == 'environment':
            epoch = queries.begin_oauth_epoch(conn, 101, 'production')
            conn.execute("UPDATE google_calendar_oauth_attempts SET environment='production',guard_epoch=?", (epoch,))
            consuming = GoogleCalendarOAuthStateService(replace(config, app_env='production'),
                                                        clock=lambda: clock['now'])
        else:
            conn.execute('UPDATE google_calendar_oauth_epochs SET epoch=epoch+1')
            conn.execute('UPDATE google_calendar_oauth_attempts SET guard_epoch=guard_epoch+1')
    db.run_write_with_retry(tamper)
    clock['now'] += 2
    with pytest.raises(GoogleCalendarOAuthStateError):
        consuming.consume(issued.state)
    assert row_for(issued)['status'] == 'consumed'


def test_ciphertext_copied_to_different_owner_rejected(foundation):
    service, _, _ = foundation
    issued = service.issue(101, session())
    def tamper(conn):
        epoch = queries.begin_oauth_epoch(conn, 202, 'staging')
        conn.execute('UPDATE google_calendar_oauth_attempts SET user_id=202,guard_epoch=?', (epoch,))
    db.run_write_with_retry(tamper)
    with pytest.raises(GoogleCalendarOAuthStateError):
        service.consume(issued.state)


@pytest.mark.parametrize('corruption', ['truncated', 'tag', 'unknown-envelope', 'unknown-key', 'wrong-key-row', 'renamed-key'])
def test_ciphertext_tamper_burns_claim(foundation, corruption):
    service, config, clock = foundation
    issued = service.issue(101, session())
    original = row_for(issued)
    version = original['key_version']
    envelope = original['verifier_ciphertext']
    if corruption == 'truncated':
        envelope = envelope[:33]
    elif corruption == 'tag':
        envelope = envelope[:-1] + bytes([envelope[-1] ^ 1])
    elif corruption == 'unknown-envelope':
        envelope = envelope[:2] + b'\x02' + envelope[3:]
    elif corruption == 'unknown-key':
        version = 'unknown'
    else:
        version = 'new'
        if corruption == 'renamed-key':
            envelope = envelope[:4] + b'new' + envelope[7:]
        service = GoogleCalendarOAuthStateService(replace(config,
            keyring=config.keyring + (('new', config.keyring[0][1]),)), clock=lambda: clock['now'])
    db.run_write_with_retry(lambda c: c.execute(
        'UPDATE google_calendar_oauth_attempts SET verifier_ciphertext=?,key_version=?', (envelope, version)))
    with pytest.raises(GoogleCalendarOAuthStateError):
        service.consume(issued.state)
    assert row_for(issued)['verifier_ciphertext'] is None
    with pytest.raises(GoogleCalendarOAuthStateError):
        service.consume(issued.state)


def test_envelope_bounds_and_db_owner_constraints(foundation):
    service, _, _ = foundation
    issued = service.issue(101, session())
    with pytest.raises(sqlite3.IntegrityError):
        db.run_write_with_retry(lambda c: c.execute(
            'UPDATE google_calendar_oauth_attempts SET verifier_ciphertext=?', (b'x' * 513,)))
    with pytest.raises(sqlite3.IntegrityError):
        db.run_write_with_retry(lambda c: c.execute('UPDATE google_calendar_oauth_attempts SET user_id=202'))
    assert service.consume(issued.state).owner_user_id == 101


def test_old_key_reads_removed_key_failure_is_terminal(foundation):
    service, config, clock = foundation
    first = service.issue(101, session())
    new_key = secrets.token_bytes(32)
    rotated = replace(config, active_key_version='new', keyring=config.keyring + (('new', new_key),))
    reader = GoogleCalendarOAuthStateService(rotated, clock=lambda: clock['now'])
    assert reader.consume(first.state).owner_user_id == 101
    second = service.issue(202, session())
    retired = GoogleCalendarOAuthStateService(replace(rotated, keyring=(('new', new_key),)),
                                               clock=lambda: clock['now'])
    with pytest.raises(GoogleCalendarOAuthStateError):
        retired.consume(second.state)
    with pytest.raises(GoogleCalendarOAuthStateError):
        service.consume(second.state)  # restoring old key never reopens a claimed attempt
    new = reader.issue(101, session())
    assert row_for(new)['key_version'] == 'new'


def test_purpose_separated_from_google_credentials(foundation):
    service, config, _ = foundation
    issued = service.issue(101, session())
    row = row_for(issued)
    credentials = GoogleCalendarCredentialCipher(config)
    with pytest.raises(GoogleCalendarCryptoError):
        credentials.decrypt(row['verifier_ciphertext'], CredentialContext('staging', 101, 'verified-account'),
                            key_version=row['key_version'])
    encrypted = credentials.encrypt(CredentialPayload(refresh_token='synthetic-refresh'),
                                    CredentialContext('staging', 101, 'verified-account'))
    db.run_write_with_retry(lambda c: c.execute(
        'UPDATE google_calendar_oauth_attempts SET verifier_ciphertext=?,key_version=?',
        (encrypted.ciphertext, encrypted.key_version)))
    with pytest.raises(GoogleCalendarOAuthStateError):
        service.consume(issued.state)


def test_concurrent_callbacks_exactly_one_consumer(foundation):
    service, _, _ = foundation
    issued = service.issue(101, session())
    barrier = Barrier(2)
    def callback():
        barrier.wait(timeout=5)
        try:
            return service.consume(issued.state)
        except GoogleCalendarOAuthStateError:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(callback) for _ in range(2)]
        results = [f.result(timeout=10) for f in futures]
    assert sum(result is not None for result in results) == 1
    assert row_for(issued)['status'] == 'consumed'


def test_management_owner_session_environment_isolation(foundation):
    service, config, clock = foundation
    issued = service.issue(101, session('one'))
    assert service.invalidate(202, session('one')) == 0
    assert service.invalidate(101, session('other')) == 0
    other_env = GoogleCalendarOAuthStateService(replace(config, app_env='production'), clock=lambda: clock['now'])
    assert other_env.invalidate(101, session('one')) == 0
    consumed = service.consume(issued.state)
    assert service.invalidate(101, session('one')) == 1
    with pytest.raises(GoogleCalendarOAuthStateError):
        assert_current(service, consumed)


def test_pending_invalidation_and_newer_attempt_session_policy(foundation):
    service, _, _ = foundation
    first = service.issue(101, session('one'))
    second = service.issue(101, session('two'))
    assert service.invalidate(101, session('one')) == 0
    with pytest.raises(GoogleCalendarOAuthStateError):
        service.consume(first.state)
    assert service.invalidate(101, session('two')) == 1
    with pytest.raises(GoogleCalendarOAuthStateError):
        service.consume(second.state)


def test_newer_attempt_invalidates_already_consumed_provider_receipt(foundation):
    service, _, _ = foundation
    first = service.consume(service.issue(101, session()).state)
    newer = service.issue(101, session('newer'))
    with pytest.raises(GoogleCalendarOAuthStateError):
        assert_current(service, first)
    assert_current(service, service.consume(newer.state))


@pytest.mark.parametrize('operation', ['disconnect', 'reconnect', 'delete_integration_data'])
@pytest.mark.parametrize('phase', ['pending', 'provider-processing'])
def test_gc2_lifecycle_blocks_old_attempts(foundation, operation, phase):
    service, _, _ = foundation
    generation = db.run_write_with_retry(lambda c: queries.create_connection(c, 101, 'verified-account'))
    issued = service.issue(101, session())
    consumed = service.consume(issued.state) if phase == 'provider-processing' else None
    db.run_write_with_retry(lambda c: getattr(queries, operation)(c, 101, 'verified-account', generation))
    if consumed is not None:
        with pytest.raises(GoogleCalendarOAuthStateError):
            assert_current(service, consumed)
    else:
        with pytest.raises(GoogleCalendarOAuthStateError):
            service.consume(issued.state)
    if operation == 'delete_integration_data':
        assert row_for(issued) is None
        # Absence followed by a new connection cannot restore the old receipt.
        db.run_write_with_retry(lambda c: queries.create_connection(c, 101, 'verified-account'))
        if consumed is not None:
            with pytest.raises(GoogleCalendarOAuthStateError):
                assert_current(service, consumed)
    else:
        row = row_for(issued)
        assert row['status'] == 'invalidated' and row['verifier_ciphertext'] is None
        assert 'verified-account' not in repr(row)


def test_first_attempt_no_account_then_deletion_cannot_restore(foundation):
    service, _, _ = foundation
    issued = service.issue(101, session())
    with db.get_db_connection() as conn:
        assert queries.get_connection_state(conn, 101, 'verified-account') is None
    generation = db.run_write_with_retry(lambda c: queries.create_connection(c, 101, 'verified-account'))
    db.run_write_with_retry(lambda c: queries.delete_integration_data(c, 101, 'verified-account', generation))
    with pytest.raises(GoogleCalendarOAuthStateError):
        service.consume(issued.state)
    with db.get_db_connection() as conn:
        assert queries.get_connection_state(conn, 101, 'verified-account') is None


ACCOUNT = 'stable-user'
ACCOUNT_TABLES = (
    'connections', 'credentials', 'credential_publications', 'calendars',
    'sources', 'candidates', 'source_reviews', 'sync_checkpoints', 'sync_progress',
    'pending_events', 'schedule',
)


def integration_snapshot():
    with db.get_db_connection() as conn:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'google_calendar_%'")]
        return {table: [tuple(r) for r in conn.execute(f'SELECT * FROM {table} ORDER BY rowid')]
                for table in tables}


def test_explicit_deletion_erases_account_data_and_blocks_stale_sync(stack):
    service, _, detail, _ = setup_apply(stack)
    transport = stack[2]
    data = command(service, detail)
    result = apply(service, detail, data)
    assert result['status'] == 'applied' and '_accountScope' not in result
    assert apply(service, detail, data) == result
    generation = data['generation']
    other_scope = (101, 'other-account')
    other_owner = (202, ACCOUNT)

    def populate(conn):
        for owner, account in (other_scope, other_owner):
            provision(conn, owner, account, 'other-calendar')
        for calendar in ('checkpoint-calendar', 'pending-calendar'):
            queries.upsert_calendar(conn, 101, ACCOUNT, generation, calendar,
                                    selected=True, timezone_name='UTC')
        for name, disposition in (('new', 'candidate'), ('ignore', 'ignored'),
                                  ('removed', 'source_removed'), ('deleted', 'tour_deleted')):
            occurrence = queries.upsert_source(conn, 101, ACCOUNT, generation, 'cal', name, 'v1')
            if disposition == 'candidate':
                queries.store_candidate(conn, 101, ACCOUNT, generation, 'cal', occurrence,
                                        'v1', source_snapshot={}, draft_content={})
            elif disposition == 'tour_deleted':
                conn.execute("UPDATE google_calendar_sources SET disposition=?, tour_group_id=?, "
                             "confirmation_fingerprint=?, confirmation_revision=? "
                             "WHERE user_id=? AND account_key=? AND occurrence_key=?",
                             (disposition, 'old-deleted-group', 'old-receipt', 'v1', 101, ACCOUNT, occurrence))
            else:
                conn.execute("UPDATE google_calendar_sources SET disposition=? "
                             "WHERE user_id=? AND account_key=? AND occurrence_key=?",
                             (disposition, 101, ACCOUNT, occurrence))
        for owner, key, payload in (
            (101, 'legacy-attributed', result),
            (101, 'legacy-unattributed', {'groupId': 'missing-link'}),
            (101, 'other-account-receipt', {'_accountScope': queries._apply_account_scope(*other_scope)}),
            (202, 'other-owner-receipt', {'_accountScope': queries._apply_account_scope(*other_owner)}),
        ):
            conn.execute('INSERT INTO google_calendar_apply_commands VALUES (?,?,?,?)',
                         (owner, key, 'synthetic-digest', json.dumps(payload)))
        conn.execute("INSERT INTO daily_tips(user_id,tip_date,amount) VALUES (101,'2027-02-01',9)")
        conn.execute("INSERT INTO guide_operator_assignments "
                     "(assignment_id,guide_os_id,company_id,company_name,guide_connection_id,role,"
                     "start_date,end_date,status,offer_event_id,offered_at) "
                     "SELECT 'assignment',guide_os_id,'company','Example','connection','guide',"
                     "'2027-01-01','2027-01-01','accepted','offer','2026-12-01' FROM users WHERE user_id=101")

    db.run_write_with_retry(populate)
    credentials = stored(stack)[1]
    tag = queries.sync_credential_tag(credentials['ciphertext'], credentials['key_version'])
    checkpoint = claim(generation, scope=(101, ACCOUNT, 'checkpoint-calendar'), credential_tag=tag)
    publish(checkpoint, checkpoint='committed-token')
    pending = claim(generation, scope=(101, ACCOUNT, 'pending-calendar'), credential_tag=tag)
    _, pending = publish(pending, page='page-token', effect=lambda conn: queries.stage_sync_events(
        conn, pending, [('pending-event', {'cancelled': False, 'series_id': None})],
        final=False, max_events=1))
    start(service)
    start(service, owner=202)
    grant = queries.google_grant_key(ACCOUNT)
    db.run_write_with_retry(lambda conn: queries.begin_grant_revocation(conn, grant, b'g' * 32, 102))
    before, core_before = integration_snapshot(), core_snapshot()
    assert all(any(row[:2] == (101, ACCOUNT) for row in before['google_calendar_' + name])
               for name in ACCOUNT_TABLES if name != 'schedule')
    assert any(row[1:3] == (101, ACCOUNT) for row in before['google_calendar_schedule'])
    calls = list(transport.calls)

    service.delete_integration_data(101, ACCOUNT, generation)

    after = integration_snapshot()
    for name in ACCOUNT_TABLES:
        table = 'google_calendar_' + name
        offset = 1 if name == 'schedule' else 0
        assert after[table] == [row for row in before[table] if row[offset:offset + 2] != (101, ACCOUNT)]
    for name in ('oauth_attempts', 'oauth_epochs'):
        table = 'google_calendar_' + name
        owner_offset = 1 if name == 'oauth_attempts' else 0
        assert after[table] == [row for row in before[table] if row[owner_offset] == 202]
    assert {row[1] for row in after['google_calendar_apply_commands']} == {
        'legacy-unattributed', 'other-account-receipt', 'other-owner-receipt',
    }
    assert after['google_calendar_grant_fences'] == before['google_calendar_grant_fences']
    assert core_snapshot() == core_before and core_before['guide_operator_assignments']
    assert core_before['tours'] and core_before['daily_tips']
    assert transport.calls == calls
    with pytest.raises(queries.GoogleGrantFenceError):
        db.run_write_with_retry(lambda conn: queries.grant_publication_epoch(conn, ACCOUNT))
    with pytest.raises(queries.GoogleCalendarStorageError):
        publish(pending, now=103, checkpoint='stale', effect=lambda conn: pytest.fail('stale effect'))
    with pytest.raises(connection.GoogleCalendarConnectionError):
        apply(service, detail, data)


def test_delete_disconnected_account_missing_and_foreign_fail_closed(stack):
    service, _, detail, _ = setup_apply(stack)
    data = command(service, detail)
    receipt = apply(service, detail, data)
    db.run_write_with_retry(lambda conn: conn.execute(
        'UPDATE google_calendar_apply_commands SET result_json=? WHERE user_id=? AND command_key=?',
        (json.dumps(receipt), 101, data['commandKey'])))
    asyncio.run(service.disconnect(101, ACCOUNT))
    assert apply(service, detail, data) == receipt
    state, _ = stored(stack)
    generation = state['generation']
    # The command does not need a configured or initialized Google runtime.
    delete_local = connection.GoogleCalendarConnectionService.delete_integration_data
    before = integration_snapshot()
    for owner, account, version in ((202, ACCOUNT, generation), (101, 'foreign', generation),
                                    (101, ACCOUNT, data['generation']), (101, ACCOUNT, True)):
        with pytest.raises(connection.GoogleCalendarConnectionError) as rejected:
            delete_local(owner, account, version)
        assert str(rejected.value) == str(connection.GoogleCalendarConnectionError())
    assert integration_snapshot() == before
    delete_local(101, ACCOUNT, generation)
    assert stored(stack) == (None, None)
    after = integration_snapshot()
    assert not after['google_calendar_apply_commands']
    with pytest.raises(connection.GoogleCalendarConnectionError):
        delete_local(101, ACCOUNT, generation)
    assert integration_snapshot() == after


def test_delete_with_expired_authorization_needs_no_refresh(stack):
    service, _, transport, _, clock = stack
    seed(stack)
    generation = stored(stack)[0]['generation']
    clock['now'] += 24 * 3600
    calls = list(transport.calls)
    service.delete_integration_data(101, ACCOUNT, generation)
    assert stored(stack) == (None, None)
    assert transport.calls == calls


def test_unattributable_legacy_receipt_is_retained_and_cannot_replay(stack):
    service, _, detail, _ = setup_apply(stack)
    data = command(service, detail)
    receipt = apply(service, detail, data)

    def lose_legacy_link(conn):
        conn.execute('UPDATE google_calendar_apply_commands SET result_json=? WHERE user_id=? AND command_key=?',
                     (json.dumps(receipt), 101, data['commandKey']))
        conn.execute('DELETE FROM google_calendar_sources WHERE user_id=? AND account_key=?', (101, ACCOUNT))

    db.run_write_with_retry(lose_legacy_link)
    before = integration_snapshot()['google_calendar_apply_commands']
    with pytest.raises(connection.GoogleCalendarCandidateStale):
        apply(service, detail, data)
    service.delete_integration_data(101, ACCOUNT, data['generation'])
    assert integration_snapshot()['google_calendar_apply_commands'] == before
    with pytest.raises(connection.GoogleCalendarCandidateStale):
        apply(service, detail, data)


def test_delete_rollback_and_explicit_reconnect_import(stack):
    service, _, detail, old_tour = setup_apply(stack)
    data = command(service, detail)
    apply(service, detail, data)
    start(service)
    core_before, before = core_snapshot(), integration_snapshot()
    db.run_write_with_retry(lambda conn: conn.execute(
        "CREATE TRIGGER deletion_failure BEFORE DELETE ON google_calendar_connections "
        "BEGIN SELECT RAISE(ABORT, 'injected deletion failure'); END"))
    with pytest.raises(sqlite3.IntegrityError, match='injected deletion failure'):
        service.delete_integration_data(101, ACCOUNT, data['generation'])
    assert integration_snapshot() == before
    db.run_write_with_retry(lambda conn: conn.execute('DROP TRIGGER deletion_failure'))
    service.delete_integration_data(101, ACCOUNT, data['generation'])
    assert core_snapshot() == core_before
    _, _, new_detail = seeded(stack)
    assert new_detail['generation'] > data['generation']
    assert core_snapshot() == core_before  # Reconnect and load only recreate a candidate.
    with pytest.raises(connection.GoogleCalendarConnectionError):
        apply(service, detail, data)
    draft = dict(new_detail['draft'], startDate='2027-03-01', endDate='2027-03-02')
    new_detail = service.mutate_candidate(
        101, ACCOUNT, new_detail['id'], body(new_detail, draft=draft, dailyRate='19'))
    new_tour = confirm(service, new_detail, confirm_body(new_detail))
    assert new_tour['status'] == 'created' and new_tour['entryId'] != old_tour['entryId']
    assert set(core_before['tours']).issubset(core_snapshot()['tours'])


@pytest.mark.parametrize('operation', ['callback', 'refresh'])
def test_delete_fences_provider_response_in_flight(stack, operation):
    service, _, transport, _, _ = stack
    seed(stack)
    queue_connection(transport)
    request = (service.callback(start(service), code='synthetic-code') if operation == 'callback'
               else service.refresh(101, ACCOUNT))

    async def scenario():
        waiting, release = asyncio.Event(), asyncio.Event()

        async def pause():
            waiting.set()
            await release.wait()

        transport.hook = pause
        task = asyncio.create_task(request)
        await asyncio.wait_for(waiting.wait(), timeout=5)
        generation = stored(stack)[0]['generation']
        service.delete_integration_data(101, ACCOUNT, generation)
        released_state = integration_snapshot()
        release.set()
        if operation == 'callback':
            with pytest.raises(GoogleCalendarOAuthStateError):
                await task
        else:
            assert (await task).status == 'stale'
        assert integration_snapshot() == released_state

    asyncio.run(scenario())


def test_delete_commits_before_in_flight_apply(stack, monkeypatch):
    service, _, detail, _ = setup_apply(stack)
    data = command(service, detail)
    ready, release = Event(), Event()
    write = db.run_write_with_retry

    def interleave(operation):
        if operation.__name__ == 'apply':
            ready.set()
            assert release.wait(5)
        return write(operation)

    monkeypatch.setattr(connection, 'run_write_with_retry', interleave)
    core_before = core_snapshot()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(apply, service, detail, data)
        try:
            assert ready.wait(5)
            service.delete_integration_data(101, ACCOUNT, data['generation'])
        finally:
            release.set()
        with pytest.raises(connection.GoogleCalendarConnectionError):
            future.result(timeout=5)
    assert core_snapshot() == core_before
    assert not integration_snapshot()['google_calendar_apply_commands']


def test_lifecycle_invalidation_does_not_touch_other_owner(foundation):
    service, _, _ = foundation
    generation = db.run_write_with_retry(lambda c: queries.create_connection(c, 202, 'other-account'))
    issued = service.issue(101, session())
    db.run_write_with_retry(lambda c: queries.disconnect(c, 202, 'other-account', generation))
    assert service.consume(issued.state).owner_user_id == 101


def test_bounded_expiry_cleanup_owner_environment_and_guard(foundation):
    service, config, clock = foundation
    for _ in range(4):
        service.issue(101, session())
    other = service.issue(202, session())
    production = GoogleCalendarOAuthStateService(replace(config, app_env='production'), clock=lambda: clock['now'])
    prod = production.issue(101, session())
    clock['now'] += ATTEMPT_TTL_SECONDS
    fresh = service.issue(101, session())
    assert service.cleanup(101, limit=2) == 2
    assert service.cleanup(101, limit=2) == 2
    assert service.cleanup(101) == 0
    assert row_for(other) and row_for(prod)
    assert service.consume(fresh.state).owner_user_id == 101


@pytest.mark.parametrize('limit', [0, 101, True, '10'])
def test_invalid_cleanup_bound(foundation, limit):
    with pytest.raises(GoogleCalendarOAuthStateError):
        foundation[0].cleanup(101, limit=limit)


def test_consume_caller_transaction_rollback(foundation):
    service, config, clock = foundation
    issued = service.issue(101, session())
    with db.get_db_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        with pytest.raises(RuntimeError):
            result = queries.consume_oauth_attempt(conn, 'staging', digest(issued),
                config.redirect_uri, hashlib.sha256(config.client_id.encode()).digest(), clock['now'])
            assert result is not None and conn.in_transaction
            raise RuntimeError('injected failure')
        conn.rollback()
    assert service.consume(issued.state).owner_user_id == 101


def test_failed_issue_does_not_supersede_previous_attempt(foundation, monkeypatch):
    service, _, _ = foundation
    issued = service.issue(101, session())
    def fail(*args, **kwargs):
        raise sqlite3.IntegrityError('synthetic database detail must not escape')
    monkeypatch.setattr(queries, 'insert_oauth_attempt', fail)
    with pytest.raises(GoogleCalendarOAuthStateError) as error:
        service.issue(101, session('new'))
    assert str(error.value) == 'Google Calendar authorization attempt unavailable'
    assert error.value.__suppress_context__
    assert service.consume(issued.state).owner_user_id == 101


def test_disconnect_rollback_restores_attempt_and_current_guard(foundation):
    service, _, _ = foundation
    generation = db.run_write_with_retry(lambda c: queries.create_connection(c, 101, 'verified-account'))
    consumed = service.consume(service.issue(101, session()).state)
    def operation(conn):
        queries.disconnect(conn, 101, 'verified-account', generation)
        raise RuntimeError('injected lifecycle failure')
    with pytest.raises(RuntimeError):
        db.run_write_with_retry(operation)
    assert_current(service, consumed)


def test_expired_receipt_and_no_provider_failure_reopen(foundation):
    service, _, clock = foundation
    issued = service.issue(101, session())
    consumed = service.consume(issued.state)
    # A provider timeout/denial in future orchestration must never rerun consume.
    with pytest.raises(GoogleCalendarOAuthStateError):
        service.consume(issued.state)
    clock['now'] = consumed.expires_at
    with pytest.raises(GoogleCalendarOAuthStateError):
        assert_current(service, consumed)
    assert service.cleanup(101) == 1
    with pytest.raises(GoogleCalendarOAuthStateError):
        assert_current(service, consumed)


def test_disabled_and_private_representations_errors(foundation, caplog):
    service, config, clock = foundation
    issued = service.issue(101, session())
    consumed = service.consume(issued.state)
    representations = repr(service) + repr(issued) + repr(consumed)
    assert issued.state not in representations and consumed.verifier not in representations
    assert '101' not in representations and 'initiating-session' not in representations
    disabled = GoogleCalendarOAuthStateService(GoogleCalendarSettings(), clock=lambda: clock['now'])
    for action in [lambda: disabled.issue(101, session()), lambda: disabled.consume(issued.state),
                   lambda: disabled.invalidate(101, session()), lambda: disabled.cleanup(101),
                   lambda: db.run_write_with_retry(lambda c: disabled.assert_current(c, consumed))]:
        with pytest.raises(GoogleCalendarOAuthStateError) as error:
            action()
        assert str(error.value) == 'Google Calendar authorization attempt unavailable'
    assert caplog.text == ''


@pytest.mark.parametrize('owner,binding', [(True, session()), (0, session()),
    (101, 'synthetic-bearer-must-not-be-accepted'), (101, b'short'), (None, session())])
def test_invalid_initiator_binding(foundation, owner, binding):
    with pytest.raises(GoogleCalendarOAuthStateError):
        foundation[0].issue(owner, binding)


@pytest.mark.parametrize('changed', ['redirect', 'client'])
def test_consumed_receipt_rejects_changed_server_configuration(foundation, changed):
    service, config, clock = foundation
    consumed = service.consume(service.issue(101, session()).state)
    config = replace(config, redirect_uri='https://staging.example.invalid/changed') if changed == 'redirect' else replace(config, client_id='changed-client')
    other = GoogleCalendarOAuthStateService(config, clock=lambda: clock['now'])
    with pytest.raises(GoogleCalendarOAuthStateError):
        assert_current(other, consumed)


def test_final_guard_requires_caller_write_transaction(foundation):
    service, _, _ = foundation
    consumed = service.consume(service.issue(101, session()).state)
    with db.get_db_connection() as conn:
        with pytest.raises(GoogleCalendarOAuthStateError):
            service.assert_current(conn, consumed)
    assert_current(service, consumed)
