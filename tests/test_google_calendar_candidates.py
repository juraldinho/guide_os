"""GC6 candidate APIs/domain with fake provider and isolated SQLite."""
import asyncio
import json
from dataclasses import replace

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from database import db, google_calendar_queries as q
from database.queries import create_tour
from services.google_calendar_connection_service import GoogleCalendarCandidateStale
from services.google_calendar_oauth_client import GoogleCalendarOAuthClient
from services.miniapp_api_settings import MiniAppApiSettings
from web_api.auth import create_miniapp_session
from test_google_calendar_connection_service import stack
from test_google_calendar_loading import select_seed, page, future, generation, event


def run(value): return asyncio.run(value)


def seeded(stack, raw=None):
    service, transport = select_seed(stack)
    transport.results.append(page(raw or future()))
    run(service.load_events(101, 'stable-user', generation()))
    summary = service.candidates(101, 'stable-user', generation())['candidates'][0]
    detail = service.candidates(101, 'stable-user', generation(), candidate_id=summary['id'])
    return service, transport, detail


def body(detail, **changes):
    value = dict(generation=detail['generation'], version=detail['version'], draft=dict(detail['draft']),
                 dailyRate=detail['dailyRate'], reviewSource=False, intervalReviewed=False)
    value.update(changes)
    return value


def detail_now(service, identifier):
    return service.candidates(101, 'stable-user', generation(), candidate_id=identifier)


def core_snapshot():
    with db.get_db_connection() as conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'google_calendar_%' AND name NOT LIKE 'sqlite_%'")]
        return {t: sorted(repr(tuple(r)) for r in conn.execute('SELECT * FROM "' + t + '"')) for t in tables}


def test_list_detail_sanitization_defaults_full_dates_and_unknown_rate(stack):
    raw = event('ongoing', '2027-01-01', '2027-02-03', creator={'email': 'private@example.invalid'},
                attendees=[{'email': 'never-return@example.invalid'}])
    service, _, detail = seeded(stack, raw)
    listed = service.candidates(101, 'stable-user', generation())
    summary = listed['candidates'][0]
    assert summary['startDate'] == '2027-01-01' and summary['endDate'] == '2027-02-02'
    assert summary['sourceLabel'] == 'Google Calendar' and summary['dailyRate'] is None
    assert detail['draft']['status'] == 'reserved' and detail['draft']['paymentStatus'] == 'unpaid'
    assert detail['estimatedTotal'] is None and not detail['sourceChanged']
    assert 'draft' not in summary and 'notes' not in summary
    for hidden in ('private@example.invalid', 'never-return', 'access_token', 'refresh_token', 'occurrence_key', 'account_key', 'event_id'):
        assert hidden not in json.dumps(detail)


@pytest.mark.parametrize('rate', [None, '0', '12', '9223372036854775807'])
def test_rate_unknown_zero_positive_and_full_integer_precision(stack, rate):
    service, _, detail = seeded(stack)
    updated = service.mutate_candidate(101, 'stable-user', detail['id'], body(detail, dailyRate=rate))
    assert updated['dailyRate'] == rate
    assert updated['estimatedTotal'] == (str(int(rate) * 2) if rate is not None else None)
    current = detail_now(service, detail['id'])
    assert current['dailyRate'] == rate
    with db.get_db_connection() as conn:
        row = q.read_import_candidates(conn, 101, 'stable-user', candidate_id=int(detail['id']))
        assert bool(row['rate_explicit']) == (rate is not None)
        assert row['daily_rate'] == (int(rate) if rate is not None else None)


@pytest.mark.parametrize('rate', ['', '01', '-1', '1.5', '9223372036854775808', 0, True, 'nan'])
def test_invalid_rate_never_saves(stack, rate):
    service, _, detail = seeded(stack)
    with pytest.raises(ValueError):
        service.mutate_candidate(101, 'stable-user', detail['id'], body(detail, dailyRate=rate))
    assert detail_now(service, detail['id'])['dailyRate'] is None


@pytest.mark.parametrize('changes', [
    {'startDate': '2027-02-30'}, {'endDate': '2027-01-01'}, {'title': '  '},
    {'startTime': '09:00', 'endTime': None}, {'startTime': '23:00', 'endTime': '01:00'},
    {'startTime': '25:00', 'endTime': '26:00'}, {'status': 'invalid'}, {'paymentStatus': 'refunded'},
])
def test_invalid_drafts_are_rejected_without_losing_saved_values(stack, changes):
    service, _, detail = seeded(stack)
    draft = dict(detail['draft'], **changes)
    with pytest.raises(ValueError):
        service.mutate_candidate(101, 'stable-user', detail['id'], body(detail, draft=draft))
    assert detail_now(service, detail['id'])['draft'] == detail['draft']


