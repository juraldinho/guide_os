import uuid
import sqlite3
from dataclasses import replace

import pytest
from database import db, queries
from services import tour_service

from services.tour_service import (
    save_tour,
    delete_tour,
    get_tour,
    edit_tour_company,
    edit_tour_city,
    edit_tour_income,
    edit_tour_status,
    edit_tour_payment_status,
    get_conflicting_dates,
    TourEntryDraft,
    check_entry_conflicts,
    create_tour_entry,
    create_day_off_entry,
    copy_tour_entry,
    update_day_locations,
    SOURCE_MINI_APP,
)
from database.queries import get_tours_for_date

TEST_USER = 999999


def random_company():
    return f"test_{uuid.uuid4().hex[:6]}"


def test_save_and_get_tour():

    save_tour(
        user_id=TEST_USER,
        company=random_company(),
        city="Самарканд",
        date_text="2026-06-10",
        status="reserved",
        income=100
    )

    conflicts = get_conflicting_dates(TEST_USER, "2026-06-10")

    assert "2026-06-10" in conflicts


def test_edit_functions():

    save_tour(
        user_id=TEST_USER,
        company="Test",
        city="Самарканд",
        date_text="2026-06-12",
        status="reserved",
        income=100
    )

    conflicts = get_conflicting_dates(TEST_USER, "2026-06-12")

    assert len(conflicts) > 0


def test_conflict_detection():

    save_tour(
        user_id=TEST_USER,
        company="CompanyA",
        city="Самарканд",
        date_text="2026-07-01",
        status="reserved",
        income=50
    )

    conflicts = get_conflicting_dates(TEST_USER, "2026-07-01")

    assert "2026-07-01" in conflicts


def test_delete_multi_date_group():
    save_tour(
        user_id=TEST_USER,
        company=random_company(),
        city="Бухара",
        date_text="2026-08-01, 2026-08-03",
        status="reserved",
    )

    assert "2026-08-01" in get_conflicting_dates(TEST_USER, "2026-08-01")
    assert "2026-08-03" in get_conflicting_dates(TEST_USER, "2026-08-03")

    rows = get_tours_for_date(TEST_USER, "2026-08-01")
    tour_id = rows[0]["id"]

    deleted = delete_tour(TEST_USER, tour_id)
    assert deleted is True

    assert "2026-08-01" not in get_conflicting_dates(TEST_USER, "2026-08-01")
    assert "2026-08-03" not in get_conflicting_dates(TEST_USER, "2026-08-03")


def test_conflict_check_excludes_tour_id():
    save_tour(
        user_id=TEST_USER,
        company=random_company(),
        city="Ташкент",
        date_text="2026-09-15",
        status="reserved",
    )

    rows = get_tours_for_date(TEST_USER, "2026-09-15")
    tour_id = rows[0]["id"]

    assert "2026-09-15" in get_conflicting_dates(TEST_USER, "2026-09-15")

    assert get_conflicting_dates(TEST_USER, "2026-09-15", exclude_tour_id=tour_id) == []


def test_conflict_excludes_own_group():
    save_tour(
        user_id=TEST_USER,
        company=random_company(),
        city="Самарканд",
        date_text="2026-11-05, 2026-11-07",
        status="reserved",
    )

    rows = get_tours_for_date(TEST_USER, "2026-11-05")
    tour_group_id = rows[0]["tour_group_id"]

    assert "2026-11-05" in get_conflicting_dates(TEST_USER, "2026-11-05")

    result = get_conflicting_dates(
        TEST_USER,
        "2026-11-05",
        exclude_tour_group_id=tour_group_id,
    )
    assert result == []


def test_edit_company_propagates_to_group():
    original_company = random_company()
    save_tour(
        user_id=TEST_USER,
        company=original_company,
        city="Самарканд",
        date_text="2026-10-01, 2026-10-03",
        status="reserved",
    )

    rows_day1 = get_tours_for_date(TEST_USER, "2026-10-01")
    tour_id = rows_day1[0]["id"]

    updated = edit_tour_company(TEST_USER, tour_id, "NewCompany")
    assert updated is True

    rows_day3 = get_tours_for_date(TEST_USER, "2026-10-03")
    assert rows_day3[0]["company"] == "NewCompany"


