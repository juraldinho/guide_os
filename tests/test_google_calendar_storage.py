"""GC2 acceptance tests: synthetic provider data and pytest's temporary DB only."""
import sqlite3

import pytest

from database import db
from database import google_calendar_queries as gc
from database.queries import create_tour, register_user, delete_tours_by_group_id


@pytest.fixture
def storage():
    register_user(101)
    register_user(202)
    with db.get_db_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        generation = gc.create_connection(conn, 101, 'opaque-account')
        gc.upsert_calendar(conn, 101, 'opaque-account', generation, 'calendar',
                           selected=True, timezone_name='Asia/Tashkent')
        conn.commit()
    return generation


def write(operation):
    return db.run_write_with_retry(operation)


def source(conn, generation, event='event', **kwargs):
    return gc.upsert_source(conn, 101, 'opaque-account', generation,
                            'calendar', event, 'revision-1', **kwargs)


def candidate(conn, generation, key, **kwargs):
    gc.store_candidate(conn, 101, 'opaque-account', generation, 'calendar', key,
                       'revision-1', source_snapshot={'description': 'synthetic content'},
                       draft_content={'note': 'synthetic draft'}, **kwargs)


def tour(owner=101, group='group'):
    return create_tour(owner, 'synthetic company', 'synthetic city', '2026-11-01',
                       '2026-11-03', 'reserved', income=10, tour_group_id=group)


def test_fresh_and_repeated_initialization(storage):
    key = write(lambda c: source(c, storage))
    db.init_db()
    db.init_db()
    with db.get_db_connection() as conn:
        assert gc.get_source(conn, 101, 'opaque-account', 'calendar', key)
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()


def test_additive_pre_gc2_database_preserves_tours(tmp_path, monkeypatch):
    # Synthetic legacy schema only; no filesystem DB or real user data is copied.
    path = tmp_path / 'legacy.db'
    with sqlite3.connect(path) as conn:
        conn.executescript('''
            CREATE TABLE users(user_id INTEGER PRIMARY KEY);
            INSERT INTO users VALUES(101);
            CREATE TABLE tours(id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL, company TEXT NOT NULL, city TEXT NOT NULL,
                start_date TEXT NOT NULL, end_date TEXT NOT NULL, status TEXT NOT NULL,
                income INTEGER, payment_status TEXT DEFAULT 'unpaid', note TEXT,
                entry_type TEXT NOT NULL DEFAULT 'tour', tour_group_id TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP);
            INSERT INTO tours(user_id,company,city,start_date,end_date,status,income)
                VALUES(101,'synthetic','city','2026-11-01','2026-11-03','reserved',25);
        ''')
    monkeypatch.setattr(db, 'DB_PATH', str(path))
    db.init_db()
    db.init_db()
    with db.get_db_connection() as conn:
        row = conn.execute('SELECT * FROM tours').fetchone()
        assert (row['user_id'], row['company'], row['income'], row['end_date']) == (
            101, 'synthetic', 25, '2026-11-03')
        assert not conn.execute('SELECT * FROM google_calendar_sources').fetchall()
        assert gc.get_connection_state(conn, 101, 'opaque-account') is None


