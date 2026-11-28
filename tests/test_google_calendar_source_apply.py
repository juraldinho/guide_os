"""GC9b1 isolated explicit apply; no HTTP/provider IO beyond fake loading."""
import json
from uuid import uuid4
from concurrent.futures import ThreadPoolExecutor
import pytest
from database import db, google_calendar_queries as q
from services.google_calendar_connection_service import GoogleCalendarCandidateStale
from services.tour_service import get_entry, delete_tour, edit_tour_note
from test_google_calendar_connection_service import stack
from test_google_calendar_source_review import ready, review, reload
from test_google_calendar_candidates import confirm, confirm_body
from test_google_calendar_loading import future, generation


def setup_apply(stack, **changes):
    service,transport,detail=ready(stack)
    created=confirm(service,detail,confirm_body(detail))
    raw=future();raw.update(summary='New title',description='New notes',location='New city',**changes)
    reload(service,transport,raw)
    return service,transport,detail,created


def command(service,detail,groups=None):
    r=review(service,detail['id'])
    return dict(generation=generation(),version=r['version'],commandKey=str(uuid4()),groups=groups or ['title'],conflictToken=None)


def apply(service,detail,data,owner=101):return service.apply_source_changes(owner,'stable-user',detail['id'],data)


def test_partial_apply_preserves_finance_and_unselected_fields_and_replays(stack):
    s,t,d,created=setup_apply(stack)
    before=get_entry(101,created['entryId']);data=command(s,d)
    result=apply(s,d,data)
    assert result['status']=='applied'
    after=get_entry(101,created['entryId'])
    assert after['title']=='New title'
    for field in ('income','payment','status','note','location','company','start_date','end_date'):
        assert after[field]==before[field]
    r=review(s,d['id']);assert r['baseline']['title']=='New title'
    assert r['baseline']['notes']=='Private notes'
    assert 'notes' in {c['field'] for c in r['changes']}
    assert apply(s,d,data)==result
    edit_tour_note(101,int(created['entryId']),'Later')
    assert apply(s,d,data)==result and get_entry(101,created['entryId'])['note']=='Later'
    with pytest.raises(GoogleCalendarCandidateStale):apply(s,d,dict(data,groups=['notes']))


@pytest.mark.parametrize('change',['local','source','baseline','generation','deleted','removed','owner'])
def test_stale_and_ineligible_apply_never_mutates(stack,change):
    s,t,d,c=setup_apply(stack);data=command(s,d)
    if change=='local':edit_tour_note(101,int(c['entryId']),'Later')
    if change=='source':
        raw=future();raw['summary']='Third';reload(s,t,raw)
    if change=='baseline':apply(s,d,command(s,d,['notes']))
    if change=='generation':db.run_write_with_retry(lambda conn:q.advance_work_generation(conn,101,'stable-user',generation()))
    if change=='deleted':delete_tour(101,int(c['entryId']))
    if change=='removed':reload(s,t,{'id':'event','status':'cancelled'})
    before=get_entry(101,c['entryId'])
    with pytest.raises(GoogleCalendarCandidateStale):apply(s,d,data,owner=202 if change=='owner' else 101)
    assert get_entry(101,c['entryId'])==before


@pytest.mark.parametrize('stage',['update','finish'])
def test_atomic_failure_rolls_back_all_writes(stack,monkeypatch,stage):
    from services import tour_service
    s,t,d,c=setup_apply(stack);data=command(s,d)
    before=review(s,d['id']);tour=get_entry(101,c['entryId'])
    target,name=(tour_service,'update_tour_entry') if stage=='update' else (q,'finish_source_apply')
    original=getattr(target,name)
    def fail(*a,**k):
        original(*a,**k)
        raise RuntimeError('Injected failure')
    with monkeypatch.context() as patch:
        patch.setattr(target,name,fail)
        with pytest.raises(RuntimeError):apply(s,d,data)
    assert review(s,d['id'])==before and get_entry(101,c['entryId'])==tour
    with db.get_db_connection() as conn:assert conn.execute('SELECT count(*) FROM google_calendar_apply_commands').fetchone()[0]==0
    assert apply(s,d,data)['status']=='applied'


def test_concurrent_commands_reject_obsolete_review(stack):
    s,t,d,c=setup_apply(stack);data=command(s,d);other=dict(data,commandKey=str(uuid4()))
    def run(value):
        try:return apply(s,d,value)['status']
        except GoogleCalendarCandidateStale:return 'stale'
    with ThreadPoolExecutor(2) as pool:assert sorted(pool.map(run,[data,other]))==['applied','stale']