def test_check_entry_conflicts_timed_non_overlap_warns():
    user_id = 999001
    create_tour_entry(
        user_id,
        TourEntryDraft(
            title="Morning",
            company="Co",
            location="Самарканд",
            start_date="2026-12-01",
            end_date="2026-12-01",
            start_time="09:00",
            end_time="14:00",
            income=100,
            source=SOURCE_MINI_APP,
        ),
    )

    draft = TourEntryDraft(
        title="Evening",
        company="Co",
        location="Самарканд",
        start_date="2026-12-01",
        end_date="2026-12-01",
        start_time="18:00",
        end_time="21:00",
        income=80,
        source=SOURCE_MINI_APP,
    )
    result = check_entry_conflicts(user_id, draft)
    assert result is not None
    assert result.get("warn") is True
    assert result.get("block") is not True


def test_check_entry_conflicts_timed_overlap_blocks():
    user_id = 999002
    create_tour_entry(
        user_id,
        TourEntryDraft(
            title="Morning",
            company="Co",
            location="Самарканд",
            start_date="2026-12-02",
            end_date="2026-12-02",
            start_time="09:00",
            end_time="14:00",
            income=100,
            source=SOURCE_MINI_APP,
        ),
    )

    draft = TourEntryDraft(
        title="Overlap",
        company="Co",
        location="Самарканд",
        start_date="2026-12-02",
        end_date="2026-12-02",
        start_time="12:00",
        end_time="16:00",
        income=80,
        source=SOURCE_MINI_APP,
    )
    result = check_entry_conflicts(user_id, draft)
    assert result is not None
    assert result.get("block") is True


def test_check_entry_conflicts_legacy_full_day_blocks_timed():
    user_id = 999003
    save_tour(
        user_id=user_id,
        company=random_company(),
        city="Самарканд",
        date_text="2026-12-03",
        status="reserved",
        income=100,
    )

    draft = TourEntryDraft(
        title="Timed",
        company="Co",
        location="Самарканд",
        start_date="2026-12-03",
        end_date="2026-12-03",
        start_time="12:00",
        end_time="16:00",
        income=80,
        source=SOURCE_MINI_APP,
    )
    result = check_entry_conflicts(user_id, draft)
    assert result is not None
    assert result.get("block") is True


def test_check_entry_conflicts_day_off_blocks():
    user_id = 999004
    create_day_off_entry(user_id, "2026-12-04", "2026-12-04")

    draft = TourEntryDraft(
        title="Tour",
        company="Co",
        location="Самарканд",
        start_date="2026-12-04",
        end_date="2026-12-04",
        income=50,
        source=SOURCE_MINI_APP,
    )
    result = check_entry_conflicts(user_id, draft)
    assert result is not None
    assert result.get("block") is True


def test_copy_tour_entry_and_day_locations():
    user_id = 999005
    created = create_tour_entry(
        user_id,
        TourEntryDraft(
            title="Route",
            company="Co",
            location="Ташкент",
            start_date="2026-12-10",
            end_date="2026-12-12",
            income=90,
            source=SOURCE_MINI_APP,
        ),
    )

    updated = update_day_locations(
        user_id,
        created["id"],
        {
            "2026-12-10": "Ташкент",
            "2026-12-11": "Самарканд",
            "2026-12-12": "Бухара",
        },
    )
    assert updated is not None
    assert updated["day_locations"]["2026-12-11"] == "Самарканд"

    copied = copy_tour_entry(user_id, created["id"], "2026-12-20", "2026-12-20")
    assert copied is not None
    assert copied["start_date"] == "2026-12-20"
    assert copied["title"] == "Route"


# GC9b0: caller-owned update/conflict transactions, no Google apply or HTTP changes.


def update_draft():
    return TourEntryDraft(title='Updated',company='Co',location='Samarkand',
        start_date='2027-02-01',end_date='2027-02-01',
        start_time='09:00',end_time='10:00',income=37,note='Original note')


def seed_update_tour(*,group=None,day='2027-02-01',owner=TEST_USER,source=SOURCE_MINI_APP):
    return queries.create_tour(owner,'Co','Samarkand',day,day,'confirmed',income=37,
        title='Original',note='Original note',start_time='09:00',end_time='10:00',
        tour_group_id=group,source=source)


def forbid_new_connections(monkeypatch):
    def forbidden(*args,**kwargs):
        raise AssertionError('Opened another connection or entered retry wrapper')
    monkeypatch.setattr(queries,'get_connection',forbidden)
    monkeypatch.setattr(queries,'ensure_db_ready',forbidden)
    monkeypatch.setattr(queries,'run_write_with_retry',forbidden)


