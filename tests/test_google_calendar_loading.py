"""GC5 fake-provider/temp-DB tests. No real accounts or tour conversion."""
import asyncio
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from database import db, google_calendar_queries as q
from database.queries import register_user, create_tour
from services.google_calendar_connection_service import (
    GoogleCalendarConnectionError, GoogleCalendarRecoveryRequired, google_loading_window, normalize_google_event,
)
from services.google_calendar_oauth_client import GoogleCalendarOAuthClient, GoogleOAuthProtocolError
from services.miniapp_api_settings import MiniAppApiSettings
from web_api.auth import create_miniapp_session
from test_google_calendar_connection_service import stack, seed, queue_connection, start
from test_google_calendar_oauth_provider import Response, config

ZONE = ZoneInfo('Asia/Tashkent')


def run(value):
    return asyncio.run(value)


def window(day='2024-02-29'):
    now = int(datetime.fromisoformat(day + 'T12:00:00+05:00').timestamp())
    return google_loading_window(now)


def event(identifier='event', start='2024-02-29', end='2024-03-01', **fields):
    key = 'dateTime' if 'T' in start else 'date'
    return dict(id=identifier, status='confirmed', summary='Private title', description='Private notes',
                start={key: start}, end={key: end}, **fields)


def normalized(item, day='2024-02-29'):
    return normalize_google_event(item, *window(day))


def generation():
    with db.get_db_connection() as conn:
        return q.get_connection_state(conn, 101, 'stable-user')['generation']


def select_seed(stack, calendars=('cal',)):
    seed(stack)
    service, _, transport, _, clock = stack
    clock['now'] = int(datetime.fromisoformat('2027-01-15T12:00:00+05:00').timestamp())
    # The seeded token clock must remain live for the independent loading window.
    from dataclasses import replace
    snapshot = service._snapshot(101, 'stable-user')
    payload = service._cipher.decrypt(snapshot.ciphertext, service._context(101, 'stable-user'), key_version=snapshot.key_version)
    encrypted = service._cipher.encrypt(replace(payload, expires_at=clock['now'] + 3600), service._context(101, 'stable-user'))
    def operation(conn):
        q.store_credentials(conn, 101, 'stable-user', snapshot.generation, encrypted.ciphertext,
                            encrypted.key_version, snapshot.grant_epoch)
        for key in calendars:
            q.upsert_calendar(conn, 101, 'stable-user', snapshot.generation, key,
                              selected=key != 'unselected', timezone_name='Asia/Tashkent')
    db.run_write_with_retry(operation)
    return service, transport


def page(*items, **fields):
    return Response(dict(items=list(items), **fields))


def future(identifier='event', **fields):
    return event(identifier, '2027-02-01', '2027-02-03', **fields)


def candidate(identifier='event', calendar='cal'):
    with db.get_db_connection() as conn:
        rows = conn.execute('SELECT * FROM google_calendar_candidates WHERE user_id=101 AND account_key=? AND calendar_key=?',
                            ('stable-user', calendar)).fetchall()
        for row in rows:
            source = q.get_source(conn, 101, 'stable-user', calendar, row['occurrence_key'])
            if source['event_id'] == identifier:
                return dict(row)


def test_p2_leap_clamp_business_day_and_exact_half_open_bounds():
    start_date, end = window()
    assert start_date.isoformat() == '2024-02-29T00:00:00+05:00'
    assert end.isoformat() == '2025-02-28T00:00:00+05:00'
    assert window('2023-03-01')[1].date().isoformat() == '2024-03-01'
    timestamp = int(datetime.fromisoformat('2024-02-28T20:00:00+00:00').timestamp())
    assert google_loading_window(timestamp)[0] == start_date
    assert normalized(event(start='2024-02-28', end='2024-02-29')) is None
    assert normalized(event(start='2025-02-28', end='2025-03-01')) is None
    assert normalized(event(start='2024-02-28', end='2024-03-01'))['draft']['startDate'] == '2024-02-28'


def test_all_day_exclusive_end_and_ongoing_full_dates():
    value = normalized(event(start='2024-02-20', end='2024-03-04', created='1999-01-01T00:00:00Z'))
    assert value['draft']['startDate'] == '2024-02-20' and value['draft']['endDate'] == '2024-03-03'
    assert value['draft']['startTime'] is None
    assert normalized(event(start='2025-02-27', end='2025-02-28'))
    assert 'created' not in value['snapshot']


@pytest.mark.parametrize('start,end,included', [
    ('2024-02-28T18:00:00Z', '2024-02-28T19:00:00Z', False),
    ('2024-02-28T18:00:00Z', '2024-02-28T19:00:01Z', True),
    ('2025-02-27T19:00:00Z', '2025-02-27T20:00:00Z', False),
    ('2025-02-27T18:59:59Z', '2025-02-27T20:00:00Z', True),
    ('2024-02-29T00:00:00+14:00', '2024-02-29T01:00:00+14:00', False),
])
def test_timed_timezone_boundaries(start, end, included):
    assert bool(normalized(event(start=start, end=end))) == included


def test_timed_full_span_and_precision_need_explicit_future_correction():
    value = normalized(event(start='2024-02-28T18:00:00Z', end='2024-03-01T19:00:00Z'))
    assert value['draft']['startDate'] == '2024-02-28'
    assert value['draft']['endDate'] == '2024-03-01'
    assert value['draft']['requiresManualCorrection']
    value = normalized(event(start='2024-02-29T09:00:30+05:00', end='2024-02-29T10:00:00+05:00'))
    assert value['draft']['requiresManualCorrection']
    assert value['snapshot']['start']['dateTime'].endswith('30+05:00')


def test_iana_zone_without_offset_and_dst_ambiguity():
    item = event(start='2024-03-10T09:00:00', end='2024-03-10T10:00:00')
    for point in ('start', 'end'):
        item[point]['timeZone'] = 'America/New_York'
    assert normalized(item)['draft']['startTime'] == '18:00'
    item['start']['dateTime'] = '2024-03-10T02:30:00'
    with pytest.raises(GoogleOAuthProtocolError):
        normalized(item)
    item['start']['dateTime'] = '2024-11-03T01:30:00'
    item['end']['dateTime'] = '2024-11-03T02:30:00'
    with pytest.raises(GoogleOAuthProtocolError):
        normalized(item)


