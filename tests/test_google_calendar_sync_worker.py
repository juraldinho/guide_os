"""GC10b1 worker checks using fake clocks/Google transport and isolated SQLite."""
import asyncio
from threading import Barrier

import pytest

from database import db, google_calendar_queries as q
from services.google_calendar_connection_service import GoogleCalendarConnectionService, GoogleCalendarSyncWorker
from services.google_calendar_crypto import CredentialPayload
from services.google_calendar_oauth_client import GoogleCalendarOAuthClient
from services.miniapp_api_settings import MiniAppApiSettings
from test_google_calendar_connection_service import stack
from test_google_calendar_loading import candidate, future, generation, page, select_seed
from test_google_calendar_oauth_provider import Response, config, token

ACCOUNT = 'stable-user'
MAIN = (101, ACCOUNT, 'cal')


def schedule(scope=MAIN):
    with db.get_db_connection() as c:
        row = c.execute(
            'SELECT * FROM google_calendar_schedule WHERE user_id=? AND account_key=? AND calendar_key=?', scope,
        ).fetchone()
        return dict(row) if row else None


def add_calendar(service, owner, account, calendar, *, credential=True, selected=True):
    now = service._clock()
    def add(c):
        existing = q.get_connection_state(c, owner, account)
        gen = existing['generation'] if existing else q.create_connection(c, owner, account)
        if not existing and credential:
            payload = CredentialPayload('opaque-access', 'opaque-refresh', now + 7200)
            encrypted = service._cipher.encrypt(payload, service._context(owner, account))
            q.store_credentials(c, owner, account, gen, encrypted.ciphertext, encrypted.key_version)
        q.upsert_calendar(c, owner, account, gen, calendar, selected=selected, timezone_name='Asia/Tashkent')
        return gen
    return db.run_write_with_retry(add)


def worker(service, *, allowlist=(), enabled=True, **kwargs):
    return GoogleCalendarSyncWorker(
        service, MiniAppApiSettings(enabled=enabled, allowlist=frozenset(allowlist)), **kwargs,
    )


def test_shared_manual_and_background_success_sets_exact_30_minute_boundary(stack):
    service, transport = select_seed(stack)
    async def scenario():
        clock = stack[4]
        sync_worker = worker(service)
        before = len(transport.calls)
        transport.results.append(page())  # Empty manual calendar is still a successful load.
        assert (await service.load_events(101, ACCOUNT, generation()))['status'] == 'loaded'
        assert schedule()['due_at'] == clock['now'] + 1800
        assert await sync_worker.run_cycle() == ()
        clock['now'] += 1799
        assert await sync_worker.run_cycle() == ()
        assert len(transport.calls) == before + 1
        clock['now'] += 1
        transport.results.append(page(nextSyncToken='checkpoint'))
        assert await sync_worker.run_cycle() == ('completed',)
        assert schedule()['due_at'] == clock['now'] + 1800
        assert await sync_worker.run_cycle() == ()
        assert len(transport.calls) == before + 2
        db.init_db()
        assert schedule()['due_at'] == clock['now'] + 1800

    asyncio.run(scenario())


@pytest.mark.parametrize(('outcome', 'delay'), [
    ('more_work', 15), ('busy', 30), ('stale', 60),
    ('reauthorization_required', 3600), ('recovery_required', 3600), ('provider_invalid', 1800),
])
def test_scheduling_non_success_delays_and_retries_only_at_due_boundary(stack, outcome, delay):
    service, _ = select_seed(stack)
    clock = stack[4]
    calls = []
    async def invoke(*args, **kwargs):
        calls.append((args, kwargs))
        return {'status': outcome}
    sync_worker = worker(service, synchronize=invoke)

    async def scenario():
        now = clock['now']
        assert await sync_worker.run_cycle() == (outcome,)
        assert schedule()['due_at'] == now + delay
        assert len(calls) == 1
        assert calls[0] == ((101, ACCOUNT, generation(), 'cal'), {'max_pages': 4})
        clock['now'] += delay - 1
        assert await sync_worker.run_cycle() == ()
        clock['now'] += 1
        assert await sync_worker.run_cycle() == (outcome,)
        assert len(calls) == 2
        with db.get_db_connection() as c:
            assert q._sync_checkpoint(c, MAIN) is None
    asyncio.run(scenario())