@pytest.mark.parametrize('grouped',[False,True])
def test_update_legacy_retry_and_null_omission(grouped,monkeypatch):
    group=str(uuid.uuid4()) if grouped else None
    identifier=seed_update_tour(group=group)
    other=seed_update_tour(group=group,day='2027-02-02') if grouped else None
    original=queries.run_write_with_retry
    calls=[]
    def retry(operation):
        calls.append(operation)
        return original(operation)
    monkeypatch.setattr(queries,'run_write_with_retry',retry)
    draft=replace(update_draft(),start_time=None,end_time=None,note='   ',title='  Trimmed  ',location='  Khiva  ')
    result=tour_service.update_tour_entry(TEST_USER,str(identifier),draft)
    assert len(calls)==1
    assert result['title']=='Trimmed' and result['location']=='Khiva'
    for row_id in [identifier]+([other] if other else []):
        row=queries.get_tour_by_id(TEST_USER,row_id)
        assert row['start_time']=='09:00' and row['end_time']=='10:00' and row['note']=='Original note'
        assert row['title']=='Trimmed'


@pytest.mark.parametrize('grouped',[False,True])
@pytest.mark.parametrize('commit',[False,True])
def test_caller_owned_update_does_not_commit_close_or_open_connections(monkeypatch,grouped,commit):
    group=str(uuid.uuid4()) if grouped else None
    identifier=seed_update_tour(group=group)
    if grouped:seed_update_tour(group=group,day='2027-02-02')
    with db.get_db_connection() as observer, db.get_db_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        with monkeypatch.context() as patch:
            forbid_new_connections(patch)
            updated=tour_service.update_tour_entry(TEST_USER,str(identifier),update_draft(),conn=conn)
            assert updated['title']=='Updated' and conn.in_transaction
            assert tour_service.get_entry(TEST_USER,str(identifier),conn=conn)['title']=='Updated'
            assert observer.execute('SELECT title FROM tours WHERE id=?',(identifier,)).fetchone()[0]=='Original'
            if commit:conn.commit()
            else:conn.rollback()
        rows=observer.execute('SELECT title,start_date,end_date FROM tours ORDER BY id').fetchall()
        assert all(r['title']==('Updated' if commit else 'Original') for r in rows)
        if grouped and commit:assert all(r['start_date']==r['end_date']=='2027-02-01' for r in rows)


def test_caller_owned_update_failure_leaves_rollback_to_caller(monkeypatch):
    group=str(uuid.uuid4());identifier=seed_update_tour(group=group)
    seed_update_tour(group=group,day='2027-02-02')
    with db.get_db_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        original=tour_service.update_tour_extended_by_group
        def fail_after_write(*args,**kwargs):
            assert original(*args,**kwargs)
            raise RuntimeError('Injected failure after update')
        with monkeypatch.context() as patch:
            forbid_new_connections(patch)
            patch.setattr(tour_service,'update_tour_extended_by_group',fail_after_write)
            with pytest.raises(RuntimeError):tour_service.update_tour_entry(TEST_USER,str(identifier),update_draft(),conn=conn)
            assert conn.in_transaction
            assert conn.execute('SELECT count(*) FROM tours WHERE title=?',('Updated',)).fetchone()[0]==2
            conn.rollback()
        assert queries.get_tour_by_id(TEST_USER,identifier)['title']=='Original'


@pytest.mark.parametrize('caller_owned',[False,True])
@pytest.mark.parametrize('grouped',[False,True])
def test_explicit_clear_fields_and_legacy_none_are_distinct(caller_owned,grouped):
    group=str(uuid.uuid4()) if grouped else None
    identifier=seed_update_tour(group=group)
    if grouped:seed_update_tour(group=group,day='2027-02-02')
    with db.get_db_connection() as conn:
        if caller_owned:conn.execute('BEGIN IMMEDIATE')
        options={'conn':conn} if caller_owned else {}
        update=queries.update_tour_extended_by_group if grouped else queries.update_tour_extended
        key=group if grouped else identifier
        assert not update(TEST_USER,key,note=None,start_time=None,end_time=None,**options)
        assert update(TEST_USER,key,clear_fields={'note','start_time','end_time'},**options)
        rows=conn.execute('SELECT note,start_time,end_time FROM tours').fetchall()
        assert all(tuple(r)==(None,None,None) for r in rows)
        if caller_owned:
            assert conn.in_transaction
            conn.commit()


