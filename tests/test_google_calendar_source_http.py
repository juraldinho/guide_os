"""GC9c real in-process router/auth with isolated DB and synthetic provider sources."""
import json
import sqlite3
from urllib.parse import urlencode
import aiohttp
_LOCAL_REQUEST = aiohttp.ClientSession.request
from dataclasses import replace
import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from database import db, google_calendar_queries as q
from services.google_calendar_connection_service import GoogleCalendarConnectionService
from services.google_calendar_oauth_client import GoogleCalendarOAuthClient
from services.miniapp_api_settings import MiniAppApiSettings
from web_api.app import register_google_calendar_routes
from web_api.auth import create_miniapp_session
from test_google_calendar_connection_service import stack
from test_google_calendar_source_apply import setup_apply, command
from test_google_calendar_source_review import discovery_seed, review, reload
from test_google_calendar_candidates import run
from test_google_calendar_loading import generation, future
from services.tour_service import get_entry, edit_tour_note


@pytest.fixture
def source_http(stack):
    s,t,d,c=setup_apply(stack)
    return s,t,d,c,_source_http_client(s,t,d['id'])


def _source_http_client(s, t, default_source=None):
    cfg=replace(s._settings,redirect_uri='https://staging.example.invalid/app/v1/google-calendar/oauth/callback')
    def build(enabled=True):
        app=web.Application();app['miniapp_settings']=MiniAppApiSettings(enabled=True)
        register_google_calendar_routes(app,google_settings=replace(cfg,enabled=enabled),
            provider=GoogleCalendarOAuthClient(replace(cfg,enabled=enabled),transport=t,clock=s._clock),clock=s._clock)
        return app
    app=build()
    sessions={owner:create_miniapp_session(owner,3600)[0] for owner in (101,202)}
    async def call(method='GET',suffix=None,data=None,owner=101,auth=True,account='stable-user',source=None,raw=None,headers=None,enabled=True):
        hdr={'Content-Type':'application/json',**(headers or {})}
        if auth:hdr['Authorization']='Bearer '+sessions[owner]
        path=f'/app/v1/google-calendar/accounts/{account}/sources'
        if default_source is None:
            path += '?' + (suffix if suffix is not None else urlencode({'generation': generation()}))
        else:
            path += f'/{source or default_source}/' + (suffix or f'review?generation={generation()}')
        target=app if enabled else build(False)
        req=make_mocked_request(method,path,headers=hdr,app=target)
        req._read_bytes=raw if raw is not None else json.dumps(data or {}).encode()
        match=await target.router.resolve(req);match.add_app(target);req._match_info=match
        response=await match.handler(req)
        assert response.headers['Cache-Control']=='no-store'
        assert response.headers['Referrer-Policy']=='no-referrer'
        return response.status,json.loads(response.text)
    call.app=app
    call.sessions=sessions
    return call


def test_review_and_apply_auth_evidence_replay_and_no_provider_io(source_http):
    s,t,d,c,call=source_http
    before=get_entry(101,c['entryId']);pending=list(t.results)
    status,payload=run(call());assert status==200
    assert payload['data']['version']==review(s,d['id'])['version']
    assert get_entry(101,c['entryId'])==before and list(t.results)==pending
    encoded=json.dumps(payload)
    for forbidden in ('occurrence_key','account_key','access_token','confirmation_fingerprint'):
        assert forbidden not in encoded
    data=command(s,d)
    result=run(call('POST','apply',data,headers={'Idempotency-Key':data['commandKey']}))
    assert result[0]==200 and result[1]['data']['status']=='applied'
    assert run(call('POST','apply',data))[1]['data']==result[1]['data']
    changed=get_entry(101,c['entryId']);assert changed['title']=='New title'
    for field in ('income','payment','status','note','location'):assert changed[field]==before[field]
    assert run(call('POST','apply',dict(data,groups=['notes'])))[0]==409


