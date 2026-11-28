"""GC9a: source evidence only; isolated DB, fake provider, no HTTP/frontend/apply."""
import json
from dataclasses import replace

import pytest

from database import db, google_calendar_queries as q
from services.google_calendar_connection_service import GoogleCalendarCandidateStale, GoogleCalendarConnectionError
from services.tour_service import delete_tour, get_entry
from test_google_calendar_connection_service import stack
from test_google_calendar_candidates import seeded, body, detail_now, confirm_body, confirm, run
from test_google_calendar_loading import page, future, generation


def review(service, identifier, owner=101, account='stable-user', gen=None):
    return service.source_change_review(owner, account, identifier, generation() if gen is None else gen)


def reload(service, transport, raw):
    transport.results.append(page(raw))
    result=run(service.load_events(101,'stable-user',generation()))
    assert result['status']=='loaded'
    return result


def ready(stack, raw=None):
    service,transport,detail=seeded(stack,raw)
    detail=service.mutate_candidate(101,'stable-user',detail['id'],body(detail,dailyRate='17',
        draft=dict(detail['draft'],title='Local title',notes='Local notes',status='confirmed',paymentStatus='paid')))
    return service,transport,detail


def content_rows():
    with db.get_db_connection() as conn:
        return [dict(r) for r in conn.execute('SELECT * FROM google_calendar_source_reviews')]


def test_candidate_provider_baseline_current_and_local_are_distinct(stack):
    service,transport,detail=ready(stack)
    first=review(service,detail['id'])
    assert first['baselineKnown'] and first['changes']==[] and not first['sourceChanged']
    assert first['candidate']['draft']['title']=='Local title'
    assert first['baseline']['title']=='Private title'
    raw=future();raw.update(summary='New provider title',description='New provider notes',start={'date':'2027-04-01'},end={'date':'2027-04-04'},
                           creator={'email':'never-return@example.invalid'},attendees=[{'email':'hidden@example.invalid'}])
    reload(service,transport,raw)
    changed=review(service,detail['id'])
    assert changed['baseline']==first['baseline']
    assert changed['baselineRevision']==first['currentRevision']
    assert changed['sourceChanged'] and changed['currentSource']['title']=='New provider title'
    fields={r['field']:r for r in changed['changes']}
    assert fields['title']=={'field':'title','before':'Private title','after':'New provider title'}
    assert fields['startDate']['before']=='2027-02-01' and fields['startDate']['after']=='2027-04-01'
    assert changed['candidate']['draft']==first['candidate']['draft']
    assert changed['candidate']['dailyRate']=='17'
    for secret in ('never-return','hidden@example','event_id','occurrence_key','account_key','confirmation_fingerprint','access_token'):
        assert secret not in json.dumps(changed)
    assert changed['version']!=first['version']
    # GC6 explicitly marks source seen; it does not adopt source fields into local edits.
    current=detail_now(service,detail['id'])
    service.mutate_candidate(101,'stable-user',detail['id'],body(current,dailyRate='17',reviewSource=True))
    accepted=review(service,detail['id'])
    assert accepted['baseline']==changed['currentSource'] and accepted['changes']==[]
    assert accepted['candidate']['draft']['title']=='Local title'


def test_confirmation_retains_provider_baseline_not_local_tour_and_never_overwrites(stack):
    service,transport,detail=ready(stack)
    before=review(service,detail['id'])
    data=confirm_body(detail);created=confirm(service,detail,data)
    tour=get_entry(101,created['entryId'])
    linked=review(service,detail['id'])
    assert linked['baseline']==before['currentSource']
    assert linked['baseline']['title']!='Local title'
    assert linked['confirmationRevision']==before['currentRevision']
    assert linked['tourGroupId']==created['groupId'] and linked['linkedTourEligible']
    assert linked['candidate'] is None and linked['localTours'][0]['income']==17
    raw=future();raw.update(summary='Google changed',description='Do not overwrite',location='New city')
    reload(service,transport,raw)
    changed=review(service,detail['id'])
    assert changed['baseline']==before['baseline'] and changed['sourceChanged']
    assert get_entry(101,created['entryId'])==tour
    assert confirm(service,detail,data)==created
    reload(service,transport,{'id':'event','status':'cancelled'})
    removed=review(service,detail['id'])
    assert removed['sourceRemoved'] and removed['state']=='source_removed'
    assert removed['currentSource'] is None and removed['baseline']==before['baseline']
    assert removed['currentRevision'].startswith('cancelled:')
    assert get_entry(101,created['entryId'])==tour
    assert confirm(service,detail,data)==created


