"""GC10a2 writes against isolated SQLite databases and an injected clock."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
import hashlib
import sqlite3
from threading import Barrier

import pytest

from database import db
from database import google_calendar_queries as gc
from database.queries import create_tour, delete_tours_by_group_id, register_user

OWNER, ACCOUNT, CALENDAR = 101, 'synthetic-account', 'synthetic-calendar'
SCOPE = (OWNER, ACCOUNT, CALENDAR)
START = datetime.fromisoformat('2027-01-15T00:00:00+05:00')
END = datetime.fromisoformat('2028-01-15T00:00:00+05:00')
KEY_VERSION = 'v1'
CIPHER = b'synthetic-ciphertext'
TAG = gc.sync_credential_tag(CIPHER, KEY_VERSION)
EMPTY = hashlib.sha256(b'[]').digest()
NEW_PAGE = hashlib.sha256(b'new page').digest()
write = db.run_write_with_retry


def provision(conn, owner=OWNER, account=ACCOUNT, calendar=CALENDAR, generation=None):
    if generation is None:
        generation = gc.create_connection(conn, owner, account)
        gc.store_credentials(conn, owner, account, generation, CIPHER, KEY_VERSION)
    gc.upsert_calendar(conn, owner, account, generation, calendar, selected=True, timezone_name='Asia/Tashkent')
    return generation


@pytest.fixture
def generation():
    register_user(OWNER)
    register_user(202)
    return write(provision)


def claim(generation, now=100, scope=SCOPE, **options):
    defaults = dict(grant_epoch=0, credential_tag=TAG, query_version='gc10-expanded-v1',
                    window_start=START, window_end=END, lease_seconds=10)
    return write(lambda c: gc.claim_sync(c, *scope, generation, now=now, **(defaults | options)))


def publish(job, *, now=101, page=None, checkpoint=None, effect=lambda c: None, digest=EMPTY):
    return write(lambda c: gc.publish_sync_page(
        c, job, now=now, page_digest=digest, apply_page=effect,
        next_page_token=page, next_sync_token=checkpoint))


def state():
    with db.get_db_connection() as c:
        p = gc._sync_progress(c, SCOPE)
        k = gc._sync_checkpoint(c, SCOPE)
        return (dict(p) if p else None, dict(k) if k else None)


def effect(job, event):
    def store(conn):
        return gc.upsert_source(conn, *job.scope[:2], job.generation, job.scope[2],
                                event, 'revision-1')
    return store


def test_fresh_and_additive_repeat_migration_preserves_legacy_and_sync_data(generation):
    def old_schema(c):
        found = c.execute("SELECT name FROM sqlite_master WHERE name LIKE 'google_calendar_sync_%'").fetchall()
        assert len(found) == 3
        c.execute("DROP TRIGGER google_calendar_sync_invalidate_selection")
        c.execute("DROP TABLE google_calendar_sync_progress")
        c.execute("DROP TABLE google_calendar_sync_checkpoints")
        c.execute("UPDATE google_calendar_calendars SET checkpoint='legacy-unused'")
        gc.upsert_source(c, OWNER, ACCOUNT, generation, CALENDAR, 'old-event', 'old-revision')
    write(old_schema)
    db.init_db()
    job = claim(generation)
    assert job.mode == 'initial' and job.sync_token is None
    publish(job, checkpoint='checkpoint')
    before = state()
    db.init_db()
    db.init_db()
    assert state() == before
    with db.get_db_connection() as c:
        assert not c.execute('PRAGMA foreign_key_check').fetchall()
        assert gc.list_calendars(c, OWNER, ACCOUNT)[0]['checkpoint'] == 'legacy-unused'
        assert gc.get_source(c, *SCOPE, gc.occurrence_identity('old-event')[0]) is not None


def test_independent_connections_have_one_claim_and_expired_holder_is_fenced(generation):
    barrier = Barrier(2)

    def acquire():
        barrier.wait(timeout=5)
        try:
            return claim(generation)
        except gc.GoogleCalendarSyncBusy:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        callers = [pool.submit(acquire) for _ in range(2)]
        results = [result.result(timeout=10) for result in callers]
    [first] = [job for job in results if job is not None]
    assert results.count(None) == 1
    status, next_page = publish(first, page='first-continuation', effect=effect(first, 'first-event'))
    assert status == 'advanced'
    with pytest.raises(gc.GoogleCalendarSyncBusy):
        claim(generation, now=109, restart=True)
    with pytest.raises(gc.GoogleCalendarStorageError, match='Stale synchronization claim'):
        publish(next_page, now=110, checkpoint='expired')
    resumed = claim(generation, now=110)
    assert resumed.claim_epoch > first.claim_epoch
    assert (resumed.position, resumed.page_token, resumed.lease_until) == (1, 'first-continuation', 120)
    with pytest.raises(gc.GoogleCalendarStorageError, match='Stale synchronization claim'):
        publish(next_page, now=111, checkpoint='stale')
    assert publish(resumed, now=111, checkpoint='checkpoint') == ('completed', None)


def test_owner_account_and_calendar_coordination_are_independent(generation):
    primary = claim(generation)
    isolated = [
        ((202, ACCOUNT, CALENDAR), write(lambda c: provision(c, 202))),
        ((OWNER, 'other-account', CALENDAR), write(lambda c: provision(c, account='other-account'))),
        ((OWNER, ACCOUNT, 'other-calendar'), write(lambda c: provision(c, calendar='other-calendar', generation=generation))),
    ]
    for scope, other_generation in isolated:
        other = claim(other_generation, scope=scope)
        with pytest.raises(gc.GoogleCalendarStorageError):
            publish(replace(primary, scope=scope), checkpoint='foreign')
        publish(other, checkpoint='other-checkpoint')
    assert state()[1] is None
    with pytest.raises(gc.GoogleCalendarStorageError):
        claim(generation, scope=(OWNER, ACCOUNT, 'missing-calendar'))
    with db.get_db_connection() as c:
        c.execute('BEGIN IMMEDIATE')
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("UPDATE google_calendar_sync_progress SET calendar_key='missing' WHERE claim_epoch=?",
                      (primary.claim_epoch,))


@pytest.mark.parametrize('change', ['generation', 'reselection', 'timezone', 'disconnect',
                                    'reconnect', 'delete', 'credentials', 'grant'])
def test_lifecycle_changes_prevent_old_progress_publication(generation, change):
    first = claim(generation)
    _, pending = publish(first, page='continuation')

    def invalidate(c):
        if change == 'generation':
            return gc.advance_work_generation(c, OWNER, ACCOUNT, generation)
        if change in ('reselection', 'timezone'):
            if change == 'reselection':
                gc.upsert_calendar(c, *SCOPE[:2], generation, CALENDAR, selected=False, timezone_name='Asia/Tashkent')
            gc.upsert_calendar(c, *SCOPE[:2], generation, CALENDAR,
                               selected=True, timezone_name='UTC' if change == 'timezone' else 'Asia/Tashkent')
            return generation
        if change in ('disconnect', 'reconnect'):
            return getattr(gc, change)(c, OWNER, ACCOUNT, generation)
        if change == 'delete':
            gc.delete_integration_data(c, OWNER, ACCOUNT, generation)
            return provision(c)
        if change == 'credentials':
            gc.store_credentials(c, OWNER, ACCOUNT, generation, b'new-cipher', KEY_VERSION)
            return generation
        return gc.begin_grant_revocation(c, gc.google_grant_key(ACCOUNT), b'g' * 32, 102)

    current = write(invalidate)
    with pytest.raises(gc.GoogleCalendarStorageError):
        publish(pending, now=103, checkpoint='stale', effect=lambda c: pytest.fail('stale effect'))
    if change in ('reselection', 'timezone', 'disconnect', 'reconnect', 'delete'):
        assert state() == (None, None)
    if change in ('reselection', 'timezone', 'delete', 'generation', 'credentials'):
        opts = {'credential_tag': gc.sync_credential_tag(b'new-cipher', KEY_VERSION)} if change == 'credentials' else {}
        replacement = claim(current, now=104, **opts)
        assert (replacement.position, replacement.page_token) == (0, None)


def test_missing_credentials_and_old_grant_publications_cannot_claim(generation):
    write(lambda c: c.execute('DELETE FROM google_calendar_credentials'))
    with pytest.raises(gc.GoogleCalendarStorageError):
        claim(generation)
    write(lambda c: gc.store_credentials(c, OWNER, ACCOUNT, generation, CIPHER, KEY_VERSION))
    epoch = write(lambda c: gc.begin_grant_revocation(c, gc.google_grant_key(ACCOUNT), b'g' * 32, 100))
    write(lambda c: c.execute("UPDATE google_calendar_grant_fences SET phase='clear',operation_id=NULL"))
    with pytest.raises(gc.GoogleCalendarStorageError):
        claim(generation, grant_epoch=epoch)
    write(lambda c: gc.store_credentials(c, OWNER, ACCOUNT, generation, CIPHER, KEY_VERSION, grant_epoch=epoch))
    assert claim(generation, grant_epoch=epoch).grant_epoch == epoch


def test_unchanged_calendar_metadata_preserves_claim_but_mutating_effect_cannot_publish(generation):
    job = claim(generation)
    write(lambda c: provision(c, generation=generation))
    previous = state()

    def invalidate_inside_effect(c):
        gc.upsert_calendar(c, OWNER, ACCOUNT, generation, CALENDAR,
                           selected=False, timezone_name='Asia/Tashkent')

    with pytest.raises(gc.GoogleCalendarStorageError):
        publish(job, checkpoint='must-not-commit', effect=invalidate_inside_effect)
    assert state() == previous
    assert publish(job, checkpoint='committed') == ('completed', None)


def test_pending_and_committed_checkpoints_are_separate(generation):
    first = claim(generation)
    with pytest.raises(gc.GoogleCalendarStorageError):
        publish(first)
    with pytest.raises(gc.GoogleCalendarStorageError):
        publish(first, page='continuation', checkpoint='invalid')
    publish(first, checkpoint='committed-1')
    delta = claim(generation, now=102)
    assert (delta.mode, delta.sync_token, delta.position) == ('incremental', 'committed-1', 0)
    status, pending = publish(delta, now=103, page='next')
    assert status == 'advanced' and pending.sync_token == 'committed-1'
    assert state()[1]['sync_token'] == 'committed-1'
    assert publish(pending, now=104, checkpoint='committed-2') == ('completed', None)
    assert state()[1]['sync_token'] == 'committed-2'
    assert claim(generation, now=105).sync_token == 'committed-2'


def test_exact_duplicate_is_noop_and_conflicting_or_old_page_does_not_write(generation):
    first = claim(generation)
    effect_calls = []
    def apply(c):
        effect_calls.append(1)
        effect(first, 'test-event')(c)
    _, pending = publish(first, page='next', effect=apply)
    assert publish(first, page='next', effect=apply) == ('replayed', pending)
    assert len(effect_calls) == 1
    for changes in ({'digest': NEW_PAGE}, {'page': 'different'}):
        with pytest.raises(gc.GoogleCalendarStorageError):
            publish(first, **({'page': 'next', 'effect': apply} | changes))
    with pytest.raises(gc.GoogleCalendarStorageError):
        publish(replace(pending, page_token='foreign'), checkpoint='forged')
    with pytest.raises(gc.GoogleCalendarStorageError):
        publish(pending, page='next')
    _, final = publish(pending, page='third')
    with pytest.raises(gc.GoogleCalendarStorageError):
        publish(final, page='next')
    with pytest.raises(gc.GoogleCalendarStorageError):
        publish(first, page='next')
    assert publish(final, checkpoint='done', effect=apply) == ('completed', None)
    assert publish(final, checkpoint='done', effect=apply) == ('replayed', None)
    assert len(effect_calls) == 2
    with pytest.raises(gc.GoogleCalendarStorageError):
        publish(final, checkpoint='other')


@pytest.mark.parametrize('terminal', [False, True])
def test_page_effects_and_progress_rollback_atomically(generation, terminal):
    job = claim(generation)
    args = {'checkpoint': 'terminal'} if terminal else {'page': 'continuation'}
    before = state()
    def crash(c):
        effect(job, 'test-event')(c)
        raise RuntimeError("injected")
    with pytest.raises(RuntimeError, match="injected"):
        publish(job, effect=crash, **args)
    assert state() == before
    with db.get_db_connection() as c:
        assert gc.get_source(c, *SCOPE, gc.occurrence_identity('test-event')[0]) is None

    # Inject after publication as well to prove the helper does not commit.
    with pytest.raises(RuntimeError, match="injected"):
        def abort_after_publication(c):
            gc.publish_sync_page(c, job, now=101, page_digest=EMPTY, apply_page=effect(job, 'test-event'),
                                 next_page_token=args.get('page'), next_sync_token=args.get('checkpoint'))
            raise RuntimeError("injected after progress")
        write(abort_after_publication)
    assert state() == before
    with db.get_db_connection() as c:
        assert gc.get_source(c, *SCOPE, gc.occurrence_identity('test-event')[0]) is None


def test_window_or_query_change_cannot_reuse_incompatible_cursor_or_checkpoint(generation):
    first = claim(generation)
    publish(first, checkpoint='old-window')
    delta = claim(generation, now=102)
    _, pending = publish(delta, now=103, page='delta-next')
    rolled = dict(window_start=START + timedelta(days=1), window_end=END + timedelta(days=1))
    with pytest.raises(gc.GoogleCalendarSyncBusy):
        claim(generation, now=104, **rolled)
    new_window = claim(generation, now=112, **rolled)
    assert (new_window.mode, new_window.position, new_window.page_token, new_window.sync_token) == (
        'initial', 0, None, None)
    assert state()[1]['sync_token'] == 'old-window'
    with pytest.raises(gc.GoogleCalendarStorageError):
        publish(pending, now=113, checkpoint='stale')
    with pytest.raises(gc.GoogleCalendarStorageError):
        publish(replace(new_window, query_version='forged'), now=113, checkpoint='bad')
    publish(new_window, now=113, checkpoint='new-window')
    changed_profile = claim(generation, now=114, **rolled, query_version='gc10-expanded-v2')
    assert changed_profile.mode == 'initial' and changed_profile.sync_token is None


def test_410_transition_and_crash_resume_leave_domain_data_intact(generation):
    first = claim(generation)
    publish(first, checkpoint='old-checkpoint')
    create_tour(OWNER, 'company', 'city', '2027-04-01', '2027-04-02', 'reserved', tour_group_id='linked-tour')
    create_tour(OWNER, 'company', 'city', '2027-05-01', '2027-05-02', 'reserved', tour_group_id='deleted-tour')
    def fixtures(c):
        for name in ('candidate', 'ignore', 'removed', 'linked', 'deleted'):
            key = effect(first, name)(c)
            gc.store_candidate(c, OWNER, ACCOUNT, generation, CALENDAR, key, 'revision-1',
                               source_snapshot={'normalized': {'title': 'provider title'}},
                               draft_content={'title': 'local override'}, daily_rate=12, rate_explicit=True)
            if name in ('linked', 'deleted'):
                gc.link_tour_group(c, OWNER, ACCOUNT, generation, CALENDAR, key, f'{name}-tour', 'confirmation-record')
            elif name in ('ignore', 'removed'):
                gc.suppress_source(c, OWNER, ACCOUNT, generation, CALENDAR, key,
                                   'ignored' if name == 'ignore' else 'source_removed')
        c.execute("INSERT INTO google_calendar_apply_commands VALUES (?, 'command', 'fingerprint', '{}')", (OWNER,))
    write(fixtures)
    assert delete_tours_by_group_id(OWNER, 'deleted-tour') == 1
    with db.get_db_connection() as c:
        assert gc.get_source(c, *SCOPE, gc.occurrence_identity('deleted')[0])['disposition'] == 'tour_deleted'

    def domain():
        with db.get_db_connection() as c:
            return {table: [tuple(row) for row in c.execute(f'SELECT * FROM {table} ORDER BY rowid')]
                    for table in ('tours', 'google_calendar_sources', 'google_calendar_candidates',
                                  'google_calendar_source_reviews', 'google_calendar_apply_commands')}

    before = domain()
    delta = claim(generation, now=102)
    _, delta_page = publish(delta, now=103, page='delta-next')
    with pytest.raises(gc.GoogleCalendarStorageError):
        write(lambda c: gc.require_sync_rescan(c, delta, now=104))
    recovery = write(lambda c: gc.require_sync_rescan(c, delta_page, now=104))
    assert recovery.claim_epoch > delta_page.claim_epoch
    assert (recovery.mode, recovery.position, recovery.sync_token, recovery.page_token) == ('recovery', 0, None, None)
    assert state()[1]['sync_token'] == 'old-checkpoint' and state()[1]['needs_rescan'] == 1
    with pytest.raises(gc.GoogleCalendarStorageError):
        publish(delta_page, now=105, checkpoint='stale')
    with pytest.raises(gc.GoogleCalendarStorageError):
        write(lambda c: gc.require_sync_rescan(c, recovery, now=105))
    assert before == domain()
    assert publish(recovery, now=105, page='recovery-next')[0] == 'advanced'
    resumed = claim(generation, now=112)
    assert (resumed.mode, resumed.position, resumed.page_token) == ('recovery', 1, 'recovery-next')
    restarted = claim(generation, now=122, restart=True)
    assert (restarted.mode, restarted.position, restarted.page_token) == ('recovery', 0, None)
    publish(restarted, now=123, checkpoint='fresh-checkpoint')
    assert state()[1]['needs_rescan'] == 0
    assert before == domain()


def test_page_budget_fails_closed_and_explicit_restart_reuses_prior_checkpoint(generation):
    publish(claim(generation), checkpoint='retained')
    job = claim(generation, now=102)
    for i in range(99):
        _, job = publish(job, now=103, page=f'page-{i}')
    with pytest.raises(gc.GoogleCalendarStorageError, match='page limit'):
        publish(job, now=104, page='page-99')
    assert state()[1]['sync_token'] == 'retained'
    restarted = claim(generation, now=112, restart=True)
    assert (restarted.mode, restarted.position, restarted.sync_token) == ('incremental', 0, 'retained')


def test_storage_helpers_require_caller_owned_transaction_and_redact_claim(generation):
    job = claim(generation)
    with db.get_db_connection() as c:
        with pytest.raises(gc.GoogleCalendarStorageError, match='Caller write transaction required'):
            gc.publish_sync_page(c, job, now=101, page_digest=EMPTY, apply_page=lambda _: None, next_sync_token='token')
    publish(job, checkpoint='private-checkpoint')
    delta = claim(generation, now=102)
    assert 'private-checkpoint' not in repr(delta)
    assert ACCOUNT not in repr(delta)