@pytest.mark.parametrize('kind',['missing','invalid','disabled','owner','account','source','forged'])
def test_auth_isolation_and_flags(source_http,kind):
    s,t,d,c,call=source_http;data=command(s,d)
    options={};expected=409
    if kind=='missing':options={'auth':False};expected=401
    if kind=='invalid':options={'auth':False,'headers':{'Authorization':'Bearer invalid'}};expected=401
    if kind=='disabled':options={'enabled':False};expected=503
    if kind=='owner':options={'owner':202}
    if kind=='account':options={'account':'foreign'}
    if kind=='source':options={'source':'9999999'}
    if kind=='forged':data['owner']=202;expected=400
    status,payload=run(call('POST','apply',data,**options));assert status==expected
    assert 'data' not in payload
    assert get_entry(101,c['entryId'])['title']=='Local title'


@pytest.mark.parametrize('kind',['unknown','type','empty','rate','groups','key','json','oversize','query','header'])
def test_strict_transport_rejects_without_apply(source_http,kind):
    s,t,d,c,call=source_http;data=command(s,d);options={};suffix='apply'
    if kind=='unknown':data['extra']=True
    if kind=='type':data['generation']=True
    if kind=='empty':data['groups']=[]
    if kind=='rate':data['dailyRate']='99'
    if kind=='groups':data['groups']=['income']
    if kind=='key':data['commandKey']='invalid'
    if kind=='json':options={'raw':b'['}
    if kind=='oversize':options={'raw':b' '*65537}
    if kind=='query':suffix='apply?owner=202'
    if kind=='header':options={'headers':{'Idempotency-Key':'different'}}
    assert run(call('POST',suffix,data,**options))[0]==400
    assert get_entry(101,c['entryId'])['title']=='Local title'


@pytest.mark.parametrize('kind',['local','source','disconnect','unknown','removed','interval','multirow'])
def test_lifecycle_and_unsupported_outcomes(source_http,kind):
    s,t,d,c,call=source_http
    if kind=='unknown':db.run_write_with_retry(lambda conn:conn.execute('UPDATE google_calendar_source_reviews SET baseline_snapshot=NULL'))
    if kind=='interval':
        raw=future();raw.update(start={'dateTime':'2027-04-01T23:00:00+05:00'},end={'dateTime':'2027-04-02T01:00:00+05:00'});reload(s,t,raw)
    if kind=='multirow':
        from database.queries import create_tour
        create_tour(101,'Other','City','2027-05-01','2027-05-01','confirmed',tour_group_id=c['groupId'])
    data=command(s,d)
    if kind=='local':edit_tour_note(101,int(c['entryId']),'Later')
    if kind=='source':reload(s,t,future())
    if kind=='disconnect':run(s.disconnect(101,'stable-user'))
    if kind=='removed':reload(s,t,{'id':'event','status':'cancelled'})
    status,payload=run(call('POST','apply',data))
    assert status==(422 if kind=='interval' else 409)
    assert payload['error']['code']==('correction_required' if kind=='interval' else 'review_required' if kind in ('unknown','multirow') else 'candidate_stale')


@pytest.mark.parametrize('kind',['warn','block'])
def test_http_conflicts_and_explicit_ack(source_http,kind):
    from database.queries import create_tour
    s,t,d,c,call=source_http
    raw=future();raw.update(start={'dateTime':'2027-04-01T09:00:00+05:00'},end={'dateTime':'2027-04-01T10:00:00+05:00'});reload(s,t,raw)
    create_tour(101,'Other','City','2027-04-01','2027-04-01','confirmed',start_time='12:00' if kind=='warn' else '09:00',end_time='13:00')
    data=command(s,d,['schedule']);status,payload=run(call('POST','apply',data))
    assert status==409 and payload['error']['code']==('conflict_ack_required' if kind=='warn' else 'calendar_conflict')
    if kind=='warn':
        data['conflictToken']=payload['error']['details']['conflictToken']
        assert run(call('POST','apply',data))[0]==200