def test_cancelled_candidate_loses_private_content_and_cannot_confirm(stack):
    service,transport,detail=ready(stack)
    reload(service,transport,{'id':'event','status':'cancelled'})
    removed=review(service,detail['id'])
    assert removed['sourceRemoved'] and removed['candidate'] is None
    assert removed['baseline'] is None and removed['currentSource'] is None
    assert 'Private' not in json.dumps(content_rows()) and 'Local notes' not in json.dumps(content_rows())
    with pytest.raises(GoogleCalendarCandidateStale):confirm(service,detail,confirm_body(detail))
    reload(service,transport,future())
    assert service.candidates(101,'stable-user',generation())['candidates'][0]['state']=='source_removed'


def test_identical_publication_is_harmless_and_recurring_move_keeps_identity(stack):
    raw=future(recurringEventId='series',originalStartTime={'date':'2027-01-01'})
    service,transport,detail=ready(stack,raw)
    original=review(service,detail['id'])
    # Same generation tests stable evidence; public load deliberately advances generation.
    from services.google_calendar_connection_service import normalize_google_event, google_loading_window
    normalized=normalize_google_event(raw,*google_loading_window(service._clock()))
    for _ in range(2):
        db.run_write_with_retry(lambda conn:q.publish_loaded_event(conn,101,'stable-user',generation(),'cal',normalized))
    assert review(service,detail['id'])==original
    raw.update(start={'date':'2027-05-01'},end={'date':'2027-05-02'})
    reload(service,transport,raw)
    moved=review(service,detail['id'])
    assert moved['id']==original['id'] and moved['currentSource']['startDate']=='2027-05-01'
    assert moved['candidate']['draft']['startDate']=='2027-02-01'
    with db.get_db_connection() as conn:
        assert conn.execute('SELECT count(*) FROM google_calendar_sources').fetchone()[0]==1
        assert conn.execute('SELECT count(*) FROM google_calendar_source_reviews').fetchone()[0]==1


@pytest.mark.parametrize('kind',['ignored','tour_deleted'])
def test_suppression_survives_changes_reload_and_has_no_review_content(stack,kind):
    service,transport,detail=ready(stack)
    if kind=='ignored':
        service.mutate_candidate(101,'stable-user',detail['id'],{'generation':generation(),'version':detail['version']},ignore=True)
    else:
        result=confirm(service,detail,confirm_body(detail));assert delete_tour(101,int(result['entryId']))
    assert content_rows()==[]
    raw=future();raw['summary']='Changed suppressed event'
    reload(service,transport,raw)
    reload(service,transport,{'id':'event','status':'cancelled'})
    reload(service,transport,raw)
    assert content_rows()==[]
    assert service.candidates(101,'stable-user',generation())['candidates']==[]
    with pytest.raises(GoogleCalendarCandidateStale):review(service,detail['id'])
    with pytest.raises(GoogleCalendarCandidateStale):confirm(service,detail,confirm_body(detail))
    with db.get_db_connection() as conn:assert conn.execute('SELECT count(*) FROM tours').fetchone()[0]==0


def test_legacy_baseline_is_explicitly_unknown_not_reconstructed_from_tour(stack):
    service,transport,detail=ready(stack)
    result=confirm(service,detail,confirm_body(detail))
    db.run_write_with_retry(lambda conn:conn.execute('DELETE FROM google_calendar_source_reviews'))
    legacy=review(service,detail['id'])
    assert not legacy['baselineKnown'] and legacy['baseline'] is None and legacy['changes'] is None
    assert legacy['baselineRevision']==legacy['confirmationRevision']
    raw=future();raw['summary']='Latest provider'
    reload(service,transport,raw)
    refreshed=review(service,detail['id'])
    assert not refreshed['baselineKnown'] and refreshed['changes'] is None
    assert refreshed['currentSource']['title']=='Latest provider'
    assert get_entry(101,result['entryId'])['title']=='Local title'