@pytest.mark.parametrize('changes', [
    {'start': {'date': '2024-02-30'}}, {'end': {'date': '2024-02-28'}},
    {'start': {'dateTime': '2024-02-29T00:00:00'}}, {'endTimeUnspecified': True},
    {'recurrence': ['RRULE:FREQ=DAILY']}, {'recurringEventId': 'series'},
])
def test_malformed_or_unexpanded_events_fail_closed(changes):
    raw = event(); raw.update(changes)
    with pytest.raises(GoogleOAuthProtocolError):
        normalized(raw)


def test_selected_only_pagination_duplicate_load_and_no_content_in_response(stack):
    service, transport = select_seed(stack, ('cal', 'unselected'))
    transport.results.extend([page(future(), nextPageToken='next'), page(future('second'))])
    result = run(service.load_events(101, 'stable-user', generation()))
    assert result['status'] == 'loaded' and result['calendars'][0]['candidates'] == 2
    assert result['window']['from'] == '2027-01-15T00:00:00+05:00'
    assert candidate()['daily_rate'] is None and not candidate()['rate_explicit']
    assert json.loads(candidate()['draft_content'])['paymentStatus'] == 'unpaid'
    assert 'Private' not in json.dumps(result)
    calls = transport.calls[-2:]
    for method, url, kwargs in calls:
        assert method == 'GET' and url == 'https://www.googleapis.com/calendar/v3/calendars/cal/events'
        assert kwargs['params']['singleEvents'] == 'true' and kwargs['params']['showDeleted'] == 'true'
        assert 'created' not in kwargs['params'] and 'updatedMin' not in kwargs['params']
        assert kwargs['params']['timeMin'] == '2027-01-13T00:00:00+05:00'
        assert kwargs['allow_redirects'] is False and kwargs['headers']['Authorization'].startswith('Bearer ')
    assert calls[-1][2]['params']['pageToken'] == 'next'
    transport.results.append(page(future(), future('second')))
    run(service.load_events(101, 'stable-user', generation()))
    with db.get_db_connection() as conn:
        assert conn.execute('SELECT count(*) FROM google_calendar_candidates').fetchone()[0] == 2


def test_no_selection_wrong_owner_and_stale_request_generation_have_no_provider_io(stack):
    service, transport = select_seed(stack, ('unselected',))
    calls = len(transport.calls)
    with pytest.raises(ValueError):
        run(service.load_events(101, 'stable-user', generation()))
    with pytest.raises(GoogleCalendarConnectionError):
        run(service.load_events(202, 'stable-user', generation()))
    with pytest.raises(GoogleCalendarConnectionError):
        run(service.load_events(101, 'stable-user', generation() + 999))
    assert len(transport.calls) == calls


def test_new_source_snapshot_preserves_entire_existing_draft_and_explicit_zero(stack):
    service, transport = select_seed(stack)
    transport.results.append(page(future()))
    run(service.load_events(101, 'stable-user', generation()))
    previous = candidate()
    draft = {'title': 'Guide override', 'startDate': '2026-11-01', 'custom': {'untouched': True}}
    db.run_write_with_retry(lambda c: q.store_candidate(c, 101, 'stable-user', generation(), 'cal', previous['occurrence_key'],
        previous['source_revision'], source_snapshot=json.loads(previous['source_snapshot']), draft_content=draft,
        daily_rate=0, rate_explicit=True))
    changed = future(); changed.update(summary='Changed private title', start={'date': '2027-03-01'}, end={'date': '2027-03-02'})
    transport.results.append(page(changed))
    run(service.load_events(101, 'stable-user', generation()))
    current = candidate()
    assert current['source_revision'] != previous['source_revision']
    assert json.loads(current['draft_content']) == draft
    assert json.loads(current['source_snapshot'])['summary'] == 'Changed private title'
    assert current['rate_explicit'] and current['daily_rate'] == 0


def test_recurring_moved_occurrence_keeps_identity_and_cancellation_removes_only_candidate(stack):
    service, transport = select_seed(stack)
    raw = future(recurringEventId='series', originalStartTime={'date': '2027-01-01'})
    transport.results.append(page(raw))
    run(service.load_events(101, 'stable-user', generation()))
    key = candidate()['occurrence_key']
    raw.update(start={'date': '2027-04-01'}, end={'date': '2027-04-03'})
    transport.results.append(page(raw))
    run(service.load_events(101, 'stable-user', generation()))
    assert candidate()['occurrence_key'] == key
    transport.results.append(page({'id': 'event', 'status': 'cancelled', 'recurringEventId': 'series',
                                   'originalStartTime': {'date': '2027-01-01'}}))
    run(service.load_events(101, 'stable-user', generation()))
    assert candidate() is None
    with db.get_db_connection() as conn:
        assert q.get_source(conn, 101, 'stable-user', 'cal', key)['disposition'] == 'source_removed'
    transport.results.append(page(raw))
    run(service.load_events(101, 'stable-user', generation()))
    assert candidate() is None


@pytest.mark.parametrize('disposition', ['ignored', 'linked', 'tour_deleted', 'source_removed'])
def test_suppression_and_logical_links_survive_load_and_cancel(stack, disposition):
    service, transport = select_seed(stack)
    transport.results.append(page(future())); run(service.load_events(101, 'stable-user', generation()))
    occurrence = candidate()['occurrence_key']
    def suppress(conn):
        if disposition in ('linked', 'tour_deleted'):
            # A group is created outside this transaction below; no conversion is performed.
            row = conn.execute('SELECT tour_group_id FROM tours WHERE user_id=101 LIMIT 1').fetchone()
            q.link_tour_group(conn, 101, 'stable-user', generation(), 'cal', occurrence, row[0], 'fingerprint')
            if disposition == 'linked':
                return
        q.suppress_source(conn, 101, 'stable-user', generation(), 'cal', occurrence, disposition)
    if disposition in ('linked', 'tour_deleted'):
        create_tour(101, '2027-05-01', 'Existing', 'confirmed', 'paid', 20, tour_group_id='synthetic-group')
    db.run_write_with_retry(suppress)
    transport.results.append(page(future()))
    run(service.load_events(101, 'stable-user', generation()))
    assert candidate() is None
    transport.results.append(page({'id': 'event', 'status': 'cancelled'}))
    run(service.load_events(101, 'stable-user', generation()))
    with db.get_db_connection() as conn:
        value = q.get_source(conn, 101, 'stable-user', 'cal', occurrence)
        assert value['disposition'] == disposition
        if disposition in ('linked', 'tour_deleted'):
            assert value['tour_group_id'] == 'synthetic-group'
            assert value['source_revision'].startswith('cancelled:')