def test_unsupported_interval_requires_valid_correction_and_explicit_review(stack):
    raw = event(start='2027-02-01T23:00:00+05:00', end='2027-02-02T01:00:00+05:00')
    service, _, detail = seeded(stack, raw)
    assert detail['requiresCorrection']
    assert detail['sourceInterval']['start']['dateTime'] == '2027-02-01T23:00:00+05:00'
    with pytest.raises(ValueError):
        service.mutate_candidate(101, 'stable-user', detail['id'], body(detail, intervalReviewed=True))
    draft = dict(detail['draft'], startTime=None, endTime=None)
    with pytest.raises(ValueError):
        service.mutate_candidate(101, 'stable-user', detail['id'], body(detail, draft=draft))
    updated = service.mutate_candidate(101, 'stable-user', detail['id'], body(detail, draft=draft, intervalReviewed=True))
    assert not updated['requiresCorrection']
    assert updated['draft']['startDate'] == '2027-02-01' and updated['draft']['endDate'] == '2027-02-02'


def test_reload_new_source_retains_edits_rate_and_review_until_explicit_ack(stack):
    service, transport, detail = seeded(stack)
    edit = body(detail, draft=dict(detail['draft'], title='Guide edit', notes='Local notes'), dailyRate='0')
    saved = service.mutate_candidate(101, 'stable-user', detail['id'], edit)
    changed = future(); changed.update(summary='Changed source', description='Changed notes')
    transport.results.append(page(changed)); run(service.load_events(101, 'stable-user', generation()))
    current = detail_now(service, detail['id'])
    assert current['draft'] == saved['draft'] and current['dailyRate'] == '0' and current['sourceChanged']
    assert current['source']['title'] == 'Changed source' and current['source']['notes'] == 'Changed notes'
    reviewed = service.mutate_candidate(101, 'stable-user', detail['id'], body(current, reviewSource=True))
    assert reviewed['sourceChanged'] is False and reviewed['draft']['title'] == 'Guide edit'
    transport.results.append(page(changed)); run(service.load_events(101, 'stable-user', generation()))
    assert detail_now(service, detail['id'])['sourceChanged'] is False


def test_ignore_is_durable_after_loading_and_does_not_touch_core_tables(stack):
    service, transport, detail = seeded(stack)
    create_tour(101, 'Existing company', 'Samarkand', '2027-02-01', '2027-02-02', 'confirmed', income=100, payment_status='paid', title='Existing tour')
    before = core_snapshot()
    service.mutate_candidate(101, 'stable-user', detail['id'],
                             {'generation': generation(), 'version': detail['version']}, ignore=True)
    assert service.candidates(101, 'stable-user', generation())['candidates'] == []
    transport.results.append(page(future())); run(service.load_events(101, 'stable-user', generation()))
    assert service.candidates(101, 'stable-user', generation())['candidates'] == []
    assert core_snapshot() == before
    with db.get_db_connection() as conn:
        assert conn.execute("SELECT disposition FROM google_calendar_sources WHERE user_id=101").fetchone()[0] == 'ignored'


def test_cancelled_source_is_read_only_without_deleted_private_content(stack):
    service, transport, detail = seeded(stack)
    transport.results.append(page({'id': 'event', 'status': 'cancelled'}))
    run(service.load_events(101, 'stable-user', generation()))
    current = detail_now(service, detail['id'])
    assert current['state'] == 'source_removed' and current['draft'] is None and current['source'] is None
    assert 'Private' not in json.dumps(current)
    with pytest.raises(GoogleCalendarCandidateStale):
        service.mutate_candidate(101, 'stable-user', current['id'], body(detail, generation=generation(), version=current['version']))


def test_stale_edit_and_ignore_cannot_overwrite_newer_edits(stack):
    service, _, detail = seeded(stack)
    updated = service.mutate_candidate(101, 'stable-user', detail['id'], body(detail, draft=dict(detail['draft'], title='New edit')))
    assert updated['version'] != detail['version']
    for ignore in (False, True):
        stale = {'generation':generation(),'version':detail['version']} if ignore else body(detail)
        with pytest.raises(GoogleCalendarCandidateStale):
            service.mutate_candidate(101, 'stable-user', detail['id'], stale, ignore=ignore)
    assert detail_now(service, detail['id'])['draft']['title'] == 'New edit'