def test_owner_queries_and_composite_child_constraints(storage):
    key = write(lambda c: source(c, storage))
    with db.get_db_connection() as conn:
        assert gc.get_connection_state(conn, 202, 'opaque-account') is None
        assert gc.get_source(conn, 202, 'opaque-account', 'calendar', key) is None
        assert gc.get_candidate(conn, 202, 'opaque-account', 'calendar', key) is None
        assert gc.get_credentials(conn, 202, 'opaque-account') is None
        assert gc.list_calendars(conn, 202, 'opaque-account') == []
    with pytest.raises(gc.GoogleCalendarStorageError):
        write(lambda c: gc.upsert_calendar(c, 202, 'opaque-account', storage,
                                          'calendar', selected=True, timezone_name='UTC'))
    # Bypass helpers: DB must independently reject references to another owner.
    sqls = [
        ("INSERT INTO google_calendar_credentials VALUES (?,?,?,?)",
         (202, 'opaque-account', b'synthetic-ciphertext', 'v1')),
        ("INSERT INTO google_calendar_calendars VALUES (?,?,?,?,?,?)",
         (202, 'opaque-account', 'calendar', 1, 'UTC', None)),
        ("INSERT INTO google_calendar_sources(user_id,account_key,calendar_key,"
         "occurrence_key,event_id,source_revision) VALUES(?,?,?,?,?,?)",
         (202, 'opaque-account', 'calendar', key, 'event', 'r')),
        ("INSERT INTO google_calendar_candidates VALUES (?,?,?,?,?,?,?,?,?,?)",
         (202, 'opaque-account', 'calendar', key, storage, 'r', '{}', '{}', None, 0)),
    ]
    for sql, params in sqls:
        with pytest.raises(sqlite3.IntegrityError):
            write(lambda c: c.execute(sql, params))


def test_namespace_uniqueness(storage):
    key = write(lambda c: source(c, storage))
    assert write(lambda c: source(c, storage)) == key
    def operation(conn):
        for owner, account, calendar in [(202, 'opaque-account', 'calendar'),
                                         (101, 'other-account', 'calendar'),
                                         (101, 'opaque-account', 'other-calendar')]:
            state = gc.get_connection_state(conn, owner, account)
            generation = state['generation'] if state else gc.create_connection(conn, owner, account)
            gc.upsert_calendar(conn, owner, account, generation, calendar,
                               selected=True, timezone_name='UTC')
            assert gc.upsert_source(conn, owner, account, generation, calendar,
                                    'event', 'r') == key
        source(conn, storage, 'other-event')
    write(operation)
    with db.get_db_connection() as conn:
        assert conn.execute('SELECT count(*) FROM google_calendar_sources').fetchone()[0] == 5
    with pytest.raises(sqlite3.IntegrityError):
        write(lambda c: gc.create_connection(c, 101, 'opaque-account'))


def test_recurring_identity_movement_and_alias_conflicts(storage):
    args = dict(series_id='series', original_start_type='dateTime',
                original_start='2026-11-01T09:00:00+05:00')
    key = write(lambda c: source(c, storage, **args))
    # Provider current start moved; source revision changes, original start unchanged.
    equivalent = dict(args, original_start='2026-11-01T04:00:00Z')
    assert write(lambda c: gc.upsert_source(c, 101, 'opaque-account', storage,
        'calendar', 'event', 'revision-2', **equivalent)) == key
    with pytest.raises(sqlite3.IntegrityError):
        write(lambda c: source(c, storage, **dict(args, original_start='2026-11-02T04:00:00Z')))
    with pytest.raises(gc.GoogleCalendarStorageError):
        write(lambda c: source(c, storage, event='different-alias', **args))
    dated, _ = gc.occurrence_identity('x', series_id='series', original_start_type='date',
                                     original_start='2026-11-01')
    assert dated != key
    assert gc.occurrence_identity('a:b')[0] != gc.occurrence_identity('b', series_id='a',
        original_start_type='date', original_start='2026-11-01')[0]


@pytest.mark.parametrize('kwargs', [dict(series_id='s'),
    dict(original_start='2026-11-01'),
    dict(series_id='s', original_start_type='dateTime', original_start='2026-11-01T09:00:00'),
    dict(series_id='s', original_start_type='date', original_start='20261101')])
def test_invalid_occurrence_identity(kwargs):
    with pytest.raises(gc.GoogleCalendarStorageError):
        gc.occurrence_identity('event', **kwargs)