def test_parent_cancel_suppresses_known_and_future_children(stack):
    service, transport = select_seed(stack)
    child = future('instance', recurringEventId='series', originalStartTime={'date': '2027-02-01'})
    transport.results.append(page(child)); run(service.load_events(101, 'stable-user', generation()))
    transport.results.append(page(child, {'id': 'series', 'status': 'cancelled'}))
    run(service.load_events(101, 'stable-user', generation()))
    assert candidate('instance') is None
    child2 = future('instance2', recurringEventId='series', originalStartTime={'date': '2027-02-02'})
    transport.results.append(page(child2)); run(service.load_events(101, 'stable-user', generation()))
    assert candidate('instance2') is None


def test_complete_empty_scan_is_not_deletion_and_partial_failed_page_never_publishes(stack):
    service, transport = select_seed(stack, ('a', 'b'))
    transport.results.extend([page(future()), page(future())])
    run(service.load_events(101, 'stable-user', generation()))
    transport.results.extend([page(), page(future('must-not-publish'), nextPageToken='next'), Response({}, status=503)])
    result = run(service.load_events(101, 'stable-user', generation()))
    assert result['status'] == 'partial' and result['calendars'][1]['error'] == 'provider_unavailable'
    assert candidate('event', 'a') and candidate('event', 'b')
    assert candidate('must-not-publish', 'b') is None


@pytest.mark.parametrize('failure', ['repeat_page', 'conflicting_duplicate', 'malformed'])
def test_incomplete_or_conflicting_scans_are_atomic(stack, failure):
    service, transport = select_seed(stack)
    if failure == 'repeat_page':
        transport.results.extend([page(future(), nextPageToken='loop'), page(nextPageToken='loop')])
    elif failure == 'conflicting_duplicate':
        changed = future(); changed['summary'] = 'Conflicting'
        transport.results.append(page(future(), changed))
    else:
        transport.results.append(page(future(), {'id': 'invalid', 'start': {}}))
    assert run(service.load_events(101, 'stable-user', generation()))['status'] == 'failed'
    assert candidate() is None


@pytest.mark.parametrize('action', ['disconnect', 'reconnect', 'selection_aba', 'fence'])
def test_inflight_scan_cannot_publish_after_lifecycle_races(stack, action):
    service, transport = select_seed(stack)
    async def race():
        if action == 'disconnect':
            await service.disconnect(101, 'stable-user')
        elif action == 'reconnect':
            queue_connection(transport)
            await service.callback(start(service), code='synthetic')
        elif action == 'selection_aba':
            # Exercise the production selection service: none -> same selection again.
            transport.results.extend([Response({'items': [{'id': 'cal', 'summary': 'C', 'timeZone': 'Asia/Tashkent', 'accessRole': 'owner'}]})])
            await service.select_calendars(101, 'stable-user', generation(), [])
            transport.results.extend([Response({'items': [{'id': 'cal', 'summary': 'C', 'timeZone': 'Asia/Tashkent', 'accessRole': 'owner'}]})])
            await service.select_calendars(101, 'stable-user', generation(), ['cal'])
        else:
            db.run_write_with_retry(lambda c: q.begin_grant_revocation(c, q.google_grant_key('stable-user'), b'f'*32, 1))
    transport.hook = race
    # HookTransport consumes its nested queued replies before returning this old load's page.
    # Put old page at the end from the hook to prevent nested calls consuming it.
    original = race
    async def hook():
        await original()
        transport.results.append(page(future('stale')))
    transport.hook = hook
    with pytest.raises((GoogleCalendarConnectionError, q.GoogleGrantFenceError)):
        run(service.load_events(101, 'stable-user', generation()))
    assert candidate('stale') is None


def test_load_does_not_mutate_core_domain_tables_or_log_content(stack, caplog):
    service, transport = select_seed(stack)
    create_tour(101, '2027-02-01', 'Existing tour', 'confirmed', 'paid', 100)
    def snapshot():
        with db.get_db_connection() as conn:
            tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'google_calendar_%' AND name NOT LIKE 'sqlite_%'")]
            return {table: sorted(repr(tuple(r)) for r in conn.execute('SELECT * FROM "' + table + '"').fetchall()) for table in tables}
    before = snapshot()
    transport.results.append(page(future()))
    run(service.load_events(101, 'stable-user', generation()))
    assert snapshot() == before
    assert 'Private title' not in caplog.text and 'Private notes' not in caplog.text


def test_authenticated_manual_load_api_enforces_owner_body_and_generations(stack):
    from web_api.app import register_google_calendar_routes
    service, transport = select_seed(stack)
    cfg = service._settings
    from dataclasses import replace
    cfg = replace(cfg, redirect_uri='https://staging.example.invalid/app/v1/google-calendar/oauth/callback')
    provider = GoogleCalendarOAuthClient(cfg, transport=transport, clock=service._clock)
    app = web.Application(); app['miniapp_settings'] = MiniAppApiSettings(enabled=True)
    register_google_calendar_routes(app, google_settings=cfg, provider=provider, clock=service._clock)
    sessions = {owner: create_miniapp_session(owner, 3600)[0] for owner in (101, 202)}
    async def call(body, owner=101, auth=True):
        headers = {'Content-Type': 'application/json'}
        if auth:
            headers['Authorization'] = 'Bearer ' + sessions[owner]
        req = make_mocked_request('POST', '/app/v1/google-calendar/accounts/stable-user/load', headers=headers, app=app)
        req._read_bytes = json.dumps(body).encode()
        match = await app.router.resolve(req); match.add_app(app); req._match_info = match
        res = await match.handler(req)
        return res.status, json.loads(res.text)
    assert run(call({'generation': generation()}, auth=False))[0] == 401
    assert run(call({'generation': generation()}, owner=202))[0] == 409
    assert run(call({'generation': generation(), 'owner': 101}))[0] == 400
    assert run(call({'generation': generation(), 'calendarIds': ['unselected']}))[0] == 400
    assert run(call({'generation': True}))[0] == 400
    transport.results.append(page(future()))
    code, result = run(call({'generation': generation()}))
    assert code == 200 and result['data']['status'] == 'loaded'
    assert 'Private' not in json.dumps(result)