def test_transient_backoff_is_capped_and_success_resets_it(stack):
    service, _ = select_seed(stack)
    clock = stack[4]
    next_status = 'provider_unavailable'
    async def invoke(*args, **kwargs):
        return {'status': next_status}
    sync_worker = worker(service, synchronize=invoke)

    async def scenario():
        nonlocal next_status
        for index, delay in enumerate([60, 120, 240, 480, 960, 1800, 1800], start=1):
            assert await sync_worker.run_cycle() == ('provider_unavailable',)
            assert schedule()['due_at'] == clock['now'] + delay
            assert schedule()['failures'] == min(index, 6)
            clock['now'] += delay
        next_status = 'completed'
        assert await sync_worker.run_cycle() == ('completed',)
        assert schedule()['due_at'] == clock['now'] + 1800
        assert schedule()['failures'] == 0
    asyncio.run(scenario())


def test_fair_oldest_due_batches_progress_across_accounts(stack):
    service, _ = select_seed(stack, ('a', 'b', 'c'))
    add_calendar(service, 202, 'other-account', 'a')
    add_calendar(service, 202, 'other-account', 'b')
    calls = []
    async def invoke(owner, account, gen, calendar, *, max_pages):
        calls.append((owner, calendar))
        return {'status': 'more_work'}

    async def scenario():
        for _ in range(3):
            # Recreate worker to show that order does not depend on process memory.
            assert await worker(service, batch_size=2, synchronize=invoke).run_cycle() == ('more_work', 'more_work')
            stack[4]['now'] += 15
        assert calls == [(101, 'a'), (101, 'b'), (101, 'c'), (202, 'a'), (202, 'b'), (101, 'a')]
    asyncio.run(scenario())


def test_database_eligibility_filters_allowlist_selection_credentials_and_grant(stack):
    service, _ = select_seed(stack, ('cal', 'unselected'))
    add_calendar(service, 202, 'denied', 'calendar')
    add_calendar(service, 101, 'no-credential', 'calendar', credential=False)
    off_gen = add_calendar(service, 101, 'disconnected', 'calendar')
    add_calendar(service, 101, 'fenced', 'calendar')
    add_calendar(service, 101, 'mismatch', 'calendar')
    def block(c):
        q.disconnect(c, 101, 'disconnected', off_gen)
        q.begin_grant_revocation(c, q.google_grant_key('fenced'), b'f' * 32, 100)
        q.begin_grant_revocation(c, q.google_grant_key('mismatch'), b'm' * 32, 101)
        c.execute("UPDATE google_calendar_grant_fences SET phase='clear',operation_id=NULL WHERE grant_key=?",
                  (q.google_grant_key('mismatch'),))
    db.run_write_with_retry(block)
    calls = []
    async def invoke(owner, account, gen, calendar, *, max_pages):
        calls.append((owner, account, calendar))
        return {'status': 'completed'}
    assert asyncio.run(worker(service, allowlist={101}, synchronize=invoke).run_cycle()) == ('completed',)
    assert calls == [MAIN]
    with db.get_db_connection() as c:
        assert q.read_due_sync_tasks(c, now=stack[4]['now'], allowlist={101}, limit=8) == []


def test_unusable_envelopes_never_dispatch_and_expired_refreshable_credentials_can_sync(stack):
    service, transport = select_seed(stack)
    add_calendar(service, 101, 'broken', 'calendar')
    db.run_write_with_retry(lambda c: c.execute(
        "UPDATE google_calendar_credentials SET ciphertext=? WHERE account_key='broken'", (b'invalid',),
    ))
    stack[4]['now'] += 7200
    before = len(transport.calls)
    transport.results.extend([Response(token()), Response({'id': ACCOUNT}), page(nextSyncToken='new')])
    result = asyncio.run(worker(service).run_cycle())
    assert result == ('reauthorization_required', 'completed')
    assert len(transport.calls) == before + 3
    assert schedule((101, 'broken', 'calendar'))['due_at'] == stack[4]['now'] + 3600