@pytest.mark.parametrize('method',['source_change_review','apply_source_changes'])
def test_unexpected_failure_is_safe_500_without_retry(source_http,monkeypatch,method):
    s,t,d,c,call=source_http;calls=[]
    def fail(*args,**kwargs):calls.append(1);raise RuntimeError('private credential payload')
    monkeypatch.setattr(GoogleCalendarConnectionService,method,fail)
    status,payload=run(call() if method=='source_change_review' else call('POST','apply',command(s,d)))
    assert status==500 and payload['error']['code']=='internal_error'
    assert 'private' not in json.dumps(payload) and calls==[1]


@pytest.mark.parametrize('query',['','generation=1&generation=1','generation=1&owner=202','generation=true'])
def test_review_query_shape_is_strict(source_http,query):
    s,t,d,c,call=source_http
    assert run(call(suffix='review?'+query))[0]==400


def test_current_allowlist_is_enforced(source_http):
    s,t,d,c,call=source_http
    call.app['miniapp_settings']=MiniAppApiSettings(enabled=True,allowlist=frozenset({202}))
    assert run(call())[0]==403
    assert run(call('POST','apply',command(s,d)))[0]==403


@pytest.mark.parametrize('kind',['unknown','removed','interval','multirow'])
def test_review_preserves_explicit_eligibility_evidence(source_http,kind):
    s,t,d,c,call=source_http
    if kind=='unknown':db.run_write_with_retry(lambda conn:conn.execute('UPDATE google_calendar_source_reviews SET baseline_snapshot=NULL'))
    if kind=='removed':reload(s,t,{'id':'event','status':'cancelled'})
    if kind=='interval':
        raw=future();raw.update(start={'dateTime':'2027-04-01T23:00:00+05:00'},end={'dateTime':'2027-04-02T01:00:00+05:00'});reload(s,t,raw)
    if kind=='multirow':
        from database.queries import create_tour
        create_tour(101,'Other','City','2027-05-01','2027-05-01','confirmed',tour_group_id=c['groupId'])
    status,payload=run(call());assert status==200
    data=payload['data']
    if kind=='unknown':assert not data['baselineKnown'] and data['changes'] is None
    if kind=='removed':assert data['sourceRemoved'] and data['currentSource'] is None
    if kind=='interval':assert data['currentSource']['requiresManualCorrection']
    if kind=='multirow':assert len(data['localTours'])==2