def test_id_only_deleted_recurring_instance_resolves_existing_alias(stack):
    service, transport = select_seed(stack)
    raw = future(recurringEventId='series', originalStartTime={'dateTime': '2027-02-01T09:00:00+05:00'})
    transport.results.append(page(raw)); run(service.load_events(101, 'stable-user', generation()))
    key = candidate()['occurrence_key']
    transport.results.append(page({'id': 'event', 'status': 'cancelled'}))
    run(service.load_events(101, 'stable-user', generation()))
    assert candidate() is None
    with db.get_db_connection() as conn:
        assert q.get_source(conn, 101, 'stable-user', 'cal', key)['disposition'] == 'source_removed'


def test_conflicting_cancellation_identity_never_suppresses_another_occurrence(stack):
    service, transport = select_seed(stack)
    raw = future(recurringEventId='series', originalStartTime={'date': '2027-02-01'})
    transport.results.append(page(raw)); run(service.load_events(101, 'stable-user', generation()))
    transport.results.append(page({'id': 'event', 'status': 'cancelled', 'recurringEventId': 'series',
                                   'originalStartTime': {'date': '2027-02-02'}}))
    assert run(service.load_events(101, 'stable-user', generation()))['status'] == 'failed'
    assert candidate()


def test_unknown_cancellation_is_durable_and_not_reimported(stack):
    service, transport = select_seed(stack)
    transport.results.append(page({'id': 'event', 'status': 'cancelled'}))
    run(service.load_events(101, 'stable-user', generation()))
    transport.results.append(page(future())); run(service.load_events(101, 'stable-user', generation()))
    assert candidate() is None


def test_moved_occurrence_original_in_window_but_actual_outside_is_not_imported(stack):
    service, transport = select_seed(stack)
    raw = event('moved', '2028-02-01', '2028-02-02', recurringEventId='series', originalStartTime={'date': '2027-02-01'})
    transport.results.append(page(raw))
    result = run(service.load_events(101, 'stable-user', generation()))
    assert result['calendars'][0]['skipped'] == 1
    assert candidate('moved') is None


def test_equivalent_recurrence_timezone_alias_and_duplicate_page_are_idempotent(stack):
    service, transport = select_seed(stack)
    raw = future(recurringEventId='series', originalStartTime={'dateTime': '2027-02-01T09:00:00+05:00'})
    transport.results.extend([page(raw, nextPageToken='two'), page(raw)])
    result = run(service.load_events(101, 'stable-user', generation()))
    assert result['calendars'][0]['candidates'] == 1
    key = candidate()['occurrence_key']
    raw['originalStartTime'] = {'dateTime': '2027-02-01T04:00:00Z'}
    transport.results.append(page(raw)); run(service.load_events(101, 'stable-user', generation()))
    assert candidate()['occurrence_key'] == key


def test_provider_io_holds_no_sqlite_write_lock_and_calendar_path_is_encoded(stack):
    service, transport = select_seed(stack, ('cal/one?x=#',))
    async def write_probe():
        db.run_write_with_retry(lambda c: q.upsert_calendar(c, 101, 'stable-user', generation(), 'unselected',
                                                           selected=False, timezone_name='UTC'))
    transport.hook = write_probe
    transport.results.append(page(future()))
    assert run(service.load_events(101, 'stable-user', generation()))['status'] == 'loaded'
    assert transport.calls[-1][1] == 'https://www.googleapis.com/calendar/v3/calendars/cal%2Fone%3Fx%3D%23/events'


def test_refresh_before_loading_and_preexisting_fence(stack):
    service, transport = select_seed(stack)
    stack[4]['now'] += 7200
    from test_google_calendar_oauth_provider import token
    transport.results.extend([Response(token()), Response({'id': 'stable-user'}), page(future())])
    assert run(service.load_events(101, 'stable-user', generation()))['status'] == 'loaded'
    db.run_write_with_retry(lambda c: q.begin_grant_revocation(c, q.google_grant_key('stable-user'), b'g'*32, 1))
    count = len(transport.calls)
    with pytest.raises(q.GoogleGrantFenceError):
        run(service.load_events(101, 'stable-user', generation()))
    assert len(transport.calls) == count


@pytest.mark.parametrize('failure', ['page_limit', 'redirect', 'oversized', 'revoked', 'invalid_page_type'])
def test_provider_failure_bounds_never_publish_partial_data(stack, failure):
    service, transport = select_seed(stack)
    if failure == 'page_limit':
        transport.results.extend(page(nextPageToken=f'p{i}') for i in range(100))
    elif failure == 'redirect':
        transport.results.append(Response({}, status=302))
    elif failure == 'oversized':
        transport.results.append(Response({}, length=65537))
    elif failure == 'revoked':
        transport.results.append(Response({'error': 'invalid_token'}, status=401))
    else:
        transport.results.append(Response({'items': {}}))
    result = run(service.load_events(101, 'stable-user', generation()))
    assert result['status'] == 'failed'
    if failure == 'revoked':
        assert result['calendars'][0]['error'] == 'reauthorization_required'
    assert candidate() is None