def test_cross_worker_dispatch_cas_and_gc10a_claims_shared_with_manual(stack):
    service, transport = select_seed(stack)
    right_service = GoogleCalendarConnectionService(service._settings, service._provider, clock=service._clock)
    left, right = worker(service), worker(right_service)
    barrier = Barrier(2)
    for item in [left, right]:
        original = item._due
        def simultaneous_due(read=original):
            tasks = read()
            barrier.wait(timeout=5)
            return tasks
        item._due = simultaneous_due
    async def manual_contender():
        with pytest.raises(q.GoogleCalendarSyncBusy):
            await right_service.load_events(101, ACCOUNT, generation())
    async def scenario():
        before = len(transport.calls)
        transport.hook = manual_contender
        transport.results.append(page(nextSyncToken='new'))
        batches = await asyncio.gather(left.run_cycle(), right.run_cycle())
        assert sorted(batches) == [(), ('completed',)]
        assert len(transport.calls) == before + 1
    asyncio.run(scenario())


def test_manual_success_supersedes_prior_schedule_reservation(stack):
    service, transport = select_seed(stack)
    clock = stack[4]
    def reserve(c):
        [item] = q.read_due_sync_tasks(c, now=clock['now'], allowlist=(), limit=1)
        return q.reserve_sync_task(c, item, now=clock['now'], allowlist=())
    old = db.run_write_with_retry(reserve)
    transport.results.append(page())
    assert asyncio.run(service.load_events(101, ACCOUNT, generation()))['status'] == 'loaded'
    db.run_write_with_retry(lambda c: q.settle_sync_task(c, old, now=clock['now'], delay=15, failures=0))
    assert schedule()['due_at'] == clock['now'] + 1800


def test_failure_isolation_and_logs_do_not_emit_identity_or_exception_payload(stack, caplog):
    service, _ = select_seed(stack, ('cal', 'second-calendar'))
    async def invoke(owner, account, gen, calendar, *, max_pages):
        if calendar == 'cal':
            raise RuntimeError('sensitive-provider-content and token')
        return {'status': 'completed', 'token': 'sensitive-result-content'}
    caplog.set_level('INFO', logger='guide_os.google_calendar_sync_worker')
    assert asyncio.run(worker(service, synchronize=invoke).run_cycle()) == ('unexpected_error', 'completed')
    assert 'failed unexpectedly' in caplog.text and 'completed' in caplog.text
    for secret in (ACCOUNT, 'second-calendar', 'sensitive-', 'opaque-refresh'):
        assert secret not in caplog.text


def test_same_worker_overlap_and_normal_stop_do_not_start_next_calendar(stack):
    service, _ = select_seed(stack, ('cal', 'second'))
    async def scenario():
        started, unblock = asyncio.Event(), asyncio.Event()
        calls = []
        async def invoke(*args, **kwargs):
            calls.append(args[3])
            started.set()
            await unblock.wait()
            return {'status': 'completed'}
        sync_worker = worker(service, synchronize=invoke)
        running = asyncio.create_task(sync_worker.run_cycle())
        await started.wait()
        assert await sync_worker.run_cycle() == ()
        sync_worker.request_stop()
        unblock.set()
        assert await sync_worker.shutdown()
        assert await running == ('completed',)
        assert await sync_worker.run_cycle() == ()
        assert calls == ['cal']
    asyncio.run(scenario())


def test_forced_shutdown_cancels_gc10a_request_and_another_worker_resumes_staged_page(stack):
    service, transport = select_seed(stack)
    async def scenario():
        second_started = asyncio.Event()
        async def hold_second():
            second_started.set()
            await asyncio.Future()
        async def first_hook():
            transport.hook = hold_second
        transport.hook = first_hook
        transport.results.append(page(future('staged'), nextPageToken='page-two'))
        sync_worker = worker(service)
        running = sync_worker.start()
        assert running is sync_worker.start()
        await second_started.wait()
        assert await sync_worker.shutdown(timeout=0)
        assert running.cancelled() and candidate('staged') is None
        assert schedule()['due_at'] == stack[4]['now'] + 15
        stack[4]['now'] += 15
        transport.results.append(page(nextSyncToken='done'))
        assert await worker(service).run_cycle() == ('completed',)
        assert transport.calls[-1][2]['params']['pageToken'] == 'page-two'
        assert candidate('staged')
    asyncio.run(scenario())