def test_legacy_changed_candidate_has_current_source_but_unknown_diff(stack):
    service,transport,detail=ready(stack)
    db.run_write_with_retry(lambda conn:conn.execute('DELETE FROM google_calendar_source_reviews'))
    raw=future();raw['summary']='Version two';reload(service,transport,raw)
    raw['summary']='Version three';reload(service,transport,raw)
    result=review(service,detail['id'])
    assert result['baselineKnown'] and result['baseline']['title']=='Private title'
    # Simulate a pre-GC9 candidate whose previous reviewed snapshot is already gone.
    db.run_write_with_retry(lambda conn:conn.execute('DELETE FROM google_calendar_source_reviews'))
    legacy=review(service,detail['id'])
    assert not legacy['baselineKnown'] and legacy['changes'] is None
    assert legacy['currentSource']['title']=='Version three' and legacy['sourceChanged']
    raw['summary']='Version four';reload(service,transport,raw)
    assert not review(service,detail['id'])['baselineKnown']


def test_owner_generation_and_default_off_guards_are_read_only(stack):
    service,_,detail=ready(stack)
    before=content_rows()
    for kwargs in ({'owner':202},{'account':'foreign'},{'gen':generation()-1}):
        with pytest.raises(GoogleCalendarCandidateStale):review(service,detail['id'],**kwargs)
    settings=service._settings;service._settings=replace(settings,enabled=False)
    with pytest.raises(GoogleCalendarConnectionError):review(service,detail['id'])
    service._settings=settings
    assert content_rows()==before


def test_disconnect_purges_snapshots_but_keeps_tour_receipt_and_source_link(stack):
    service,transport,detail=ready(stack)
    data=confirm_body(detail);created=confirm(service,detail,data)
    old_gen=generation()
    run(service.disconnect(101,'stable-user'))
    assert content_rows()==[]
    with pytest.raises(GoogleCalendarCandidateStale):review(service,detail['id'],gen=old_gen)
    assert confirm(service,detail,data)==created
    with db.get_db_connection() as conn:
        source=q.confirmation_source(conn,101,'stable-user',int(detail['id']))
        assert source['tour_group_id']==created['groupId'] and source['confirmation_revision']


@pytest.mark.parametrize('stage',['refresh','confirmation','candidate_review'])
def test_review_writes_rollback_with_existing_atomic_boundary(stack,monkeypatch,stage):
    service,transport,detail=ready(stack)
    before=content_rows()
    original=q.record_source_review
    def fail(*args,**kwargs):
        original(*args,**kwargs)
        raise RuntimeError('Synthetic crash after review write')
    with monkeypatch.context() as patch:
        patch.setattr(q,'record_source_review',fail)
        with pytest.raises(RuntimeError):
            if stage=='refresh':
                raw=future();raw['summary']='Changed';reload(service,transport,raw)
            elif stage=='confirmation':confirm(service,detail,confirm_body(detail))
            else:service.mutate_candidate(101,'stable-user',detail['id'],body(detail,dailyRate='17',reviewSource=True))
    assert content_rows()==before
    assert detail_now(service,detail['id'])['draft']==detail['draft']
    with db.get_db_connection() as conn:
        assert conn.execute('SELECT count(*) FROM tours').fetchone()[0]==0


def test_future_apply_allowlist_excludes_finance_identity_and_operator_fields(stack):
    service,_,detail=ready(stack)
    result=review(service,detail['id'])
    assert set(result['futureApplyFields'])=={'title','city','notes','startDate','endDate','startTime','endTime'}
    assert not set(result['futureApplyFields']) & {'income','dailyRate','payment','paymentStatus','status','company','source','tour_group_id','user_id'}
    assert not result['linkedTourEligible']


def test_review_evidence_changes_on_local_tour_edit_without_changing_provider_baseline(stack):
    from services.tour_service import edit_tour_note
    service,_,detail=ready(stack)
    result=confirm(service,detail,confirm_body(detail))
    before=review(service,detail['id'])
    assert edit_tour_note(101,int(result['entryId']),'Later local note')
    after=review(service,detail['id'])
    assert after['baseline']==before['baseline'] and after['currentSource']==before['currentSource']
    assert after['version']!=before['version']
    assert after['localTours'][0]['note']=='Later local note'


