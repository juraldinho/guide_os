"""GC3b1 acceptance: synthetic sessions, ephemeral keys, fake time, temp DB."""
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import secrets
import socket
import sqlite3
from threading import Barrier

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


def session(label='initiating-session'):
    return hashlib.sha256(label.encode()).digest()


def digest(issued):
    return hashlib.sha256(issued.state.encode('ascii')).digest()


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('OAuth state foundation must not use network')
    monkeypatch.setattr(socket, 'socket', forbidden)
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
        return dict(conn.execute('SELECT * FROM google_calendar_oauth_attempts WHERE state_digest=?',
                                  (digest(issued),)).fetchone())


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
    row = row_for(issued)
    assert row['status'] == 'invalidated' and row['verifier_ciphertext'] is None
    assert 'verified-account' not in repr(row)
    if operation == 'delete_integration_data':
        # Absence followed by a new connection cannot restore the old receipt.
        db.run_write_with_retry(lambda c: queries.create_connection(c, 101, 'verified-account'))
        if consumed is not None:
            with pytest.raises(GoogleCalendarOAuthStateError):
                assert_current(service, consumed)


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