@pytest.mark.parametrize('race', ['disconnect', 'reconnect', 'load', 'selection', 'fence'])
def test_lifecycle_guards_prevent_old_candidate_reads_and_mutations(stack, race):
    service, transport, detail = seeded(stack)
    if race == 'disconnect': run(service.disconnect(101, 'stable-user'))
    elif race == 'reconnect':
        from test_google_calendar_connection_service import queue_connection, start
        queue_connection(transport); run(service.callback(start(service), code='synthetic'))
    elif race == 'load':
        transport.results.append(page(future())); run(service.load_events(101, 'stable-user', generation()))
    elif race == 'selection':
        db.run_write_with_retry(lambda c: q.advance_work_generation(c, 101, 'stable-user', generation()))
    else:
        db.run_write_with_retry(lambda c: q.begin_grant_revocation(c, q.google_grant_key('stable-user'), b'f'*32, 1))
    with pytest.raises((GoogleCalendarCandidateStale, q.GoogleGrantFenceError)):
        service.candidates(101, 'stable-user', detail['generation'], candidate_id=detail['id'])
    with pytest.raises((GoogleCalendarCandidateStale, q.GoogleGrantFenceError)):
        service.mutate_candidate(101, 'stable-user', detail['id'], body(detail))
    with pytest.raises((GoogleCalendarCandidateStale, q.GoogleGrantFenceError)):
        service.mutate_candidate(101, 'stable-user', detail['id'],
                                 {'generation':detail['generation'],'version':detail['version']}, ignore=True)


def test_editing_all_draft_fields_and_unknown_rate_does_not_mutate_core_domains(stack):
    service, _, detail = seeded(stack)
    create_tour(101, 'Existing company', 'Samarkand', '2027-02-01', '2027-02-02', 'confirmed', income=100, payment_status='paid', title='Existing tour')
    before = core_snapshot()
    draft = dict(detail['draft'], startDate='2026-12-01', endDate='2027-02-02', status='confirmed', paymentStatus='paid')
    updated = service.mutate_candidate(101, 'stable-user', detail['id'], body(detail, draft=draft, dailyRate=None))
    assert updated['dailyRate'] is None and updated['estimatedTotal'] is None
    assert core_snapshot() == before


def test_candidate_pagination_has_owner_scoped_stable_cursor(stack):
    service, transport = select_seed(stack)
    transport.results.append(page(*(future('e'+str(i)) for i in range(55))))
    run(service.load_events(101, 'stable-user', generation()))
    first = service.candidates(101, 'stable-user', generation())
    assert len(first['candidates']) == 50 and first['nextCursor']
    second = service.candidates(101, 'stable-user', generation(), after=first['nextCursor'])
    assert len(second['candidates']) == 5 and second['nextCursor'] is None
    assert not {r['id'] for r in first['candidates']} & {r['id'] for r in second['candidates']}