def test_unknown_baseline_and_empty_selection(stack):
    s,t,d,c=setup_apply(stack)
    db.run_write_with_retry(lambda conn:conn.execute('UPDATE google_calendar_source_reviews SET baseline_snapshot=NULL'))
    assert apply(s,d,command(s,d))['status']=='review_required'
    with pytest.raises(ValueError):apply(s,d,dict(command(s,d),groups=[]))
    with pytest.raises(ValueError):apply(s,d,dict(command(s,d),groups=['income']))


def test_note_clear_and_noop_receipt(stack):
    s,t,d,c=setup_apply(stack);raw=future();raw['description']='';reload(s,t,raw)
    data=command(s,d,['notes']);assert apply(s,d,data)['status']=='applied'
    assert get_entry(101,c['entryId'])['note'] is None
    data=command(s,d,['notes']);assert apply(s,d,data)['status']=='applied'
    assert apply(s,d,data)['status']=='applied'


@pytest.mark.parametrize('multi',[False,True])
def test_schedule_updates_and_explicit_time_clear(stack,multi):
    s,t,d,c=setup_apply(stack)
    from database.queries import update_tour_extended
    update_tour_extended(101,int(c['entryId']),start_time='12:00',end_time='13:00')
    raw=future();raw.update(start={'date':'2027-04-01'},end={'date':'2027-04-04' if multi else '2027-04-02'})
    reload(s,t,raw)
    assert apply(s,d,command(s,d,['schedule']))['status']=='applied'
    entry=get_entry(101,c['entryId']);assert entry['start_date']=='2027-04-01'
    assert entry['end_date']==('2027-04-03' if multi else '2027-04-01')
    assert entry['start_time'] is entry['end_time'] is None


@pytest.mark.parametrize('kind',['warn','block','off'])
def test_authoritative_conflicts_and_acknowledgement(stack,kind):
    from database.queries import create_tour
    s,t,d,c=setup_apply(stack)
    raw=future();raw.update(start={'dateTime':'2027-04-01T09:00:00+05:00'},end={'dateTime':'2027-04-01T10:00:00+05:00'})
    reload(s,t,raw)
    create_tour(101,'Other','City','2027-04-01','2027-04-01','confirmed',start_time='12:00' if kind=='warn' else '09:00',end_time='13:00',entry_type='day_off' if kind=='off' else 'tour')
    data=command(s,d,['schedule']);result=apply(s,d,data)
    assert result['status']==('conflict' if kind=='warn' else 'blocked')
    if kind=='warn':
        ack=dict(data,conflictToken=result['conflictToken'])
        assert apply(s,d,ack)['status']=='applied'
        assert apply(s,d,ack)['status']=='applied'


def test_changed_conflict_snapshot_requires_fresh_ack(stack):
    from database.queries import create_tour, update_tour_extended
    s,t,d,c=setup_apply(stack)
    raw=future();raw.update(start={'dateTime':'2027-04-01T09:00:00+05:00'},end={'dateTime':'2027-04-01T10:00:00+05:00'})
    reload(s,t,raw)
    other=create_tour(101,'Other','City','2027-04-01','2027-04-01','confirmed',start_time='12:00',end_time='13:00')
    data=command(s,d,['schedule']);warning=apply(s,d,data)
    update_tour_extended(101,other,title='Changed')
    assert apply(s,d,dict(data,conflictToken=warning['conflictToken']))['status']=='review_required'


def test_disconnect_and_protected_assignments_cannot_apply(stack):
    from database.queries import update_tour_extended
    from test_google_calendar_candidates import run
    s,t,d,c=setup_apply(stack)
    update_tour_extended(101,int(c['entryId']),source='guide_operator')
    data=command(s,d)
    with pytest.raises(GoogleCalendarCandidateStale):apply(s,d,data)
    run(s.disconnect(101,'stable-user'))
    with pytest.raises(GoogleCalendarCandidateStale):apply(s,d,data)


def test_success_receipt_survives_deletion_disconnect_and_identical_concurrency(stack):
    from test_google_calendar_candidates import run
    s,t,d,c=setup_apply(stack);data=command(s,d)
    with ThreadPoolExecutor(2) as pool:results=list(pool.map(lambda _:apply(s,d,data),range(2)))
    assert results[0]==results[1]
    delete_tour(101,int(c['entryId']));run(s.disconnect(101,'stable-user'))
    assert apply(s,d,data)==results[0]
    assert get_entry(101,c['entryId']) is None


def test_unsupported_interval_requires_correction(stack):
    s,t,d,c=setup_apply(stack)
    raw=future();raw.update(start={'dateTime':'2027-04-01T23:00:00+05:00'},end={'dateTime':'2027-04-02T01:00:00+05:00'})
    reload(s,t,raw)
    assert apply(s,d,command(s,d,['schedule']))['status']=='correction_required'