def test_unknown_and_explicit_zero(storage):
    key = write(lambda c: source(c, storage))
    write(lambda c: candidate(c, storage, key))
    with db.get_db_connection() as conn:
        row = gc.get_candidate(conn, 101, 'opaque-account', 'calendar', key)
        assert row['daily_rate'] is None and row['rate_explicit'] == 0
    write(lambda c: candidate(c, storage, key, daily_rate=0, rate_explicit=True))
    with db.get_db_connection() as conn:
        row = gc.get_candidate(conn, 101, 'opaque-account', 'calendar', key)
        assert row['daily_rate'] == 0 and row['rate_explicit'] == 1
        assert conn.execute('SELECT count(*) FROM tours').fetchone()[0] == 0


@pytest.mark.parametrize('rate,explicit', [(0, False), (None, True), (-1, True),
    (True, True), (1.5, True), ('10', True), (2**63, True), (None, 0)])
def test_invalid_rate_states(storage, rate, explicit):
    key = write(lambda c: source(c, storage))
    with pytest.raises(gc.GoogleCalendarStorageError):
        write(lambda c: candidate(c, storage, key, daily_rate=rate, rate_explicit=explicit))


def test_db_rate_and_ciphertext_checks(storage):
    key = write(lambda c: source(c, storage))
    write(lambda c: candidate(c, storage, key))
    for rate, explicit in [(0, 0), (None, 1), (-1, 1), (1.5, 1)]:
        with pytest.raises(sqlite3.IntegrityError):
            write(lambda c: c.execute('UPDATE google_calendar_candidates SET daily_rate=?,rate_explicit=?',
                                      (rate, explicit)))
    with pytest.raises(sqlite3.IntegrityError):
        write(lambda c: c.execute('INSERT INTO google_calendar_credentials VALUES (?,?,?,?)',
                                  (101, 'opaque-account', 'plaintext-not-bytes', 'v1')))
    for bad in ['plaintext-not-bytes', b'', None]:
        with pytest.raises(gc.GoogleCalendarStorageError):
            write(lambda c: gc.store_credentials(c, 101, 'opaque-account', storage, bad, 'v1'))


def test_caller_owned_transaction_rollback(storage):
    with db.get_db_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        with pytest.raises(RuntimeError):
            key = source(conn, storage)
            candidate(conn, storage, key)
            gc.store_credentials(conn, 101, 'opaque-account', storage, b'synthetic', 'v1')
            raise RuntimeError('injected failure')
        assert conn.in_transaction  # helpers have neither committed nor rolled back
        conn.rollback()
        assert gc.get_source(conn, 101, 'opaque-account', 'calendar', key) is None
        assert gc.get_credentials(conn, 101, 'opaque-account') is None
    with db.get_db_connection() as conn:
        with pytest.raises(gc.GoogleCalendarStorageError):
            source(conn, storage)


def test_disconnect_reconnect_retains_suppression_and_links(storage):
    tour_id = tour()
    def seed(conn):
        ignored = source(conn, storage, 'ignored')
        candidate(conn, storage, ignored)
        gc.suppress_source(conn, 101, 'opaque-account', storage, 'calendar', ignored, 'ignored')
        linked = source(conn, storage, 'linked')
        gc.link_tour_group(conn, 101, 'opaque-account', storage, 'calendar', linked, 'group', 'fingerprint')
        draft = source(conn, storage, 'draft')
        candidate(conn, storage, draft)
        gc.store_credentials(conn, 101, 'opaque-account', storage, b'synthetic-ciphertext', 'v1')
        return ignored, linked, draft
    ignored, linked, draft = write(seed)
    generation = write(lambda c: gc.disconnect(c, 101, 'opaque-account', storage))
    with db.get_db_connection() as conn:
        assert gc.get_credentials(conn, 101, 'opaque-account') is None
        assert gc.get_candidate(conn, 101, 'opaque-account', 'calendar', draft) is None
        assert gc.get_source(conn, 101, 'opaque-account', 'calendar', ignored)['disposition'] == 'ignored'
        retained = gc.get_source(conn, 101, 'opaque-account', 'calendar', linked)
        assert retained['tour_group_id'] == 'group'
        assert all('synthetic content' not in str(v) and 'synthetic draft' not in str(v)
                   for v in retained.values())
        assert conn.execute('SELECT income FROM tours WHERE id=?', (tour_id,)).fetchone()[0] == 10
    with pytest.raises(gc.GoogleCalendarStorageError):
        write(lambda c: source(c, storage))
    reconnected = write(lambda c: gc.reconnect(c, 101, 'opaque-account', generation))
    write(lambda c: gc.upsert_source(c, 101, 'opaque-account', reconnected,
                                    'calendar', 'ignored', 'r2'))
    with pytest.raises(gc.GoogleCalendarStorageError):
        write(lambda c: gc.store_candidate(c, 101, 'opaque-account', reconnected,
            'calendar', ignored, 'r2', source_snapshot={}, draft_content={}))
    with pytest.raises(gc.GoogleCalendarStorageError):
        write(lambda c: gc.store_credentials(c, 101, 'opaque-account', storage, b'synthetic', 'v1'))