def test_authenticated_candidate_routes_ownership_and_strict_body(stack):
    from web_api.app import register_google_calendar_routes
    from test_google_calendar_connection_service import queue_connection, start
    service, transport, detail = seeded(stack)
    queue_connection(transport); run(service.callback(start(service, owner=202), code='synthetic-other'))
    with db.get_db_connection() as conn:
        other_gen = q.get_connection_state(conn, 202, 'stable-user')['generation']
    cfg = replace(service._settings, redirect_uri='https://staging.example.invalid/app/v1/google-calendar/oauth/callback')
    app=web.Application(); app['miniapp_settings']=MiniAppApiSettings(enabled=True)
    register_google_calendar_routes(app,google_settings=cfg,
        provider=GoogleCalendarOAuthClient(cfg,transport=transport,clock=service._clock),clock=service._clock)
    sessions={owner:create_miniapp_session(owner,3600)[0] for owner in (101,202)}
    async def call(method, path, data=None, owner=101, auth=True):
        headers={'Content-Type':'application/json'}
        if auth: headers['Authorization']='Bearer '+sessions[owner]
        request=make_mocked_request(method,'/app/v1/google-calendar/accounts/stable-user/candidates'+path,headers=headers,app=app)
        request._read_bytes=json.dumps(data or {}).encode()
        match=await app.router.resolve(request);match.add_app(app);request._match_info=match
        response=await match.handler(request)
        return response.status,json.loads(response.text)
    prefix='/'+detail['id']; current=generation()
    assert run(call('GET','?generation='+str(current),auth=False))[0]==401
    assert run(call('GET',prefix+'?generation='+str(other_gen),owner=202))[0]==409
    assert run(call('GET','?generation='+str(other_gen),owner=202))[1]['data']['candidates']==[]
    assert run(call('PUT',prefix,body(detail),owner=202))[0]==409
    assert run(call('POST',prefix+'/ignore',{'generation':other_gen,'version':detail['version']},owner=202))[0]==409
    assert run(call('GET','?generation='+str(current)+'&owner=202'))[0]==400
    assert run(call('PUT',prefix,dict(body(detail),user_id=202)))[0]==400
    assert run(call('POST',prefix+'/ignore',{'generation':current,'version':detail['version'],'revoke':True}))[0]==400
    assert run(call('GET',prefix+'?generation='+str(current)))[0]==200
    code,result=run(call('PUT',prefix,body(detail,dailyRate='0')))
    assert code==200 and result['data']['dailyRate']=='0'
    confirmation = confirm_body(result['data'])
    assert run(call('POST', prefix+'/confirm', confirmation, auth=False))[0] == 401
    assert run(call('POST', prefix+'/confirm', dict(confirmation, user_id=202)))[0] == 400
    assert run(call('POST', prefix+'/confirm', confirmation, owner=202))[0] == 409
    code, created = run(call('POST', prefix+'/confirm', confirmation))
    assert code == 200 and created['data']['status'] == 'created'
    assert run(call('POST', prefix+'/confirm', confirmation))[1]['data'] == created['data']
    batch_data={'items':[{'id':detail['id'],'confirmation':confirmation}]}
    assert run(call('POST','/confirm-batch',batch_data,auth=False))[0]==401
    assert run(call('POST','/confirm-batch',dict(batch_data,owner=202)))[0]==400
    assert run(call('POST','/confirm-batch',batch_data,owner=202))[1]['data']['items'][0]['result']['status']=='stale'
    assert run(call('POST','/confirm-batch',batch_data))[1]['data']['items'][0]['result']==created['data']



def test_interval_review_survives_same_revision_and_requires_review_after_change(stack):
    raw=event(start='2027-02-01T23:00:00+05:00',end='2027-02-02T01:00:00+05:00')
    service,transport,detail=seeded(stack,raw)
    corrected=dict(detail['draft'],startTime=None,endTime=None)
    service.mutate_candidate(101,'stable-user',detail['id'],body(detail,draft=corrected,intervalReviewed=True))
    transport.results.append(page(raw));run(service.load_events(101,'stable-user',generation()))
    assert not detail_now(service,detail['id'])['requiresCorrection']
    raw['description']='Source revision changed'
    transport.results.append(page(raw));run(service.load_events(101,'stable-user',generation()))
    current=detail_now(service,detail['id'])
    assert current['requiresCorrection'] and current['draft']['startTime'] is None
    with pytest.raises(ValueError):
        service.mutate_candidate(101,'stable-user',detail['id'],body(current))


def test_legacy_revision_unknown_and_nested_private_source_fields_are_not_returned(stack):
    service,_,detail=seeded(stack)
    with db.get_db_connection() as conn:
        row=dict(q.read_import_candidates(conn,101,'stable-user',candidate_id=int(detail['id'])))
    snapshot=json.loads(row['source_snapshot']);snapshot.pop('draftSourceRevision')
    snapshot['start']['private']='do-not-return'
    snapshot['creator']={'email':'do-not-return'}
    db.run_write_with_retry(lambda c:q.store_candidate(c,101,'stable-user',generation(),row['calendar_key'],row['occurrence_key'],
        row['source_revision'],source_snapshot=snapshot,draft_content=json.loads(row['draft_content'])))
    current=detail_now(service,detail['id'])
    assert current['sourceChanged'] is None
    assert 'do-not-return' not in json.dumps(current)


def test_storage_write_rollback_does_not_partially_save_draft_metadata(stack, monkeypatch):
    service,_,detail=seeded(stack)
    original=q.store_candidate
    def fail(*args,**kwargs):
        original(*args,**kwargs)
        raise ValueError('Synthetic rollback')
    monkeypatch.setattr(q,'store_candidate',fail)
    with pytest.raises(ValueError):
        service.mutate_candidate(101,'stable-user',detail['id'],body(detail,dailyRate='5',reviewSource=True))
    assert detail_now(service,detail['id'])['version']==detail['version']


# GC7 confirmation: real SQLite transactions, no provider/network calls.
def confirmed_draft(stack, **draft_changes):
    service, transport, detail = seeded(stack)
    detail = service.mutate_candidate(101, 'stable-user', detail['id'],
        body(detail, dailyRate='12', draft=dict(detail['draft'], **draft_changes)))
    return service, transport, detail