def test_real_loopback_http_review_apply_and_oversize(source_http, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer
    s,t,d,c,call=source_http
    def local_only(session, method, url, **kwargs):
        assert str(url).startswith('http://127.0.0.1:')
        return _LOCAL_REQUEST(session,method,url,**kwargs)
    monkeypatch.setattr(aiohttp.ClientSession,'request',local_only)
    async def scenario():
        async with TestClient(TestServer(call.app)) as client:
            collection='/app/v1/google-calendar/accounts/stable-user/sources'
            path=f'{collection}/{d["id"]}'
            headers={'Authorization':'Bearer '+call.sessions[101]}
            response=await client.get(collection,params={'generation':generation()},headers=headers)
            assert response.status==200 and (await response.json())['data']['items'][0]['id']==d['id']
            response=await client.get(collection,params={'generation':generation()},headers=headers,json={'owner':202})
            assert response.status==400 and (await response.json())['error']['code']=='validation_error'
            response=await client.get(path+'/review?generation='+str(generation()),headers=headers)
            assert response.status==200 and (await response.json())['data']['version']
            response=await client.post(path+'/apply',json=command(s,d),headers=headers)
            assert response.status==200 and (await response.json())['data']['status']=='applied'
            response=await client.post(path+'/apply',data=' '*65537,headers={**headers,'Content-Type':'application/json'})
            assert response.status==400 and (await response.json())['error']['code']=='validation_error'
    run(scenario())


def test_apply_rejects_duplicate_json_fields(source_http):
    s,t,d,c,call=source_http
    data=command(s,d)
    raw=json.dumps(data)[:-1]+',"generation":'+str(data['generation'])+'}'
    assert run(call('POST','apply',raw=raw.encode()))[0]==400


@pytest.fixture
def discovery_http(stack):
    service, transport, drafts = discovery_seed(stack, count=5)
    return service, transport, drafts, _source_http_client(service, transport)


def test_discovery_http_paginates_minimal_current_summaries_without_writes(discovery_http, monkeypatch):
    from test_google_calendar_loading import page

    service, transport, drafts, call = discovery_http
    changed = future('batch-0')
    changed['summary'] = 'Changed upstream'
    transport.results.append(page(changed, {'id': 'batch-1', 'status': 'cancelled'},
                                  *(future(f'batch-{i}') for i in range(2, 5))))
    run(service.load_events(101, 'stable-user', generation()))

    def remove_evidence(conn):
        for index, column in [(2, 'baseline_snapshot'), (4, 'current_snapshot')]:
            conn.execute(
                f'UPDATE google_calendar_source_reviews SET {column}=NULL WHERE occurrence_key='
                '(SELECT occurrence_key FROM google_calendar_sources WHERE rowid=?)',
                (int(drafts[index]['id']),),
            )

    db.run_write_with_retry(remove_evidence)
    tables = ('tours', 'google_calendar_sources', 'google_calendar_source_reviews',
              'google_calendar_candidates', 'google_calendar_apply_commands')

    def snapshot():
        with db.get_db_connection() as conn:
            return {table: [tuple(row) for row in conn.execute(f'SELECT * FROM {table} ORDER BY rowid')]
                    for table in tables}

    def forbidden_call(*args, **kwargs):
        pytest.fail('Discovery must not make provider requests or per-item review calls')

    monkeypatch.setattr(transport, 'request', forbidden_call)
    monkeypatch.setattr(GoogleCalendarConnectionService, 'source_change_review', forbidden_call)
    before = snapshot()

    def fetch_page(**params):
        status, payload = run(call(suffix=urlencode({'generation': generation(), **params})))
        assert status == 200 and set(payload) == {'data', 'meta'}
        result = payload['data']
        assert set(result) == {'generation', 'items', 'nextCursor'}
        assert result['generation'] == generation()
        return result

    first = fetch_page(pageSize=2)
    assert first['nextCursor']
    second = fetch_page(pageSize=2, cursor=first['nextCursor'])
    assert second['nextCursor']
    third = fetch_page(pageSize=2, cursor=second['nextCursor'])
    assert third['nextCursor'] is None
    expected = [
        ('changed', True, True, False),
        ('source_removed', True, None, True),
        ('baseline_unknown', False, None, False),
        ('unchanged', True, False, False),
        ('source_unavailable', True, None, False),
    ]
    items = [
        {'id': draft['id'], 'title': f'Tour {i}', 'state': state,
         'baselineKnown': known, 'hasDifferences': differences, 'sourceRemoved': removed}
        for i, (draft, (state, known, differences, removed)) in enumerate(zip(drafts, expected, strict=True))
    ]
    assert [first['items'], second['items'], third['items']] == [items[:2], items[2:4], items[4:]]
    assert fetch_page() == fetch_page(pageSize=50) == {
        'generation': generation(), 'items': items, 'nextCursor': None,
    }
    assert snapshot() == before


@pytest.mark.parametrize(('options', 'status', 'code'), [
    ({'auth': False}, 401, 'auth_required'),
    ({'auth': False, 'headers': {'Authorization': 'Bearer invalid'}}, 401, 'auth_required'),
    ({'enabled': False}, 503, 'integration_disabled'),
    ({'account': 'foreign'}, 409, 'candidate_stale'),
    ({'owner': 202, 'headers': {'X-Dev-User-Id': '101'}}, 409, 'candidate_stale'),
])
def test_discovery_http_auth_and_account_isolation(discovery_http, options, status, code):
    *_, call = discovery_http
    actual, payload = run(call(**options))
    assert actual == status and payload['error']['code'] == code and 'data' not in payload


def test_discovery_http_enforces_allowlist_and_durable_session(discovery_http):
    *_, call = discovery_http
    call.app['miniapp_settings'] = MiniAppApiSettings(enabled=True, allowlist=frozenset({202}))
    status, payload = run(call())
    assert (status, payload['error']['code']) == (403, 'forbidden')

    call.app['miniapp_settings'] = MiniAppApiSettings(enabled=True, dev_auth=True)
    for headers in ({'X-Dev-User-Id': '101'}, {'Authorization': 'Bearer dev:101'}):
        status, payload = run(call(auth=False, headers=headers))
        assert (status, payload['error']['code']) == (401, 'auth_required')


@pytest.mark.parametrize('query', [
    '', 'pageSize=1', 'generation=0', 'generation=true', 'generation=01',
    'generation=%2B1', 'generation=%EF%BC%91', 'generation=9223372036854775808',
    'generation=1&generation=1', 'generation=1&pageSize=1&pageSize=2',
    'generation=1&pageSize=', 'generation=1&pageSize=0', 'generation=1&pageSize=51',
    'generation=1&pageSize=1.0', 'generation=1&pageSize=01', 'generation=1&cursor=',
    'generation=1&cursor=x&cursor=y', 'generation=1&cursor=' + 'x' * 2049,
    'generation=1&owner=101', 'generation=1&source=1',
])
def test_discovery_http_strict_query(discovery_http, query):
    *_, call = discovery_http
    status, payload = run(call(suffix=query))
    assert (status, payload['error']['code']) == (400, 'validation_error')


@pytest.mark.parametrize('kind', ['foreign_owner', 'foreign_account', 'generation', 'new_generation',
                                  'page_size', 'malformed', 'fence', 'expired'])
def test_discovery_http_rejects_foreign_or_stale_cursor(discovery_http, stack, kind):
    *_, call = discovery_http
    gen = generation()
    request = {'generation': gen, 'pageSize': 1}
    status, first = run(call(suffix=urlencode(request)))
    assert status == 200
    request['cursor'] = first['data']['nextCursor']
    options = {}
    expected = 'candidate_stale'

    if kind == 'foreign_owner':
        options['owner'] = 202
    elif kind == 'foreign_account':
        options['account'] = 'foreign'
    elif kind in ('generation', 'new_generation'):
        db.run_write_with_retry(lambda conn: q.advance_work_generation(conn, 101, 'stable-user', gen))
        if kind == 'new_generation':
            request['generation'] = generation()
    elif kind == 'page_size':
        request['pageSize'] = 2
    elif kind == 'malformed':
        request['cursor'] = 'not a cursor'
    elif kind == 'fence':
        db.run_write_with_retry(lambda conn: q.begin_grant_revocation(
            conn, q.google_grant_key('stable-user'), b'x' * 32, 100))
        expected = 'recovery_required'
    elif kind == 'expired':
        stack[4]['now'] += 86400
        expected = 'reauthorization_required'

    status, payload = run(call(suffix=urlencode(request), **options))
    assert (status, payload['error']['code']) == (409, expected)
    assert 'data' not in payload and payload['error']['details'] == {}


@pytest.mark.parametrize('failure', [RuntimeError, ValueError, sqlite3.OperationalError])
def test_discovery_http_unexpected_error_is_safe(discovery_http, monkeypatch, failure):
    *_, call = discovery_http

    def fail(*args, **kwargs):
        raise failure('private credential payload')

    monkeypatch.setattr(GoogleCalendarConnectionService, 'linked_sources', fail)
    status, payload = run(call())
    assert status == 500 and payload['error']['code'] == 'internal_error'
    assert 'private' not in json.dumps(payload) and 'data' not in payload