@pytest.mark.parametrize('race',['generation','disconnect'])
def test_stale_generation_or_disconnect_rejects_snapshot_writes(stack,race):
    from services.google_calendar_connection_service import normalize_google_event, google_loading_window
    service,_,detail=ready(stack)
    previous_gen=generation()
    value=normalize_google_event(future(),*google_loading_window(service._clock()))
    if race=='disconnect':run(service.disconnect(101,'stable-user'))
    else:db.run_write_with_retry(lambda conn:q.advance_work_generation(conn,101,'stable-user',previous_gen))
    before=content_rows()
    with pytest.raises(q.GoogleCalendarStorageError):
        db.run_write_with_retry(lambda conn:q.publish_loaded_event(conn,101,'stable-user',previous_gen,'cal',value))
    assert content_rows()==before


def test_disconnect_rollback_restores_review_content_and_credentials(stack,monkeypatch):
    service,_,detail=ready(stack)
    before=content_rows();current_gen=generation()
    original=q._purge_content
    def fail(*args):
        original(*args)
        raise RuntimeError('Synthetic crash after purge')
    monkeypatch.setattr(q,'_purge_content',fail)
    with pytest.raises(RuntimeError):
        db.run_write_with_retry(lambda conn:q.disconnect(conn,101,'stable-user',current_gen))
    assert content_rows()==before
    assert review(service,detail['id'])['baselineKnown']


def test_reconnect_retains_suppression_and_reports_lost_baseline_explicitly(stack):
    from test_google_calendar_connection_service import queue_connection, start
    service,transport,detail=ready(stack)
    data=confirm_body(detail);created=confirm(service,detail,data)
    run(service.disconnect(101,'stable-user'))
    queue_connection(transport);run(service.callback(start(service),code='synthetic-reconnect'))
    # Fake provider listing is not needed: select an already known calendar in the isolated DB.
    db.run_write_with_retry(lambda conn:q.upsert_calendar(conn,101,'stable-user',generation(),'cal',selected=True,timezone_name='Asia/Tashkent'))
    raw=future();raw['summary']='After reconnect'
    reload(service,transport,raw)
    result=review(service,detail['id'])
    assert result['currentSource']['title']=='After reconnect'
    assert not result['baselineKnown'] and result['changes'] is None
    assert confirm(service,detail,data)==created
    assert service.candidates(101,'stable-user',generation())['candidates']==[]
    assert get_entry(101,created['entryId'])['title']=='Local title'


def test_unknown_baseline_does_not_reappear_on_identical_refresh(stack):
    service,transport,detail=ready(stack)
    result=confirm(service,detail,confirm_body(detail))
    db.run_write_with_retry(lambda conn:conn.execute('DELETE FROM google_calendar_source_reviews'))
    reload(service,transport,future())
    assert not review(service,detail['id'])['baselineKnown']
    assert get_entry(101,result['entryId'])['title']=='Local title'


def test_linked_source_baseline_cannot_be_accepted_without_future_apply(stack):
    service,_,detail=ready(stack)
    confirm(service,detail,confirm_body(detail));before=content_rows()
    with db.get_db_connection() as conn:
        source=dict(q.confirmation_source(conn,101,'stable-user',int(detail['id'])))
    with pytest.raises(q.GoogleCalendarStorageError):
        db.run_write_with_retry(lambda conn:q.record_source_review(conn,101,'stable-user',generation(),'cal',source['occurrence_key'],{},accept_baseline=True))
    assert content_rows()==before


# GC9d2a discovery: one bounded source query, never per-item review/provider calls.
def discovery_seed(stack, count=5):
    from test_google_calendar_candidates import batch_seed
    service,transport,drafts=batch_seed(stack,count)
    for index,detail in enumerate(drafts):
        # Move personal dates apart so confirmation has no intra-fixture conflicts.
        fresh=service.mutate_candidate(101,'stable-user',detail['id'],body(detail,dailyRate='0',
            draft=dict(detail['draft'],title=f'Tour {index}',startDate=f'2027-03-{index+1:02}',endDate=f'2027-03-{index+1:02}')))
        confirm(service,fresh,confirm_body(fresh))
    return service,transport,drafts