def test_selection_guard_rotation_preserves_credentials_drafts_and_publication_evidence(stack):
    service, transport = select_seed(stack)
    transport.results.append(page(future())); run(service.load_events(101, 'stable-user', generation()))
    before = candidate()
    with db.get_db_connection() as conn:
        credential = q.get_credentials(conn, 101, 'stable-user')
        publication = q.credential_publication_epoch(conn, 101, 'stable-user')
    old_generation = generation()
    transport.results.append(Response({'items': [{'id': 'cal', 'summary': 'Calendar', 'timeZone': 'Asia/Tashkent', 'accessRole': 'owner'}]}))
    result = run(service.select_calendars(101, 'stable-user', old_generation, []))
    assert result['generation'] > old_generation
    after = candidate()
    assert after['draft_content'] == before['draft_content'] and after['source_snapshot'] == before['source_snapshot']
    with db.get_db_connection() as conn:
        assert q.get_credentials(conn, 101, 'stable-user') == credential
        assert q.credential_publication_epoch(conn, 101, 'stable-user') == publication
        assert q.get_grant_fence(conn, q.google_grant_key('stable-user')) is None


def test_disabled_loading_has_no_provider_requests(stack):
    from services.google_calendar_connection_service import GoogleCalendarConnectionService
    disabled = config(False)
    provider = GoogleCalendarOAuthClient(disabled, transport=stack[2])
    service = GoogleCalendarConnectionService(disabled, provider)
    with pytest.raises(GoogleCalendarConnectionError):
        run(service.load_events(101, 'stable-user', 1))
    assert not stack[2].calls


def test_same_google_account_keeps_two_owners_candidates_isolated(stack):
    service, transport = select_seed(stack)
    queue_connection(transport)
    run(service.callback(start(service, owner=202), code='synthetic-second-owner'))
    with db.get_db_connection() as conn:
        second = q.get_connection_state(conn, 202, 'stable-user')['generation']
    db.run_write_with_retry(lambda c: q.upsert_calendar(c, 202, 'stable-user', second, 'foreign-calendar',
                                                       selected=True, timezone_name='UTC'))
    transport.results.append(page(future()))
    result = run(service.load_events(101, 'stable-user', generation()))
    assert [r['calendarId'] for r in result['calendars']] == ['cal']
    with db.get_db_connection() as conn:
        assert conn.execute('SELECT count(*) FROM google_calendar_candidates WHERE user_id=202').fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM google_calendar_sources WHERE user_id=202').fetchone()[0] == 0
        assert q.get_connection_state(conn, 202, 'stable-user')['generation'] == second


def test_cancellation_on_failed_scan_does_not_remove_existing_candidate(stack):
    service, transport = select_seed(stack)
    transport.results.append(page(future())); run(service.load_events(101, 'stable-user', generation()))
    old = candidate()
    transport.results.extend([page({'id': 'event', 'status': 'cancelled'}, nextPageToken='two'), Response({}, status=500)])
    assert run(service.load_events(101, 'stable-user', generation()))['status'] == 'failed'
    assert candidate()['source_revision'] == old['source_revision']
    with db.get_db_connection() as conn:
        assert q.get_source(conn, 101, 'stable-user', 'cal', old['occurrence_key'])['disposition'] == 'candidate'


def test_other_owner_fence_during_loading_is_shared_but_does_not_purge_credentials(stack):
    service, transport = select_seed(stack)
    queue_connection(transport); run(service.callback(start(service, owner=202), code='synthetic'))
    async def fence():
        await service.disconnect(202, 'stable-user', revoke=True)
    # Remote coordinator must also be fake; its 200 remains fenced.
    async def hook():
        transport.results.append(Response(raw=b''))
        await fence()
        transport.results.append(page(future()))
    transport.hook = hook
    with pytest.raises(q.GoogleGrantFenceError):
        run(service.load_events(101, 'stable-user', generation()))
    assert candidate() is None
    with db.get_db_connection() as conn:
        assert q.get_credentials(conn, 101, 'stable-user') is not None
        assert q.get_credentials(conn, 202, 'stable-user') is None
        assert q.get_grant_fence(conn, q.google_grant_key('stable-user'))['phase'] == 'succeeded'


@pytest.mark.parametrize('calendar', ['.', '..'])
def test_calendar_dot_segments_cannot_change_fixed_endpoint(stack, calendar):
    service, transport = select_seed(stack, (calendar,))
    count = len(transport.calls)
    assert run(service.load_events(101, 'stable-user', generation()))['status'] == 'failed'
    assert len(transport.calls) == count


# GC10a3 end-to-end orchestration on the same fake transport as manual GC5.
SYNC_SCOPE = (101, 'stable-user', 'cal')


def sync(service, *, max_pages=4, gen=None, scope=SYNC_SCOPE):
    owner, account, calendar = scope
    return service.sync_calendar(owner, account, generation() if gen is None else gen, calendar, max_pages=max_pages)


def sync_state():
    with db.get_db_connection() as c:
        progress = q._sync_progress(c, SYNC_SCOPE)
        checkpoint = q._sync_checkpoint(c, SYNC_SCOPE)
        pending = c.execute('SELECT occurrence_key FROM google_calendar_pending_events ORDER BY occurrence_key').fetchall()
        return (dict(progress) if progress else None, dict(checkpoint) if checkpoint else None,
                [row['occurrence_key'] for row in pending])


def test_sync_initial_and_incremental_resume_across_instances_with_duplicate_events(stack):
    from services.google_calendar_connection_service import GoogleCalendarConnectionService
    service, transport = select_seed(stack, ('cal', 'unselected'))
    snapshot_generation = generation()
    transport.results.append(page(future('one'), nextPageToken='bootstrap-next'))
    assert run(sync(service, max_pages=1)) == {'status': 'more_work', 'pages': 1}
    assert candidate('one') is None
    progress, checkpoint, staged = sync_state()
    assert progress['position'] == 1 and checkpoint is None and len(staged) == 1

    other = GoogleCalendarConnectionService(service._settings, service._provider, clock=service._clock)
    transport.results.append(page(future('one'), future('two'), nextSyncToken='base'))
    assert run(sync(other, max_pages=1)) == {'status': 'completed', 'pages': 1}
    first, final = [call[2]['params'] for call in transport.calls[-2:]]
    assert final == dict(first, pageToken='bootstrap-next')
    assert first['timeMin'] == '2027-01-13T00:00:00+05:00'
    assert generation() == snapshot_generation
    assert sync_state()[1]['sync_token'] == 'base' and not sync_state()[2]
    assert candidate('one') and candidate('two')
    transport.results.extend([page(future('three'), nextPageToken='delta-next'),
                              page(future('three'), nextSyncToken='new')])
    assert run(sync(other)) == {'status': 'completed', 'pages': 2}
    first, final = [call[2]['params'] for call in transport.calls[-2:]]
    assert final == dict(first, pageToken='delta-next') and first['syncToken'] == 'base'
    assert not set(first) & {'timeMin', 'timeMax', 'updatedMin'}
    assert sync_state()[1]['sync_token'] == 'new' and not sync_state()[2]
    assert candidate('three')
    with pytest.raises(ValueError):
        run(sync(service, max_pages=5))