def confirm_body(detail, **changes):
    from uuid import uuid4
    return dict(generation=detail['generation'], version=detail['version'], requestId=str(uuid4()),
                conflictToken=None, **changes)


def confirm(service, detail, data):
    return service.confirm_candidate(101, 'stable-user', detail['id'], data)


def test_gc7_atomic_normal_multi_day_creation_income_and_replay(stack):
    from services.tour_service import get_entry, list_entries
    service, transport, detail = confirmed_draft(stack)
    data = confirm_body(detail)
    result = confirm(service, detail, data)
    assert result['status'] == 'created'
    tour = get_entry(101, result['entryId'])
    assert tour['income'] == 12 and tour['start_date'] == '2027-02-01' and tour['end_date'] == '2027-02-02'
    assert tour['payment'] == 'unpaid' and tour['status'] == 'reserved'
    assert tour['group_id'] == result['groupId']
    assert len(list_entries(101, '2027-02-01', '2027-02-02')) == 1
    assert confirm(service, detail, data) == result
    assert service.candidates(101, 'stable-user', generation())['candidates'] == []
    transport.results.append(page(future())); run(service.load_events(101,'stable-user',generation()))
    assert service.candidates(101,'stable-user',generation())['candidates'] == []
    assert confirm(service, detail, data) == result


def test_gc7_explicit_zero_single_day_and_unknown_rate(stack):
    service, _, detail = seeded(stack)
    with pytest.raises(ValueError): confirm(service, detail, confirm_body(detail))
    detail=service.mutate_candidate(101,'stable-user',detail['id'],body(detail,dailyRate='0',
        draft=dict(detail['draft'],endDate=detail['draft']['startDate'])))
    result=confirm(service, detail, confirm_body(detail))
    from services.tour_service import get_entry
    tour=get_entry(101,result['entryId'])
    assert tour['income']==0 and tour['start_date']==tour['end_date']


@pytest.mark.parametrize('deletion', ['single', 'group'])
def test_gc7_deletion_retains_receipt_and_tombstone_across_disconnect_and_reload(stack,deletion):
    from database.queries import delete_tour_by_id,delete_tours_by_group_id
    service,transport,detail=confirmed_draft(stack);data=confirm_body(detail)
    result=confirm(service,detail,data)
    if deletion=='single': assert delete_tour_by_id(101,int(result['entryId']))
    else: assert delete_tours_by_group_id(101,result['groupId'])==1
    with db.get_db_connection() as conn:
        source=q.confirmation_source(conn,101,'stable-user',int(detail['id']))
        assert source['disposition']=='tour_deleted'
        assert 'Private' not in source['confirmation_fingerprint']
    transport.results.append(page(future()));run(service.load_events(101,'stable-user',generation()))
    assert service.candidates(101,'stable-user',generation())['candidates']==[]
    run(service.disconnect(101,'stable-user'))
    assert confirm(service,detail,data)==result
    with db.get_db_connection() as conn: assert conn.execute('SELECT count(*) FROM tours').fetchone()[0]==0


def test_gc7_conflicting_key_new_key_and_cross_user_fail_closed(stack):
    service,_,detail=confirmed_draft(stack);data=confirm_body(detail);confirm(service,detail,data)
    for mutation in [dict(data,version='0'*64),confirm_body(detail)]:
        with pytest.raises(GoogleCalendarCandidateStale):confirm(service,detail,mutation)
    with pytest.raises(GoogleCalendarCandidateStale):service.confirm_candidate(202,'stable-user',detail['id'],data)
    with pytest.raises(GoogleCalendarCandidateStale):service.confirm_candidate(101,'other-account',detail['id'],data)


@pytest.mark.parametrize('stage', ['create', 'link'])
def test_gc7_rolls_back_creation_link_and_evidence(stack,monkeypatch,stage):
    service,_,detail=confirmed_draft(stack)
    if stage=='link': target=q; name='link_tour_group'
    else:
        from services import tour_service
        target=tour_service;name='create_tour_entry'
    original=getattr(target,name)
    def failing(*args,**kwargs):
        original(*args,**kwargs)
        raise ValueError('Synthetic failure after write')
    monkeypatch.setattr(target,name,failing)
    with pytest.raises(ValueError):confirm(service,detail,confirm_body(detail))
    with db.get_db_connection() as conn:
        assert conn.execute('SELECT count(*) FROM tours').fetchone()[0]==0
        assert q.confirmation_source(conn,101,'stable-user',int(detail['id']))['disposition']=='candidate'
    assert detail_now(service,detail['id'])['version']==detail['version']