def test_shutdown_has_a_bound_even_for_noncooperative_injected_work(stack):
    service, _ = select_seed(stack)
    async def scenario():
        entered, ignore_cancel, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def invoke(*args, **kwargs):
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                ignore_cancel.set()
                await release.wait()
                raise
        sync_worker = worker(service, synchronize=invoke)
        running = sync_worker.start()
        await entered.wait()
        try:
            assert not await asyncio.wait_for(sync_worker.shutdown(timeout=0), timeout=2)
            assert ignore_cancel.is_set() and not running.done()
        finally:
            release.set()
            await asyncio.gather(running, return_exceptions=True)
    asyncio.run(scenario())


def test_stop_before_start_and_injected_wake_during_idle(stack):
    service, _ = select_seed(stack)
    sync_worker = worker(service)
    sync_worker.request_stop()
    assert sync_worker.start() is None
    assert asyncio.run(sync_worker.run_cycle()) == ()
    async def scenario():
        reached = asyncio.Event()
        async def invoke(*args, **kwargs):
            return {'status': 'completed'}
        async def wake(stop, seconds):
            assert seconds == 15
            reached.set()
            await stop.wait()
        running_worker = worker(service, synchronize=invoke, wake=wake)
        running = running_worker.start()
        await reached.wait()
        assert await running_worker.shutdown(timeout=1)
        assert running.done() and not running.cancelled()
    asyncio.run(scenario())


@pytest.mark.parametrize('disabled', ['google', 'miniapp'])
def test_disabled_worker_does_no_task_or_provider_work(stack, disabled, monkeypatch):
    service, transport = select_seed(stack)
    if disabled == 'google':
        cfg = config(False)
        service = GoogleCalendarConnectionService(cfg, GoogleCalendarOAuthClient(cfg, transport=transport))
    def forbidden():
        pytest.fail('Disabled worker touched SQLite')
    sync_worker = worker(service, enabled=disabled != 'miniapp')
    monkeypatch.setattr(sync_worker, '_due', forbidden)
    before = len(transport.calls)
    assert sync_worker.start() is None
    assert asyncio.run(sync_worker.run_cycle()) == ()
    asyncio.run(sync_worker.run_forever())
    assert len(transport.calls) == before


def test_additive_migration_backfills_selected_rows_and_keeps_existing_due_state(stack):
    select_seed(stack, ('cal', 'unselected'))
    def old_schema(c):
        c.execute("DROP TRIGGER google_calendar_schedule_changed")
        c.execute("DROP TRIGGER google_calendar_schedule_selected")
        c.execute("DROP TABLE google_calendar_schedule")
    db.run_write_with_retry(old_schema)
    db.init_db()
    assert schedule()['due_at'] == 0
    assert schedule((101, ACCOUNT, 'unselected')) is None
    db.run_write_with_retry(lambda c: q.record_sync_success(c, MAIN, now=stack[4]['now']))
    before = schedule()
    db.init_db()
    assert schedule() == before


def test_manual_partial_only_schedules_the_successful_calendar(stack):
    service, transport = select_seed(stack, ('cal', 'second'))
    transport.results.extend([page(), Response({}, status=503)])
    result = asyncio.run(service.load_events(101, ACCOUNT, generation()))
    assert result['status'] == 'partial'
    assert schedule()['due_at'] == stack[4]['now'] + 1800
    assert schedule((101, ACCOUNT, 'second'))['due_at'] == 0


def test_stale_reservation_cannot_delay_reselected_calendar_and_hold_expires(stack):
    service, _ = select_seed(stack)
    now = stack[4]['now']
    gen = generation()
    def reserve(c, at):
        [item] = q.read_due_sync_tasks(c, now=at, allowlist=(), limit=1)
        return q.reserve_sync_task(c, item, now=at, allowlist=())
    abandoned = db.run_write_with_retry(lambda c: reserve(c, now))
    with db.get_db_connection() as c:
        assert q.read_due_sync_tasks(c, now=now + 149, allowlist=(), limit=1) == []
    assert db.run_write_with_retry(lambda c: reserve(c, now + 150)).revision > abandoned.revision
    def reselect(c):
        for selected in (False, True):
            q.upsert_calendar(c, 101, ACCOUNT, gen, 'cal', selected=selected, timezone_name='Asia/Tashkent')
        q.settle_sync_task(c, abandoned, now=now + 150, delay=1800, failures=0)
    db.run_write_with_retry(reselect)
    assert schedule()['id'] != abandoned.id and schedule()['due_at'] == 0