@pytest.mark.parametrize('terminal', [False, True])
def test_sync_publication_rolls_back_page_effects_and_progress(stack, monkeypatch, terminal):
    service, transport = select_seed(stack)
    transport.results.append(page(future('retained'), nextSyncToken='base'))
    run(sync(service))
    transport.results.append(page(future('staged'), nextPageToken='next'))
    assert run(sync(service, max_pages=1))['status'] == 'more_work'
    advance = {'nextSyncToken': 'final'} if terminal else {'nextPageToken': 'further'}
    original = q.stage_sync_events
    def fail(conn, *args, **kwargs):
        original(conn, *args, **kwargs)
        raise RuntimeError('injected after effects')
    with monkeypatch.context() as patch:
        patch.setattr(q, 'stage_sync_events', fail)
        transport.results.append(page(future('failed'), **advance))
        with pytest.raises(RuntimeError, match='injected'):
            run(sync(service, max_pages=1))
    progress, checkpoint, staged = sync_state()
    assert progress['position'] == 1 and progress['next_page_token'] == 'next'
    assert checkpoint['sync_token'] == 'base' and staged == [q.occurrence_identity('staged')[0]]
    assert candidate('staged') is None and candidate('failed') is None and candidate('retained')
    transport.results.append(page(future('retried'), nextSyncToken='done'))
    assert run(sync(service))['status'] == 'completed'
    assert candidate('staged') and candidate('retried') and not candidate('failed')


def test_sync_410_discards_only_staged_delta_and_recovery_preserves_gc9_state(stack):
    from test_google_calendar_source_apply import setup_apply, apply, command
    from test_google_calendar_source_review import review
    from services.tour_service import get_entry
    service, transport, detail, tour = setup_apply(stack)
    applied = command(service, detail, ['title'])
    assert apply(service, detail, applied)['status'] == 'applied'
    before_tour = get_entry(101, tour['entryId'])
    baseline = review(service, detail['id'])['baseline']
    transport.results.append(page(future('draft'), future('ignored'), future('removed'), nextSyncToken='base'))
    assert run(sync(service))['status'] == 'completed'

    def edit_and_ignore(c):
        for key, kind in [('draft', 'candidate'), ('ignored', 'ignored')]:
            key = q.occurrence_identity(key)[0]
            if kind == 'ignored':
                q.suppress_source(c, 101, 'stable-user', generation(), 'cal', key, kind)
            else:
                state = q.get_candidate(c, *SYNC_SCOPE, key)
                q.store_candidate(c, 101, 'stable-user', state['generation'], 'cal', key, state['source_revision'],
                                  source_snapshot=json.loads(state['source_snapshot']), draft_content={'title': 'manual'},
                                  daily_rate=29, rate_explicit=True)
    db.run_write_with_retry(edit_and_ignore)
    transport.results.extend([page({'id': 'event', 'status': 'cancelled'}, nextPageToken='delta-next'),
                              Response({}, status=410)])
    assert run(sync(service, max_pages=2)) == {'status': 'more_work', 'pages': 2}
    progress, checkpoint, staged = sync_state()
    assert progress['mode'] == 'recovery' and progress['position'] == 0 and not staged
    assert checkpoint['sync_token'] == 'base' and checkpoint['needs_rescan'] == 1
    assert not review(service, detail['id'])['sourceRemoved']

    changed = future('draft')
    changed['summary'] = 'updated while resyncing'
    transport.results.extend([page(changed, future('ignored'), nextPageToken='recovery-next'),
                              page({'id': 'removed', 'status': 'cancelled'}, nextSyncToken='recovered')])
    assert run(sync(service)) == {'status': 'completed', 'pages': 2}
    first, final = [call[2]['params'] for call in transport.calls[-2:]]
    assert 'syncToken' not in first and final == dict(first, pageToken='recovery-next')
    assert json.loads(candidate('draft')['draft_content']) == {'title': 'manual'}
    assert candidate('draft')['daily_rate'] == 29
    assert candidate('ignored') is None and candidate('removed') is None
    assert get_entry(101, tour['entryId']) == before_tour
    assert review(service, detail['id'])['baseline'] == baseline
    assert apply(service, detail, applied)['status'] == 'applied'
    assert sync_state()[1]['sync_token'] == 'recovered'


def test_sync_orders_recurring_parent_tombstone_after_instances_across_pages(stack):
    service, transport = select_seed(stack)
    child = future('child', recurringEventId='series', originalStartTime={'date': '2027-02-01'})
    transport.results.extend([page({'id': 'series', 'status': 'cancelled'}, nextPageToken='next'),
                              page(child, nextSyncToken='finished')])
    assert run(sync(service))['status'] == 'completed'
    assert candidate('child') is None
    child_key = q.occurrence_identity('child', series_id='series', original_start_type='date',
                                      original_start='2027-02-01')[0]
    with db.get_db_connection() as c:
        assert q.get_source(c, *SYNC_SCOPE, child_key)['disposition'] == 'source_removed'