def discovery(service, **kwargs):
    return service.linked_sources(101,'stable-user',generation(),**kwargs)


def test_discovery_bounded_deterministic_pages_and_minimal_titles(stack,monkeypatch):
    service,transport,drafts=discovery_seed(stack)
    original=q.read_linked_source_page;reads=[]
    def page_read(conn,owner,account,after,limit):
        rows=original(conn,owner,account,after,limit);reads.append((after,limit,len(rows)));return rows
    monkeypatch.setattr(q,'read_linked_source_page',page_read)
    monkeypatch.setattr(service,'source_change_review',lambda *a,**k:pytest.fail('Per-item scan'))
    first=discovery(service,page_size=2)
    assert [x['title'] for x in first['items']]==['Tour 0','Tour 1']
    assert first['items']==discovery(service,page_size=2)['items']
    second=discovery(service,page_size=2,cursor=first['nextCursor'])
    third=discovery(service,page_size=2,cursor=second['nextCursor'])
    assert third['nextCursor'] is None
    ids=[x['id'] for p in (first,second,third) for x in p['items']]
    assert ids==[d['id'] for d in drafts] and len(set(ids))==5
    assert all(n<=limit+1 for _,limit,n in reads)
    assert len(reads)==4
    assert set(first['items'][0])=={'id','title','state','baselineKnown','hasDifferences','sourceRemoved'}
    assert first['items'][0]['state']=='unchanged'
    assert discovery(service,page_size=50)['nextCursor'] is None


@pytest.mark.parametrize('size',[0,51,True,'2',None,-1])
def test_discovery_rejects_invalid_size(stack,size):
    service,_,_=discovery_seed(stack,1)
    with pytest.raises(ValueError):discovery(service,page_size=size)


@pytest.mark.parametrize('change',['owner','account','generation','page_size','tampered','refresh'])
def test_discovery_cursor_is_owner_account_and_lifecycle_bound(stack,change):
    service,_,_=discovery_seed(stack,3)
    cursor=discovery(service,page_size=1)['nextCursor']
    if change=='generation':db.run_write_with_retry(lambda conn:q.advance_work_generation(conn,101,'stable-user',generation()))
    if change=='tampered':cursor=cursor[:-4]+'AAAA'
    if change=='refresh':
        # Credential publication with different ciphertext invalidates even same-generation cursors.
        snapshot=service._snapshot(101,'stable-user')
        payload=service._cipher.decrypt(snapshot.ciphertext,service._context(101,'stable-user'),key_version=snapshot.key_version)
        encrypted=service._cipher.encrypt(payload,service._context(101,'stable-user'))
        db.run_write_with_retry(lambda conn:q.store_credentials(conn,101,'stable-user',generation(),encrypted.ciphertext,encrypted.key_version,snapshot.grant_epoch))
    with pytest.raises(GoogleCalendarCandidateStale):
        service.linked_sources(202 if change=='owner' else 101,'foreign' if change=='account' else 'stable-user',generation(),
            page_size=2 if change=='page_size' else 1,cursor=cursor)


def test_discovery_changed_removed_unknown_and_unchanged_states(stack):
    service,transport,drafts=discovery_seed(stack,4)
    from test_google_calendar_loading import future
    changed=future('batch-0');changed['summary']='Changed provider'
    transport.results.append(page(changed,{'id':'batch-1','status':'cancelled'},future('batch-2'),future('batch-3')))
    run(service.load_events(101,'stable-user',generation()))
    db.run_write_with_retry(lambda conn:conn.execute('UPDATE google_calendar_source_reviews SET baseline_snapshot=NULL WHERE occurrence_key=(SELECT occurrence_key FROM google_calendar_sources WHERE rowid=?)',(int(drafts[2]['id']),)))
    items=discovery(service)['items']
    assert [r['state'] for r in items]==['changed','source_removed','baseline_unknown','unchanged']
    assert items[0]['hasDifferences'] is True and items[3]['hasDifferences'] is False
    assert items[2]['hasDifferences'] is None and not items[2]['baselineKnown']
    assert items[1]['sourceRemoved'] and items[1]['hasDifferences'] is None
    for item in items:assert review(service,item['id'])['id']==item['id']