def test_multiday_group_link_owner_validation_and_survival(storage):
    tour()
    create_tour(101, 'synthetic', 'city', '2026-11-04', '2026-11-04',
                'reserved', income=10, tour_group_id='group')
    tour(202, 'foreign-group')
    key = write(lambda c: source(c, storage))
    for group in ['foreign-group', 'missing']:
        with pytest.raises(gc.GoogleCalendarStorageError):
            write(lambda c: gc.link_tour_group(c, 101, 'opaque-account', storage,
                                              'calendar', key, group, 'fp'))
    write(lambda c: gc.link_tour_group(c, 101, 'opaque-account', storage, 'calendar', key, 'group', 'fp'))
    write(lambda c: gc.link_tour_group(c, 101, 'opaque-account', storage, 'calendar', key, 'group', 'fp'))
    with pytest.raises(gc.GoogleCalendarStorageError):
        write(lambda c: gc.link_tour_group(c, 101, 'opaque-account', storage, 'calendar', key, 'group', 'other'))
    assert delete_tours_by_group_id(101, 'group') == 2
    with db.get_db_connection() as conn:
        assert gc.get_source(conn, 101, 'opaque-account', 'calendar', key)['tour_group_id'] == 'group'
    # GC2 storage marker exists, but existing deletion paths deliberately have no hook yet.
    write(lambda c: gc.suppress_source(c, 101, 'opaque-account', storage, 'calendar', key, 'tour_deleted'))
    write(lambda c: source(c, storage))
    with db.get_db_connection() as conn:
        assert gc.get_source(conn, 101, 'opaque-account', 'calendar', key)['disposition'] == 'tour_deleted'


def test_integration_data_deletion_isolated_and_generation_not_reused(storage):
    tour()
    def seed(conn):
        key = source(conn, storage)
        candidate(conn, storage, key)
        generation = gc.create_connection(conn, 202, 'opaque-account')
        gc.upsert_calendar(conn, 202, 'opaque-account', generation, 'calendar',
                           selected=True, timezone_name='UTC')
        gc.create_connection(conn, 101, 'other-account')
    write(seed)
    with pytest.raises(gc.GoogleCalendarStorageError):
        write(lambda c: gc.delete_integration_data(c, 202, 'opaque-account', storage))
    write(lambda c: gc.delete_integration_data(c, 101, 'opaque-account', storage))
    with db.get_db_connection() as conn:
        assert gc.get_connection_state(conn, 101, 'opaque-account') is None
        assert gc.list_calendars(conn, 101, 'opaque-account') == []
        assert conn.execute('SELECT count(*) FROM google_calendar_sources WHERE user_id=101').fetchone()[0] == 0
        assert gc.get_connection_state(conn, 202, 'opaque-account')
        assert gc.get_connection_state(conn, 101, 'other-account')
        assert conn.execute('SELECT count(*) FROM tours').fetchone()[0] == 1
    generation = write(lambda c: gc.create_connection(c, 101, 'opaque-account'))
    assert generation != storage
    with pytest.raises(gc.GoogleCalendarStorageError):
        write(lambda c: gc.store_credentials(c, 101, 'opaque-account', storage, b'synthetic', 'v1'))