@pytest.mark.parametrize('grouped',[False,True])
def test_service_clear_fields_normalizes_note_and_clears_paired_times(grouped):
    identifier=seed_update_tour(group=str(uuid.uuid4()) if grouped else None)
    with db.get_db_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        result=tour_service.update_tour_entry(TEST_USER,str(identifier),
            replace(update_draft(),note='   ',start_time=None,end_time=None),conn=conn,
            clear_fields=('note','start_time','end_time'))
        assert result['note'] is result['start_time'] is result['end_time'] is None
        conn.commit()
    row=queries.get_tour_by_id(TEST_USER,identifier)
    assert row['note'] is row['start_time'] is row['end_time'] is None


@pytest.mark.parametrize('cleared',[('income',),('title',),('start_time',),('end_time',),'note',None])
def test_clear_fields_rejects_unsupported_or_unpaired_values(cleared):
    identifier=seed_update_tour()
    with db.get_db_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        with pytest.raises(ValueError):queries.update_tour_extended(TEST_USER,identifier,conn=conn,clear_fields=cleared)
        assert conn.in_transaction and queries.get_tour_by_id(TEST_USER,identifier,conn=conn)['note']=='Original note'
        conn.rollback()


def test_clear_and_supplied_value_is_rejected_without_writes():
    identifier=seed_update_tour()
    with pytest.raises(ValueError):
        tour_service.update_tour_entry(TEST_USER,str(identifier),update_draft(),clear_fields=('note',))
    assert queries.get_tour_by_id(TEST_USER,identifier)['title']=='Original'


def test_update_requires_active_caller_transaction():
    identifier=seed_update_tour()
    with db.get_db_connection() as conn:
        for operation in [lambda:tour_service.update_tour_entry(TEST_USER,str(identifier),update_draft(),conn=conn),
                          lambda:queries.update_tour_extended(TEST_USER,identifier,title='Change',conn=conn)]:
            with pytest.raises(ValueError,match='Caller transaction'):operation()
        assert conn.execute('SELECT title FROM tours').fetchone()[0]=='Original'
        assert not conn.in_transaction


def test_conflict_exclusion_resolves_uncommitted_group_and_range_in_same_snapshot(monkeypatch):
    identifier=seed_update_tour()
    with db.get_db_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        group=str(uuid.uuid4())
        conn.execute('UPDATE tours SET tour_group_id=? WHERE id=?',(group,identifier))
        sibling=queries.create_tour(TEST_USER,'Sibling','City','2027-02-01','2027-02-01','confirmed',
            start_time='09:00',end_time='10:00',tour_group_id=group,conn=conn)
        with monkeypatch.context() as patch:
            forbid_new_connections(patch)
            # Excluding a noncanonical row still excludes its whole, newly assigned group.
            assert check_entry_conflicts(TEST_USER,update_draft(),exclude_id=str(sibling),conn=conn) is None
            assert check_entry_conflicts(TEST_USER,update_draft(),exclude_id=str(identifier),conn=conn) is None
            assert check_entry_conflicts(TEST_USER,update_draft(),conn=conn)['block']
        conn.rollback()


@pytest.mark.parametrize('kind',['warning','overlap','day_off'])
def test_conflicts_see_uncommitted_updates_and_preserve_classification(monkeypatch,kind):
    identifier=seed_update_tour()
    with db.get_db_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        queries.update_tour_extended(TEST_USER,identifier,start_time='12:00',end_time='13:00',conn=conn)
        if kind=='day_off':conn.execute("UPDATE tours SET entry_type='day_off' WHERE id=?",(identifier,))
        draft=replace(update_draft(),start_time='12:30' if kind=='overlap' else '09:00',end_time='13:30' if kind=='overlap' else '10:00')
        with monkeypatch.context() as patch:
            forbid_new_connections(patch)
            result=check_entry_conflicts(TEST_USER,draft,conn=conn)
            assert result.get('warn') if kind=='warning' else result.get('block')
            if kind=='day_off':assert 'выходной' in result['reason']
        conn.rollback()


@pytest.mark.parametrize('caller_owned',[False,True])
def test_owner_isolation_and_operator_update_protection(caller_owned,monkeypatch):
    personal=seed_update_tour(group='personal-group')
    operator=seed_update_tour(group='operator-group',source='guide_operator')
    with db.get_db_connection() as conn:
        if caller_owned:conn.execute('BEGIN IMMEDIATE')
        options={'conn':conn} if caller_owned else {}
        assert tour_service.update_tour_entry(TEST_USER+1,str(personal),update_draft(),**options) is None
        assert not queries.update_tour_extended_by_group(TEST_USER+1,'personal-group',title='Foreign',**options)
        assert tour_service.update_tour_entry(TEST_USER,str(operator),update_draft(),**options) is None
        with pytest.raises(sqlite3.IntegrityError):
            queries.update_tour_extended(TEST_USER,operator,title='Forbidden',**options)
        if caller_owned:
            assert conn.in_transaction
            conn.rollback()
    assert queries.get_tour_by_id(TEST_USER,personal)['title']=='Original'
    assert queries.get_tour_by_id(TEST_USER,operator)['title']=='Original'