def test_gc7_warn_ack_is_bound_to_full_authoritative_calendar_snapshot(stack):
    service,_,detail=confirmed_draft(stack,startTime='09:00',endTime='10:00')
    existing=create_tour(101,'Other','City','2027-02-01','2027-02-01','reserved',start_time='12:00',end_time='13:00')
    data=confirm_body(detail);warning=confirm(service,detail,data)
    assert warning['status']=='conflict'
    ack=dict(data,conflictToken=warning['conflictToken'])
    from database.queries import update_tour_company
    update_tour_company(101,existing,'Changed authoritative conflict')
    assert confirm(service,detail,ack)['status']=='review_required'
    newer=confirm(service,detail,data)
    assert newer['conflictToken']!=warning['conflictToken']
    result=confirm(service,detail,dict(data,conflictToken=newer['conflictToken']))
    assert result['status']=='created'


@pytest.mark.parametrize('kind',['tour','day_off'])
def test_gc7_preserves_existing_miniapp_time_and_dayoff_blocks(stack,kind):
    service,_,detail=confirmed_draft(stack)
    create_tour(101,'Existing','City','2027-02-01','2027-02-01','confirmed',entry_type=kind)
    assert confirm(service,detail,confirm_body(detail))['status']=='blocked'
    assert detail_now(service,detail['id'])['dailyRate']=='12'


@pytest.mark.parametrize('change',['edit','source','disconnect','select','ignore','cancel','fence'])
def test_gc7_stale_reviews_never_publish(stack,change):
    service,transport,detail=confirmed_draft(stack);data=confirm_body(detail)
    if change=='edit':service.mutate_candidate(101,'stable-user',detail['id'],body(detail,dailyRate='13'))
    if change in ('source','cancel'):
        raw=future();raw['description']='Changed'
        transport.results.append(page(raw if change=='source' else {'id':'event','status':'cancelled'}))
        run(service.load_events(101,'stable-user',generation()))
    if change=='disconnect':run(service.disconnect(101,'stable-user'))
    if change=='select':db.run_write_with_retry(lambda c:q.advance_work_generation(c,101,'stable-user',generation()))
    if change=='ignore':service.mutate_candidate(101,'stable-user',detail['id'],{'generation':generation(),'version':detail['version']},ignore=True)
    if change=='fence':db.run_write_with_retry(lambda c:q.begin_grant_revocation(c,q.google_grant_key('stable-user'),b'x'*32,100))
    with pytest.raises((GoogleCalendarCandidateStale,q.GoogleGrantFenceError)):
        confirm(service,detail,data)
    with db.get_db_connection() as conn:assert conn.execute('SELECT count(*) FROM tours').fetchone()[0]==0


def test_gc7_concurrent_requests_create_exactly_one_group(stack):
    from concurrent.futures import ThreadPoolExecutor
    service,_,detail=confirmed_draft(stack);data=confirm_body(detail)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda _:confirm(service,detail,data),range(2)))
    assert results[0]==results[1]
    with db.get_db_connection() as conn:assert conn.execute('SELECT count(*) FROM tours').fetchone()[0]==1


# GC8: orchestration shares GC7's only creation path.
def batch_seed(stack, count=3, timed=False):
    service, transport = select_seed(stack)
    transport.results.append(page(*(future('batch-'+str(i)) for i in range(count))))
    run(service.load_events(101,'stable-user',generation()))
    drafts=[]
    for row in service.candidates(101,'stable-user',generation())['candidates']:
        detail=detail_now(service,row['id'])
        draft=dict(detail['draft'])
        if timed: draft.update(startTime='09:00',endTime='10:00')
        detail=service.mutate_candidate(101,'stable-user',detail['id'],body(detail,dailyRate='0',draft=draft))
        drafts.append(detail)
    return service,transport,drafts


def batch_item(detail): return {'id':detail['id'],'confirmation':confirm_body(detail)}
def batch_confirm(service, items, owner=101): return service.confirm_batch(owner,'stable-user',{'items':items})['items']
def statuses(rows): return [r['result']['status'] for r in rows]