def test_sync_window_rollover_and_explicit_moves_keep_ongoing_and_never_infer_deletion(stack):
    from dataclasses import replace
    service, transport = select_seed(stack)
    clock = stack[4]
    snap = service._snapshot(101, 'stable-user')
    payload = service._cipher.decrypt(snap.ciphertext, service._context(101, 'stable-user'), key_version=snap.key_version)
    new = service._cipher.encrypt(replace(payload, expires_at=clock['now'] + 200000), service._context(101, 'stable-user'))
    db.run_write_with_retry(lambda c: q.store_credentials(
        c, 101, 'stable-user', snap.generation, new.ciphertext, new.key_version, snap.grant_epoch))
    recurring = dict(recurringEventId='series', originalStartTime={'date': '2027-01-20'})
    ongoing = event('ongoing', '2027-01-14T16:00:00-08:00', '2027-01-16T18:00:00-08:00')
    entering = event('enters-window', '2028-01-15', '2028-01-16')
    transport.results.append(page(ongoing, entering, future('moves', **recurring), nextSyncToken='day-one'))
    assert run(sync(service))['status'] == 'completed'
    assert candidate('enters-window') is None
    assert json.loads(candidate('ongoing')['draft_content'])['startDate'] == '2027-01-15'
    before = candidate('moves')
    moved_out = event('moves', '2029-01-01', '2029-01-02', **recurring)
    moved_in = future('enters-via-delta')
    transport.results.append(page(moved_out, moved_in, nextSyncToken='same-day'))
    assert run(sync(service))['status'] == 'completed'
    after = candidate('moves')
    assert after['occurrence_key'] == before['occurrence_key'] and after['draft_content'] == before['draft_content']
    assert json.loads(after['source_snapshot'])['normalized']['startDate'] == '2029-01-01'
    assert candidate('enters-via-delta')
    clock['now'] += 86400
    transport.results.append(page(ongoing, entering, nextSyncToken='day-two'))
    assert run(sync(service))['status'] == 'completed'
    params = transport.calls[-1][2]['params']
    assert 'syncToken' not in params and params['timeMax'] == '2028-01-18T00:00:00+05:00'
    assert candidate('enters-window') and candidate('moves') and candidate('enters-via-delta')
    assert json.loads(candidate('ongoing')['draft_content'])['startDate'] == '2027-01-15'


@pytest.mark.parametrize('outer', ['gc5', 'gc5_again', 'gc10'])
def test_manual_and_sync_share_live_claim_in_both_directions_and_keep_checkpoint(stack, outer):
    from services.google_calendar_connection_service import GoogleCalendarConnectionService
    service, transport = select_seed(stack)
    transport.results.append(page(future('preloaded'), nextSyncToken='base'))
    assert run(sync(service))['status'] == 'completed'
    other = GoogleCalendarConnectionService(service._settings, service._provider, clock=service._clock)
    captured = []
    async def contender():
        if outer == 'gc5':
            captured.append(await sync(other))
        else:
            with pytest.raises(q.GoogleCalendarSyncBusy):
                await other.load_events(101, 'stable-user', generation())
            captured.append({'status': 'busy', 'pages': 0})
    transport.hook = contender
    old_gen = generation()
    if outer.startswith('gc5'):
        transport.results.append(page(future('manual')))
        assert run(service.load_events(101, 'stable-user', old_gen))['status'] == 'loaded'
        assert generation() > old_gen and candidate('manual')
        assert sync_state()[1]['sync_token'] == 'base'
        assert sync_state()[1]['generation'] == generation()
        transport.results.append(page(nextSyncToken='continued'))
        assert run(sync(service))['status'] == 'completed'
        assert transport.calls[-1][2]['params']['syncToken'] == 'base'
    else:
        transport.results.append(page(nextSyncToken='continued'))
        assert run(sync(service))['status'] == 'completed'
        assert generation() == old_gen
    assert captured == [{'status': 'busy', 'pages': 0}]


def test_sync_expiry_reclaim_fences_delayed_provider_and_finishes_once(stack):
    from services.google_calendar_connection_service import GoogleCalendarConnectionService
    service, transport = select_seed(stack)
    other = GoogleCalendarConnectionService(service._settings, service._provider, clock=service._clock)
    async def delayed():
        stack[4]['now'] += 90
        transport.results.append(page(future('fresh'), nextSyncToken='newer'))
        assert await sync(other) == {'status': 'completed', 'pages': 1}
        transport.results.append(page(future('late'), nextSyncToken='late'))
    transport.hook = delayed
    assert run(sync(service)) == {'status': 'stale', 'pages': 1}
    assert candidate('fresh') and not candidate('late')
    assert sync_state()[1]['sync_token'] == 'newer'


@pytest.mark.parametrize('action', ['disconnect', 'reconnect', 'reselection', 'delete', 'grant'])
def test_sync_drops_delayed_pages_after_lifecycle_changes(stack, action):
    service, transport = select_seed(stack)
    gen = generation()
    async def change():
        def mutate(c):
            if action in ('disconnect', 'reconnect'):
                getattr(q, action)(c, 101, 'stable-user', gen)
            elif action == 'delete':
                q.delete_integration_data(c, 101, 'stable-user', gen)
            elif action == 'grant':
                q.begin_grant_revocation(c, q.google_grant_key('stable-user'), b'v' * 32, 1)
            else:
                for selected in (False, True):
                    q.upsert_calendar(c, 101, 'stable-user', gen, 'cal', selected=selected, timezone_name='Asia/Tashkent')
        db.run_write_with_retry(mutate)
        transport.results.append(page(future('old'), nextSyncToken='not-committed'))
    transport.hook = change
    assert run(sync(service)) == {'status': 'recovery_required' if action == 'grant' else 'stale', 'pages': 1}
    assert candidate('old') is None and sync_state()[1] is None and not sync_state()[2]


@pytest.mark.parametrize(('response', 'code'), [
    (lambda: Response({}, status=503), 'provider_unavailable'),
    (lambda: asyncio.TimeoutError(), 'provider_unavailable'),
    (lambda: Response({'error': 'invalid_token'}, status=401), 'reauthorization_required'),
    (lambda: page(future('invalid')), 'provider_invalid'),
])
def test_sync_failures_classify_and_resume_exact_progress(stack, response, code):
    service, transport = select_seed(stack)
    transport.results.extend([page(future('stage'), nextPageToken='next'), response()])
    assert run(sync(service)) == {'status': code, 'pages': 2}
    assert sync_state()[0]['position'] == 1 and sync_state()[1] is None and not candidate('stage')
    transport.results.append(page(nextSyncToken='complete'))
    assert run(sync(service)) == {'status': 'completed', 'pages': 1}
    assert transport.calls[-1][2]['params']['pageToken'] == 'next'
    assert candidate('stage')