def test_discovery_excludes_missing_deleted_protected_and_nonlinked_sources(stack):
    service,_,drafts=discovery_seed(stack,4)
    with db.get_db_connection() as conn:
        groups=[q.confirmation_source(conn,101,'stable-user',int(d['id']))['tour_group_id'] for d in drafts]
    # Missing target via synthetic corruption; normal delete would leave tombstone.
    db.run_write_with_retry(lambda conn:conn.execute('DELETE FROM tours WHERE tour_group_id=?',(groups[0],)))
    row=review(service,drafts[1]['id'])['localTours'][0]
    delete_tour(101,row['id'])
    from database.queries import update_tour_extended_by_group
    update_tour_extended_by_group(101,groups[2],source='guide_operator')
    db.run_write_with_retry(lambda conn:conn.execute("UPDATE google_calendar_sources SET disposition='ignored',tour_group_id=NULL,confirmation_fingerprint=NULL,confirmation_revision=NULL WHERE rowid=?",(int(drafts[3]['id']),)))
    assert discovery(service)['items']==[]


def test_discovery_multirow_multiday_group_is_one_entry_and_does_not_write(stack):
    service,_,detail=ready(stack);confirm(service,detail,confirm_body(detail))
    linked=review(service,detail['id']);group=linked['tourGroupId']
    from database.queries import create_tour
    create_tour(101,'Extra','City','2027-04-01','2027-04-03','confirmed',tour_group_id=group)
    def snapshot():
        with db.get_db_connection() as conn:
            return {table:[tuple(r) for r in conn.execute('SELECT * FROM '+table)] for table in
                    ('tours','google_calendar_sources','google_calendar_source_reviews','google_calendar_candidates','google_calendar_apply_commands')}
    before=snapshot()
    def retained_state():
        with db.get_db_connection() as conn:
            return {table:[tuple(r) for r in conn.execute('SELECT * FROM '+table+' ORDER BY rowid')]
                    for table in ('tours','google_calendar_sources','google_calendar_candidates','google_calendar_apply_commands')}
    retained=retained_state()
    assert len(discovery(service)['items'])==1
    assert snapshot()==before and retained_state()==retained


@pytest.mark.parametrize('change',['disconnect','fence','off'])
def test_discovery_readiness_and_flag_guards(stack,change):
    service,_,_=discovery_seed(stack,2);gen=generation()
    if change=='disconnect':run(service.disconnect(101,'stable-user'))
    if change=='fence':db.run_write_with_retry(lambda conn:q.begin_grant_revocation(conn,q.google_grant_key('stable-user'),b'x'*32,100))
    if change=='off':service._settings=replace(service._settings,enabled=False)
    with pytest.raises((GoogleCalendarConnectionError,q.GoogleGrantFenceError)):
        service.linked_sources(101,'stable-user',gen)


@pytest.mark.parametrize('cursor',[False,0,'','x'*2049,'not-a-cursor'])
def test_discovery_invalid_cursor_fails_closed(stack,cursor):
    service,_,_=discovery_seed(stack,1)
    with pytest.raises((ValueError,GoogleCalendarCandidateStale)):discovery(service,cursor=cursor)


def test_discovery_cursor_does_not_claim_snapshot_consistency(stack):
    service,_,drafts=discovery_seed(stack,3)
    first=discovery(service,page_size=1)
    upcoming=review(service,drafts[1]['id'])['localTours'][0]
    delete_tour(101,upcoming['id'])
    # Same generation, current membership: a deleted upcoming link disappears.
    second=discovery(service,page_size=1,cursor=first['nextCursor'])
    assert [r['id'] for r in second['items']]==[drafts[2]['id']]
    assert second['nextCursor'] is None


def test_discovery_readable_title_falls_back_and_account_isolation(stack):
    service,_,drafts=discovery_seed(stack,2)
    db.run_write_with_retry(lambda conn:conn.execute("UPDATE tours SET title=' ',company='Readable company'"))
    assert discovery(service)['items'][0]['title']=='Readable company'
    db.run_write_with_retry(lambda conn:conn.execute("UPDATE tours SET company=''"))
    assert discovery(service)['items'][0]['title']=='Тур'
    with pytest.raises(GoogleCalendarCandidateStale):
        service.linked_sources(101,'foreign',generation())