@pytest.mark.parametrize('bad', ['empty','large','duplicate_id','duplicate_key','shape','generation','version','owner'])
def test_gc8_prevalidates_every_item_before_any_creation(stack,bad):
    service,_,drafts=batch_seed(stack,2)
    items=[batch_item(d) for d in drafts]
    if bad=='empty':items=[]
    elif bad=='large':items=items*11
    elif bad=='duplicate_id':items[1]['id']=items[0]['id']
    elif bad=='duplicate_key':items[1]['confirmation']['requestId']=items[0]['confirmation']['requestId']
    elif bad=='shape':items[1]['extra']='forbidden'
    elif bad=='owner':items[1]['confirmation']['owner']=202
    elif bad=='generation':items[1]['confirmation']['generation']=True
    else:items[1]['confirmation']['version']='bad'
    with pytest.raises(ValueError):batch_confirm(service,items)
    with db.get_db_connection() as conn:assert conn.execute('SELECT count(*) FROM tours').fetchone()[0]==0


def test_gc8_partial_success_unknown_rate_stale_foreign_and_replay(stack):
    service,_,drafts=batch_seed(stack)
    changed=service.mutate_candidate(101,'stable-user',drafts[1]['id'],body(drafts[1],dailyRate=None))
    items=[batch_item(drafts[0]),batch_item(changed),batch_item(drafts[2])]
    items[2]['id']='999999'
    rows=batch_confirm(service,items)
    assert statuses(rows)==['created','invalid','stale']
    assert statuses(batch_confirm(service,items))==['created','invalid','stale']
    assert statuses(batch_confirm(service,items,owner=202))==['stale']*3
    with db.get_db_connection() as conn:assert conn.execute('SELECT count(*) FROM tours').fetchone()[0]==1


def test_gc8_earlier_commit_blocks_later_item_and_warning_requires_own_ack(stack):
    service,_,drafts=batch_seed(stack,2,True)
    second=service.mutate_candidate(101,'stable-user',drafts[1]['id'],body(drafts[1],dailyRate='0',draft=dict(drafts[1]['draft'],startTime='12:00',endTime='13:00')))
    items=[batch_item(drafts[0]),batch_item(second)]
    rows=batch_confirm(service,items)
    assert statuses(rows)==['created','conflict']
    assert batch_confirm(service,[items[1]])[0]==rows[1]
    items[1]['confirmation']['conflictToken']=rows[1]['result']['conflictToken']
    create_tour(101,'Changed','City','2027-02-01','2027-02-01','reserved',start_time='15:00',end_time='16:00')
    assert statuses(batch_confirm(service,[items[1]]))==['review_required']
    items[1]['confirmation']['conflictToken']=None
    warning=batch_confirm(service,[items[1]])[0]['result']
    items[1]['confirmation']['conflictToken']=warning['conflictToken']
    assert statuses(batch_confirm(service,[items[1]]))==['created']
    assert statuses(batch_confirm(service,items))==['created','created']


@pytest.mark.parametrize('race',['disconnect','source','rollback','lost_response','interrupt'])
def test_gc8_mid_batch_races_preserve_success_and_exact_retry(stack,monkeypatch,race):
    service,transport,drafts=batch_seed(stack,2)
    if race=='rollback':
        drafts[1]=service.mutate_candidate(101,'stable-user',drafts[1]['id'],body(drafts[1],dailyRate='0',draft=dict(drafts[1]['draft'],startDate='2027-03-01',endDate='2027-03-02')))
    items=[batch_item(d) for d in drafts]
    original=service.confirm_candidate
    calls=0
    def wrapped(owner,account,identifier,data):
        nonlocal calls
        calls+=1
        if calls==2:
            if race=='disconnect':run(service.disconnect(101,'stable-user'))
            if race=='source':
                raw=future('batch-1');raw['description']='Changed'
                transport.results.append(page(raw))
                run(service.load_events(101,'stable-user',generation()))
            if race=='interrupt':raise KeyboardInterrupt()
            if race=='rollback':
                original_link=q.link_tour_group
                def fail(*args,**kwargs):
                    original_link(*args,**kwargs)
                    raise RuntimeError('private failure')
                with monkeypatch.context() as patch:
                    patch.setattr(q,'link_tour_group',fail)
                    return original(owner,account,identifier,data)
        result=original(owner,account,identifier,data)
        if race=='lost_response' and calls==1:raise RuntimeError('Response lost after commit')
        return result
    monkeypatch.setattr(service,'confirm_candidate',wrapped)
    if race=='interrupt':
        with pytest.raises(KeyboardInterrupt):batch_confirm(service,items)
    else:
        rows=batch_confirm(service,items)
        assert rows[0]['result']['status']==('unknown' if race=='lost_response' else 'created')
        assert rows[1]['result']['status']==('unknown' if race=='rollback' else 'blocked' if race=='lost_response' else 'stale')
        assert 'private' not in json.dumps(rows)
    monkeypatch.setattr(service,'confirm_candidate',original)
    assert batch_confirm(service,[items[0]])[0]['result']['status']=='created'
    with db.get_db_connection() as conn:assert conn.execute('SELECT count(*) FROM tours').fetchone()[0]==1
    if race=='rollback':assert detail_now(service,items[1]['id'])['version']==drafts[1]['version']