def test_sync_refuses_disabled_wrong_owner_and_unselected_before_provider_refresh(stack):
    from services.google_calendar_connection_service import GoogleCalendarConnectionService
    from test_google_calendar_oauth_provider import token
    service, transport = select_seed(stack, ('cal', 'unselected'))
    stack[4]['now'] += 7200
    cfg = config(False)
    disabled = GoogleCalendarConnectionService(cfg, GoogleCalendarOAuthClient(cfg, transport=transport))
    before = len(transport.calls)
    assert run(sync(disabled)) == {'status': 'integration_disabled', 'pages': 0}
    assert run(sync(service, scope=(202, 'stable-user', 'cal'))) == {'status': 'stale', 'pages': 0}
    assert run(sync(service, scope=(101, 'stable-user', 'unselected'))) == {'status': 'stale', 'pages': 0}
    assert run(sync(service, gen=generation() + 1)) == {'status': 'stale', 'pages': 0}
    assert len(transport.calls) == before
    transport.results.extend([Response(token()), Response({'id': 'stable-user'}), page(nextSyncToken='bootstrap')])
    assert run(sync(service)) == {'status': 'completed', 'pages': 1}
    assert len(transport.calls) == before + 3


def test_sync_caps_per_call_and_staged_work_without_advancing_checkpoint(stack, monkeypatch):
    import services.google_calendar_connection_service as implementation
    service, transport = select_seed(stack)
    transport.results.extend(page(future(f'evt-{i}'), nextPageToken=f'token-{i}') for i in range(4))
    assert run(sync(service)) == {'status': 'more_work', 'pages': 4}
    assert len(sync_state()[2]) == 4
    monkeypatch.setattr(implementation, '_SYNC_MAX_PENDING_EVENTS', 4)
    transport.results.append(page(future('overflow'), nextSyncToken='must-not-commit'))
    assert run(sync(service)) == {'status': 'provider_invalid', 'pages': 1}
    progress, checkpoint, staged = sync_state()
    assert progress['position'] == 4 and checkpoint is None and len(staged) == 4
    assert candidate('evt-0') is None and candidate('overflow') is None


def test_manual_after_released_delta_restarts_from_committed_checkpoint(stack):
    service, transport = select_seed(stack)
    transport.results.append(page(nextSyncToken='base'))
    assert run(sync(service))['status'] == 'completed'
    transport.results.append(page(future('staged-before-manual'), nextPageToken='old-page'))
    assert run(sync(service, max_pages=1))['status'] == 'more_work'
    assert sync_state()[2] and candidate('staged-before-manual') is None

    transport.results.append(page(future('manual')))
    assert run(service.load_events(101, 'stable-user', generation()))['status'] == 'loaded'
    assert sync_state()[0] is None and not sync_state()[2]
    assert sync_state()[1]['sync_token'] == 'base'
    assert sync_state()[1]['generation'] == generation()
    transport.results.append(page(future('delta-after-manual'), nextSyncToken='fresh'))
    assert run(sync(service))['status'] == 'completed'
    params = transport.calls[-1][2]['params']
    assert params['syncToken'] == 'base' and 'pageToken' not in params
    assert candidate('delta-after-manual') and not candidate('staged-before-manual')


def test_conflicting_cross_page_duplicate_keeps_staged_progress_and_no_domain_effects(stack):
    service, transport = select_seed(stack)
    first = future('duplicate')
    second = dict(first, summary='different revision')
    transport.results.extend([page(first, nextPageToken='next'), page(second, nextSyncToken='bad')])
    assert run(sync(service)) == {'status': 'provider_invalid', 'pages': 2}
    assert sync_state()[0]['position'] == 1 and sync_state()[1] is None
    assert not candidate('duplicate')
    transport.results.append(page(first, nextSyncToken='valid'))
    assert run(sync(service))['status'] == 'completed'
    assert candidate('duplicate')


def test_selection_change_during_credential_refresh_fences_credential_and_event_publication(stack):
    from test_google_calendar_oauth_provider import token
    service, transport = select_seed(stack)
    gen = generation()
    previous = service._snapshot(101, 'stable-user')
    stack[4]['now'] += 7200

    async def deselect():
        def update(conn):
            q.upsert_calendar(conn, 101, 'stable-user', gen, 'cal', selected=False, timezone_name='Asia/Tashkent')
            q.advance_work_generation(conn, 101, 'stable-user', gen)
        db.run_write_with_retry(update)
    transport.hook = deselect
    transport.results.extend([Response(token()), Response({'id': 'stable-user'})])
    assert run(sync(service, gen=gen)) == {'status': 'stale', 'pages': 0}
    assert service._snapshot(101, 'stable-user').ciphertext == previous.ciphertext
    assert sync_state() == (None, None, [])


def test_sync_targets_only_one_of_multiple_selected_calendars(stack):
    service, transport = select_seed(stack, ('cal', 'another'))
    before = len(transport.calls)
    transport.results.append(page(future('one'), nextSyncToken='single-calendar'))
    assert run(sync(service)) == {'status': 'completed', 'pages': 1}
    assert len(transport.calls) == before + 1
    assert candidate('one') and candidate('one', calendar='another') is None
    with db.get_db_connection() as conn:
        assert q._sync_checkpoint(conn, (101, 'stable-user', 'another')) is None


def test_sync_conflicting_provider_alias_rolls_back_terminal_page_and_reports_protocol_error(stack):
    service, transport = select_seed(stack)
    first = future('same-alias', recurringEventId='series', originalStartTime={'date': '2027-02-01'})
    second = future('same-alias', recurringEventId='series', originalStartTime={'date': '2027-02-02'})
    transport.results.extend([page(first, nextPageToken='next'), page(second, nextSyncToken='bad')])
    assert run(sync(service)) == {'status': 'provider_invalid', 'pages': 2}
    progress, checkpoint, staged = sync_state()
    assert progress['position'] == 1 and checkpoint is None and len(staged) == 1
    assert candidate('same-alias') is None
    transport.results.append(page(nextSyncToken='valid'))
    assert run(sync(service)) == {'status': 'completed', 'pages': 1}
    assert candidate('same-alias')