@pytest.mark.parametrize('mutation', [
    lambda c, g, k: gc.upsert_calendar(c, 101, 'opaque-account', g, 'calendar',
                                      selected=True, timezone_name='UTC'),
    lambda c, g, k: gc.store_credentials(c, 101, 'opaque-account', g, b'synthetic', 'v1'),
    lambda c, g, k: source(c, g),
    lambda c, g, k: candidate(c, g, k),
    lambda c, g, k: gc.suppress_source(c, 101, 'opaque-account', g, 'calendar', k, 'ignored'),
    lambda c, g, k: gc.link_tour_group(c, 101, 'opaque-account', g, 'calendar', k, 'group', 'fp'),
    lambda c, g, k: gc.disconnect(c, 101, 'opaque-account', g),
    lambda c, g, k: gc.reconnect(c, 101, 'opaque-account', g),
    lambda c, g, k: gc.delete_integration_data(c, 101, 'opaque-account', g),
])
def test_all_stale_mutations_rejected(storage, mutation):
    key = write(lambda c: source(c, storage))
    write(lambda c: gc.reconnect(c, 101, 'opaque-account', storage))
    with pytest.raises(gc.GoogleCalendarStorageError):
        write(lambda c: mutation(c, storage, key))


def test_confirmation_revision_survives_source_update(storage):
    tour()
    key = write(lambda c: source(c, storage))
    write(lambda c: gc.link_tour_group(c, 101, 'opaque-account', storage,
                                      'calendar', key, 'group', 'fp'))
    write(lambda c: gc.upsert_source(c, 101, 'opaque-account', storage,
                                    'calendar', 'event', 'revision-2'))
    with db.get_db_connection() as conn:
        row = gc.get_source(conn, 101, 'opaque-account', 'calendar', key)
        assert row['confirmation_revision'] == 'revision-1'
        assert row['source_revision'] == 'revision-2'


def test_disconnect_rolls_back_as_one_transaction(storage):
    key = write(lambda c: source(c, storage))
    write(lambda c: candidate(c, storage, key))
    write(lambda c: gc.store_credentials(c, 101, 'opaque-account', storage, b'synthetic', 'v1'))
    def failing(conn):
        gc.disconnect(conn, 101, 'opaque-account', storage)
        raise RuntimeError('injected disconnect failure')
    with pytest.raises(RuntimeError):
        write(failing)
    with db.get_db_connection() as conn:
        assert gc.get_connection_state(conn, 101, 'opaque-account')['generation'] == storage
        assert gc.get_candidate(conn, 101, 'opaque-account', 'calendar', key)
        assert gc.get_credentials(conn, 101, 'opaque-account')


def test_nonpersonal_and_legacy_ungrouped_link_rejected(storage):
    create_tour(101, 'operator', 'city', '2026-11-01', '2026-11-01', 'confirmed',
                tour_group_id='operator-group', source='guide_operator')
    create_tour(101, 'off', 'city', '2026-11-01', '2026-11-01', 'confirmed',
                tour_group_id='off-group', entry_type='day_off')
    legacy = create_tour(101, 'legacy', 'city', '2026-11-01', '2026-11-01', 'reserved')
    key = write(lambda c: source(c, storage))
    for group in ['operator-group', 'off-group', str(legacy)]:
        with pytest.raises(gc.GoogleCalendarStorageError):
            write(lambda c: gc.link_tour_group(c, 101, 'opaque-account', storage,
                                              'calendar', key, group, 'fp'))