@pytest.mark.parametrize('mode',['single_batch','batch_batch'])
def test_gc8_concurrent_creation_is_source_unique(stack,mode):
    from concurrent.futures import ThreadPoolExecutor
    service,_,drafts=batch_seed(stack,1)
    item=batch_item(drafts[0])
    other=batch_item(drafts[0])
    def one():
        try:return service.confirm_candidate(101,'stable-user',item['id'],item['confirmation'])['status']
        except GoogleCalendarCandidateStale:return 'stale'
    with ThreadPoolExecutor(max_workers=2) as pool:
        a=pool.submit(one if mode=='single_batch' else lambda:statuses(batch_confirm(service,[item]))[0])
        b=pool.submit(lambda:statuses(batch_confirm(service,[other]))[0])
        assert sorted([a.result(),b.result()])==['created','stale']
    with db.get_db_connection() as conn:assert conn.execute('SELECT count(*) FROM tours').fetchone()[0]==1


def test_gc8_mixed_blocked_warning_invalid_stale_and_eligible(stack):
    service,_,drafts=batch_seed(stack,5,True)
    # Distinct ranges let all five outcomes coexist in one ordered batch.
    for index in range(1,5):
        date=f'2027-03-{index:02}'
        drafts[index]=service.mutate_candidate(101,'stable-user',drafts[index]['id'],body(drafts[index],dailyRate=None if index==2 else '0',
            draft=dict(drafts[index]['draft'],startDate=date,endDate=date)))
    create_tour(101,'Block','City','2027-02-01','2027-02-01','confirmed',entry_type='day_off')
    create_tour(101,'Warning','City','2027-03-01','2027-03-01','reserved',start_time='12:00',end_time='13:00')
    items=[batch_item(d) for d in drafts];items[3]['id']='999999'
    assert statuses(batch_confirm(service,items))==['blocked','conflict','invalid','stale','created']
    assert statuses(batch_confirm(service,items))==['blocked','conflict','invalid','stale','created']


@pytest.mark.parametrize('boundary',['create','link'])
def test_gc8_rollback_boundary_retry_preserves_previous_success(stack,monkeypatch,boundary):
    service,_,drafts=batch_seed(stack,2)
    drafts[1]=service.mutate_candidate(101,'stable-user',drafts[1]['id'],body(drafts[1],dailyRate='0',draft=dict(drafts[1]['draft'],startDate='2027-03-01',endDate='2027-03-02')))
    items=[batch_item(d) for d in drafts]
    from services import tour_service
    target,name=(tour_service,'create_tour_entry') if boundary=='create' else (q,'link_tour_group')
    original=getattr(target,name)
    count=0
    def fail_second(*args,**kwargs):
        nonlocal count
        count+=1
        value=original(*args,**kwargs)
        if count==2:raise RuntimeError('private content')
        return value
    with monkeypatch.context() as patch:
        patch.setattr(target,name,fail_second)
        assert statuses(batch_confirm(service,items))==['created','unknown']
    assert detail_now(service,items[1]['id'])['version']==drafts[1]['version']
    assert statuses(batch_confirm(service,items))==['created','created']
    with db.get_db_connection() as conn:assert conn.execute('SELECT count(*) FROM tours').fetchone()[0]==2


def test_gc8_conflicting_key_and_new_key_after_deletion_never_recreate(stack):
    from services.tour_service import delete_tour
    service,_,drafts=batch_seed(stack,1);item=batch_item(drafts[0])
    result=batch_confirm(service,[item])[0]['result']
    assert delete_tour(101,int(result['entryId']))
    assert batch_confirm(service,[item])[0]['result']==result
    conflict={'id':item['id'],'confirmation':dict(item['confirmation'],version='0'*64)}
    assert statuses(batch_confirm(service,[conflict]))==['stale']
    assert statuses(batch_confirm(service,[batch_item(drafts[0])]))==['stale']
    with db.get_db_connection() as conn:assert conn.execute('SELECT count(*) FROM tours').fetchone()[0]==0