@pytest.mark.parametrize('caller_owned',[False,True])
@pytest.mark.parametrize('invalid',['time_pair','reversed_time','reversed_dates'])
def test_update_validation_unchanged_and_leaves_transaction_open(caller_owned,invalid):
    identifier=seed_update_tour()
    draft=replace(update_draft(),**({'end_time':None} if invalid=='time_pair' else
        {'end_time':'08:00'} if invalid=='reversed_time' else {'end_date':'2027-01-31'}))
    with db.get_db_connection() as conn:
        if caller_owned:conn.execute('BEGIN IMMEDIATE')
        with pytest.raises(ValueError):
            tour_service.update_tour_entry(TEST_USER,str(identifier),draft,**({'conn':conn} if caller_owned else {}))
        if caller_owned:assert conn.in_transaction
        assert conn.execute('SELECT title FROM tours').fetchone()[0]=='Original'
        if caller_owned:conn.rollback()


def test_operator_metadata_reads_use_supplied_connection(monkeypatch):
    identifier=seed_update_tour(group='operator-group',source='guide_operator')
    with db.get_db_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        with monkeypatch.context() as patch:
            forbid_new_connections(patch)
            result=check_entry_conflicts(TEST_USER,update_draft(),conn=conn)
            assert result['block'] and result['existing']['guide_operator_assignment_id']=='operator-group'
            assert tour_service.get_entry(TEST_USER,str(identifier),conn=conn)['guide_operator_assignment_id']=='operator-group'
        conn.rollback()


def test_malformed_operator_projection_does_not_close_caller_connection(monkeypatch):
    identifier=queries.create_tour(TEST_USER,'Operator','City','2027-02-01','2027-02-01','confirmed',
        source='guide_operator',tour_group_id='assignment:day',note='go_assignment:assignment')
    with db.get_db_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        with monkeypatch.context() as patch:
            forbid_new_connections(patch)
            with pytest.raises(ValueError,match='unlinked_explicit_day_projection'):
                check_entry_conflicts(TEST_USER,update_draft(),exclude_id=str(identifier),conn=conn)
            assert conn.in_transaction
            assert conn.execute('SELECT 1').fetchone()[0]==1
            conn.rollback()


def test_operator_metadata_observes_uncommitted_assignment_state(monkeypatch):
    from test_guide_operator_assignments import _seed_guide, _offer
    from services.guide_operator_assignment_service import receive_assignment_offer, accept_assignment
    guide=_seed_guide(TEST_USER)
    offer=_offer(guide)
    receive_assignment_offer(offer)
    accepted=accept_assignment(guide,offer.assignment_id,decision_event_id=str(uuid.uuid4()))
    with db.get_db_connection() as observer, db.get_db_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('UPDATE guide_operator_assignments SET active_version_unread=1 WHERE assignment_id=?',(offer.assignment_id,))
        with monkeypatch.context() as patch:
            forbid_new_connections(patch)
            draft=replace(update_draft(),start_date=offer.start_date,end_date=offer.end_date)
            conflict=check_entry_conflicts(TEST_USER,draft,conn=conn)
            assert conflict['block'] and conflict['existing']['guide_operator_version_unread']
            entry=tour_service.get_entry(TEST_USER,str(accepted.projection_tour_id),conn=conn)
            assert entry['guide_operator_version_unread']
            assert observer.execute('SELECT active_version_unread FROM guide_operator_assignments WHERE assignment_id=?',(offer.assignment_id,)).fetchone()[0]==0
        conn.rollback()


def test_foreign_exclusion_cannot_hide_an_owned_conflict():
    owned=seed_update_tour(group='shared-looking-group')
    foreign=seed_update_tour(group='shared-looking-group',owner=TEST_USER+1)
    with db.get_db_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        result=check_entry_conflicts(TEST_USER,update_draft(),exclude_id=str(foreign),conn=conn)
        assert result['block'] and result['existing']['id']==str(owned)
        conn.rollback()
