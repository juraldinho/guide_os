import { GoogleCalendarCandidates } from './GoogleCalendarCandidates';
import { GoogleIntegrationData } from './GoogleIntegrationData';
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react';
import { ApiError, checkedGoogleAuthorizationUrl, googleConnectionClient,
  createGoogleSourceCommand, getGoogleSourceSession, googleSourceClient, subscribeGoogleSourceSession,
  type GoogleConnectionClient, type GoogleConnection, type GoogleCalendarList,
  type GoogleLinkedSourceSummary, type GoogleLocalTour, type GoogleSourceApplyOutcome,
  type GoogleSourceClient, type GoogleSourceCommand, type GoogleSourceGroup, type GoogleSourceReview,
  type GoogleSourceSnapshot } from '@/api/httpClient';

// Default-off UI gate. Backend independently enforces its own default-off flag.
const enabledByConfiguration = import.meta.env.VITE_GOOGLE_CALENDAR_ENABLED === 'true';
const pendingKey = 'guide_os_google_oauth_pending'; // Boolean only; no URL, code, state or credentials.
const statuses: Record<GoogleConnection['status'], string> = {
  connected: 'Подключено', disconnected: 'Отключено',
  reauthorization_required: 'Нужно подключить заново', recovery_required: 'Требуется восстановление',
};
function safeError(error: unknown) {
  return error instanceof ApiError ? error.code : 'network_error';
}
function pending(value?: boolean): boolean {
  try {
    if (value === true) sessionStorage.setItem(pendingKey, '1');
    if (value === false) sessionStorage.removeItem(pendingKey);
    return sessionStorage.getItem(pendingKey) === '1';
  } catch { return false; }
}

export function GoogleCalendarConnection({ client = googleConnectionClient, enabled = enabledByConfiguration,
  sourceClient = googleSourceClient, onSourceApplied }: {
  client?: GoogleConnectionClient; enabled?: boolean; sourceClient?: GoogleSourceClient;
  onSourceApplied?: () => Promise<void>;
}) {
  const [connections, setConnections] = useState<GoogleConnection[]>([]);
  const [account, setAccount] = useState<string>();
  const [listing, setListing] = useState<GoogleCalendarList>();
  const [selected, setSelected] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const [notice, setNotice] = useState('');
  const [confirm, setConfirm] = useState(false);
  const [authorization, setAuthorization] = useState<{ authorizationUrl: string; expiresAt: number }>();
  const [waiting, setWaiting] = useState(pending);
  const sequence = useRef(0);
  const working = useRef(false);
  const currentAccount = useRef<string>();
  const current = connections.find(c => c.accountId === account);
  const sourceSession = useSyncExternalStore(subscribeGoogleSourceSession, getGoogleSourceSession);
  const blocked = connections.some(c => c.status === 'recovery_required') || error === 'recovery_required';
  const disabled = error === 'integration_disabled';

  const refresh = useCallback(async (requestedAccount?: string) => {
    const id = ++sequence.current;
    const session = getGoogleSourceSession();
    const isCurrent = () => id === sequence.current && session === getGoogleSourceSession();
    working.current = true; setBusy(true); setError(undefined); setListing(undefined); setConfirm(false);
    try {
      const result = await client.status();
      if (!isCurrent()) return;
      setConnections(result.connections);
      const next = result.connections.find(c => c.accountId === (requestedAccount ?? currentAccount.current))
        ?? result.connections[0];
      currentAccount.current = next?.accountId; setAccount(next?.accountId);
      if (next?.ready === true && next.status === 'connected') {
        const calendars = await client.calendars(next.accountId);
        if (!isCurrent()) return;
        setListing(calendars); setSelected(calendars.calendars.filter(c => c.selected).map(c => c.id));
      }
    } catch (e) { if (isCurrent()) setError(safeError(e)); }
    finally { if (isCurrent()) { working.current = false; setBusy(false); } }
  }, [client]);

  useEffect(() => {
    if (!enabled) return;
    setConnections([]); currentAccount.current = undefined; setAccount(undefined);
    setAuthorization(undefined);
    void refresh();
    const returned = () => {
      if (document.visibilityState !== 'hidden' && !working.current) {
        if (pending()) {
          setAuthorization(undefined); setWaiting(true);
          setNotice('После разрешения доступа проверяем статус. Если вы отменили подключение, начните его заново.');
        }
        void refresh();
      }
    };
    window.addEventListener('focus', returned); document.addEventListener('visibilitychange', returned);
    return () => { sequence.current++; working.current = false;
      window.removeEventListener('focus', returned); document.removeEventListener('visibilitychange', returned); };
  }, [client, enabled, refresh, sourceSession]);

  useEffect(() => {
    if (!authorization) return;
    const timer = setTimeout(() => { setAuthorization(undefined);
      setNotice('Ссылка подключения истекла. Начните подключение заново.');
    }, Math.max(0, authorization.expiresAt * 1000 - Date.now()));
    return () => clearTimeout(timer);
  }, [authorization]);

  async function act(task: (isCurrent: () => boolean) => Promise<void>, success: string) {
    if (working.current) return;
    const id = ++sequence.current;
    working.current = true; setBusy(true); setError(undefined); setNotice(''); setConfirm(false);
    try {
      await task(() => id === sequence.current);
      if (id !== sequence.current) return;
      setNotice(success); await refresh();
    } catch (e) { if (id === sequence.current) { setError(safeError(e)); setListing(undefined); } }
    finally { if (id === sequence.current) { working.current = false; setBusy(false); } }
  }
  async function start() {
    await act(async isCurrent => {
      const result = await client.start();
      if (!isCurrent()) return;
      if (result.authorizationUrl) {
        setAuthorization({ ...result, authorizationUrl: checkedGoogleAuthorizationUrl(result.authorizationUrl) });
        pending(true); setWaiting(true);
      }
    }, 'Разрешите доступ в браузере и вернитесь в Mini App.');
  }
  function refreshAfterDeletion(deletedAccount: string) {
    sequence.current++;
    setConnections(rows => rows.filter(row => row.accountId !== deletedAccount));
    if (currentAccount.current === deletedAccount) {
      currentAccount.current = undefined;
      setAccount(undefined);
    }
    setListing(undefined);
    setAuthorization(undefined);
    pending(false); setWaiting(false); setConfirm(false); setNotice('');
    if (enabled && !disabled) void refresh();
    else { working.current = false; setBusy(false); }
  }

  const deletion = <GoogleIntegrationData key={sourceSession} session={sourceSession}
    client={client} onDeleted={refreshAfterDeletion} />;
  if (!enabled) return <section aria-label="Данные Google Calendar"
    style={{ padding: '12px 16px', display: 'grid', gap: 12 }}>
    <h3 className="section-title">Google Calendar</h3>
    <p>Интеграция Google Calendar отключена.</p>
    {deletion}
  </section>;
  return <section aria-label="Google Calendar" style={{ padding: '12px 16px', display: 'grid', gap: 12, color: 'var(--color-text-primary)' }}>
    <h3 className="section-title">Google Calendar</h3>
    <p>Выберите календари и загрузите события в отдельные черновики. Туры автоматически не создаются.</p>
    {busy && <p role="status">Загрузка…</p>}
    {notice && <p role="status">{notice}</p>}
    {error && <p role="alert">{disabled ? 'Интеграция Google Calendar отключена.' :
      error === 'recovery_required' ? 'Требуется восстановление. Повторное подключение недоступно.' :
      error === 'reauthorization_required' ? 'Разрешение недействительно. Подключите Google заново.' :
      error === 'auth_required' || error === 'auth_invalid' ? 'Сессия истекла. Откройте Mini App заново.' :
      'Не удалось обновить Google Calendar. Проверьте соединение и повторите.'}</p>}
    {!busy && !error && connections.length === 0 && <p>Google Calendar не подключён.</p>}
    {connections.map((c, index) => <div key={c.accountId} className="form-group">
      <button type="button" className="btn btn-secondary" disabled={busy} aria-pressed={c.accountId === account}
        onClick={() => { setAuthorization(undefined); setAccount(c.accountId); void refresh(c.accountId); }}>Аккаунт {index + 1}</button>
      <p>{statuses[c.status]}{c.status === 'connected' && !c.ready ? ' — сейчас не готов к работе' : ''}</p>
    </div>)}
    {blocked && <p>Подключение заблокировано защитой интеграции. Новый OAuth и отзыв доступа в Google Account
      не снимают блокировку. Восстановление пока недоступно.</p>}
    {current?.ready && listing && !busy && !error && <fieldset className="form-group" style={{ padding: 12, border: '1px solid var(--color-border)', borderRadius: 12 }}>
      <legend>Выберите календари</legend>
      {!listing.calendars.length && <p>Доступных календарей нет.</p>}
      {listing.calendars.map(c => <label key={c.id} style={{ display: 'block', padding: '8px 0' }}>
        <input type="checkbox" checked={selected.includes(c.id)} onChange={e => setSelected(ids =>
          e.target.checked ? [...ids, c.id] : ids.filter(id => id !== c.id))} /> {c.title || 'Без названия'} ({c.timezone})
      </label>)}
      <p>Ни один календарь не выбирается автоматически. Можно сохранить пустой выбор.</p>
      <button type="button" className="btn btn-primary" onClick={() => void act(() =>
        client.select(current.accountId, listing.generation, selected), 'Выбор календарей сохранён.')}>
        Сохранить выбор</button>
    </fieldset>}
    {current?.ready && listing && !busy && !error && !blocked && <GoogleCalendarCandidates
      key={current.accountId + ':' + listing.generation} client={client} account={current.accountId} generation={listing.generation}
      canLoad={listing.calendars.some(c => c.selected) && listing.calendars.every(c => c.selected === selected.includes(c.id))}
      onRefresh={() => refresh()} onLoadResult={setNotice} />}
    {current?.ready && current.status === 'connected' && !error && !blocked && <GoogleLinkedSources
      key={JSON.stringify([sourceSession, current.accountId, current.generation])}
      client={sourceClient} account={current.accountId} generation={current.generation}
      session={sourceSession} onApplied={onSourceApplied} />}
    {!disabled && <button type="button" className="btn btn-primary" disabled={busy || blocked} style={{ opacity: busy || blocked ? 0.5 : 1 }}
      onClick={() => void start()}>{connections.length ? 'Подключить Google заново' : 'Подключить Google'}</button>}
    {authorization && !blocked && <p><a href={authorization.authorizationUrl} target="_blank" rel="noopener noreferrer"
      referrerPolicy="no-referrer" onClick={e => {
        const app = window.Telegram?.WebApp as (NonNullable<typeof window.Telegram>['WebApp'] &
          { openLink?: (url: string) => void }) | undefined;
        if (app?.openLink) { try { app.openLink(authorization.authorizationUrl); e.preventDefault(); }
          catch { /* Standard external link remains available. */ } }
      }}>Продолжить в Google в браузере</a></p>}
    {waiting && <p>Завершите подключение в браузере и вернитесь в это окно.
      <button type="button" className="btn btn-secondary" disabled={busy} onClick={() => {
        pending(false); setWaiting(false); setAuthorization(undefined); void refresh();
      }}>Я вернулся — проверить подключение</button></p>}
    <button type="button" className="btn btn-secondary" disabled={busy} onClick={() => void refresh()}>Обновить статус</button>
    {current && current.status !== 'disconnected' && <button type="button" className="btn btn-secondary"
      disabled={busy} onClick={() => setConfirm(true)}>Отключить</button>}
    {confirm && current && <div role="dialog" aria-label="Отключить Google Calendar?" onKeyDown={e => { if (e.key === 'Escape') setConfirm(false); }}
      style={{ padding: 12, border: '1px solid var(--color-border)', borderRadius: 12, display: 'grid', gap: 12 }}>
      <p>Локальные данные доступа и черновики будут удалены, синхронизация остановится.
        Импортированные туры и данные защиты от повторного импорта сохранятся.</p>
      <p>Разрешения в Google останутся. Их можно отозвать отдельно в настройках Google Account.</p>
      <button type="button" className="btn btn-secondary" onClick={() => setConfirm(false)}>Отмена</button>
      <button type="button" className="btn btn-primary" onClick={() => {
        setAuthorization(undefined); pending(false); setWaiting(false);
        void act(() => client.disconnect(current.accountId), 'Google Calendar отключён локально.');
      }}>Да, отключить локально</button>
    </div>}
    <p>Разрешения Google отзываются отдельно в <a href="https://myaccount.google.com/connections"
      target="_blank" rel="noopener noreferrer">настройках Google Account</a>.
      Это действие не снимает блокировку восстановления.</p>
    {deletion}
  </section>;
}

const sourceStates: Record<GoogleLinkedSourceSummary['state'], string> = {
  changed: 'Есть изменения в Google',
  unchanged: 'Нет новых изменений в Google',
  source_removed: 'Удалён из Google — тур сохранён',
  baseline_unknown: 'Исходная версия неизвестна',
  source_unavailable: 'Текущая версия Google недоступна',
};

const groupLabels: Record<GoogleSourceGroup, string> = {
  title: 'Название', city: 'Город', notes: 'Заметка', schedule: 'Даты и время',
};
const groupFields: Record<GoogleSourceGroup, (keyof GoogleSourceSnapshot)[]> = {
  title: ['title'], city: ['city'], notes: ['notes'],
  schedule: ['startDate', 'endDate', 'startTime', 'endTime', 'allDay', 'timezone', 'sourceInterval', 'requiresManualCorrection'],
};
const groups = Object.keys(groupLabels) as GoogleSourceGroup[];

function sourceError(code: string): string {
  switch (code) {
    case 'candidate_stale': return 'Данные устарели или недоступны. Обновите список и откройте обзор заново.';
    case 'review_required': return 'Требуется новый обзор. Обновите изменения перед повторной попыткой.';
    case 'correction_required': return 'Интервал Google нельзя применить. Проверьте даты и время в источнике.';
    case 'auth_required':
    case 'auth_invalid':
    case 'source_session_changed': return 'Сессия Mini App изменилась или истекла. Откройте приложение заново.';
    case 'forbidden': return 'Нет доступа к источникам Google Calendar.';
    case 'integration_disabled': return 'Интеграция Google Calendar отключена.';
    case 'recovery_required': return 'Подключение требует восстановления.';
    case 'reauthorization_required': return 'Разрешение Google недействительно. Подключите Google заново.';
    case 'connection_unavailable': return 'Подключение Google недоступно. Обновите статус в настройках.';
    default: return 'Не удалось выполнить запрос. Проверьте соединение и повторите.';
  }
}

function scheduleValue(start: string, end: string, from: string | null, to: string | null, allDay: boolean, timezone?: string): string {
  return [start === end ? start : start + ' — ' + end,
    allDay ? 'Весь день' : from && to ? from + ' — ' + to : 'Время недоступно', timezone].filter(Boolean).join(', ');
}
function googleValue(group: GoogleSourceGroup, source: GoogleSourceSnapshot | null): string {
  if (!source) return 'Недоступно';
  return group === 'schedule'
    ? scheduleValue(source.startDate, source.endDate, source.startTime, source.endTime, source.allDay, source.timezone)
    : source[group] || 'Не указано';
}
function googleBoundaries(source: GoogleSourceSnapshot): string {
  const render = (point: GoogleSourceSnapshot['sourceInterval']['start']) =>
    point ? [point.dateTime || point.date, point.timeZone].filter(Boolean).join(' ') || 'Недоступно' : 'Недоступно';
  return render(source.sourceInterval.start) + ' — ' + render(source.sourceInterval.end)
    + (source.allDay ? ' (конец не включён)' : '');
}
function localValue(group: GoogleSourceGroup, tour: GoogleLocalTour): string {
  switch (group) {
    case 'title': return tour.title || 'Не указано';
    case 'city': return tour.city || 'Не указано';
    case 'notes': return tour.note || 'Не указано';
    case 'schedule': return scheduleValue(tour.start_date, tour.end_date, tour.start_time, tour.end_time, !tour.start_time && !tour.end_time);
  }
}

function applyLimitation(review: GoogleSourceReview): string | undefined {
  if (review.sourceRemoved) return 'Источник удалён из Google. Связанный тур остаётся в Guide OS.';
  if (!review.baselineKnown) return 'Исходная версия неизвестна. Нельзя определить и применить изменения.';
  if (!review.currentSource || !review.changes) return 'Текущая версия Google недоступна для сравнения.';
  if (review.currentSource.requiresManualCorrection) return sourceError('correction_required');
  if (review.state !== 'linked' || !review.linkedTourEligible || review.localTours.length !== 1) {
    return 'Структура связанного тура не поддерживает применение изменений.';
  }
}

type ApplyJob = {
  session: number;
  command: GoogleSourceCommand;
  outcome?: GoogleSourceApplyOutcome;
  calendarRefreshFailed?: boolean;
};
// In memory only. Closing settings does not bypass an unresolved result.
const applyJobs = new WeakMap<GoogleSourceClient, ApplyJob>();
const applyListeners = new Set<() => void>();
function subscribeApply(listener: () => void) {
  applyListeners.add(listener);
  return () => { applyListeners.delete(listener); };
}
function setApplyJob(client: GoogleSourceClient, job?: ApplyJob) {
  if (job) applyJobs.set(client, job);
  else applyJobs.delete(client);
  applyListeners.forEach(listener => listener());
}

const sourcePanel = {
  display: 'grid', gap: 10, minWidth: 0, padding: 12, border: '1px solid var(--color-border)', borderRadius: 12,
  overflowWrap: 'anywhere',
} as const;

function GoogleLinkedSources({client, account, generation, session, onApplied}: {
  client: GoogleSourceClient;
  account: string;
  generation: number;
  session: number;
  onApplied?: () => Promise<void>;
}) {
  const [open, setOpen] = useState(false);
  const [page, setPage] = useState<{items: GoogleLinkedSourceSummary[]; nextCursor: string | null}>();
  const [pageBusy, setPageBusy] = useState(false);
  const [pageError, setPageError] = useState('');
  const [source, setSource] = useState<string>();
  const [review, setReview] = useState<GoogleSourceReview>();
  const [reviewError, setReviewError] = useState('');
  const [selected, setSelected] = useState<GoogleSourceGroup[]>([]);
  const [confirm, setConfirm] = useState(false);
  const [notice, setNotice] = useState('');
  const [applyError, setApplyError] = useState('');
  const [warning, setWarning] = useState<{date: string; token: string; command: GoogleSourceCommand}>();
  const job = useSyncExternalStore(subscribeApply, () => {
    const current = applyJobs.get(client);
    return current?.session === session ? current : undefined;
  });
  const pending = !!job && (!job.outcome || job.outcome.status === 'unknown');
  const belongsHere = job?.command.account === account;
  const applyLocked = pending || belongsHere;
  const pageRead = useRef<AbortController>();
  const reviewRead = useRef<AbortController>();
  const reviewHeading = useRef<HTMLHeadingElement>(null);
  const launchButton = useRef<HTMLButtonElement>(null);
  const confirmTrigger = useRef<HTMLButtonElement>(null);
  const restoreConfirmFocus = useRef(false);

  useEffect(() => () => {
    pageRead.current?.abort();
    reviewRead.current?.abort();
  }, []);
  useEffect(() => {
    if (review) reviewHeading.current?.focus();
  }, [review]);
  useEffect(() => {
    if (!confirm && restoreConfirmFocus.current) {
      restoreConfirmFocus.current = false;
      confirmTrigger.current?.focus();
    }
  }, [confirm]);

  const loadPage = useCallback(async (cursor?: string, replaceInFlight = false) => {
    if (pageRead.current && !replaceInFlight) return;
    pageRead.current?.abort();
    const controller = new AbortController();
    pageRead.current = controller;
    setPageBusy(true);
    setPageError('');
    if (cursor === undefined) setPage(undefined);
    try {
      const result = await client.listLinkedSources(account, generation, {cursor, signal: controller.signal});
      if (controller.signal.aborted || getGoogleSourceSession() !== session) return;
      setPage(previous => {
        const items = new Map((cursor === undefined ? [] : previous?.items ?? []).map(item => [item.id, item]));
        for (const item of result.items) items.set(item.id, item);
        return {items: [...items.values()], nextCursor: result.nextCursor};
      });
    } catch (error) {
      if (!controller.signal.aborted && getGoogleSourceSession() === session) setPageError(sourceError(safeError(error)));
    } finally {
      if (pageRead.current === controller) {
        pageRead.current = undefined;
        if (!controller.signal.aborted) setPageBusy(false);
      }
    }
  }, [client, account, generation, session]);

  const loadReview = useCallback(async (id: string, keepSelection = false) => {
    reviewRead.current?.abort();
    const controller = new AbortController();
    reviewRead.current = controller;
    setOpen(true);
    setSource(id);
    setReview(undefined);
    setReviewError('');
    setConfirm(false);
    if (!keepSelection) {
      setSelected([]);
      setWarning(undefined);
    }
    try {
      const result = await client.review(account, id, generation, controller.signal);
      if (!controller.signal.aborted && getGoogleSourceSession() === session) setReview(result);
    } catch (error) {
      if (!controller.signal.aborted && getGoogleSourceSession() === session) setReviewError(sourceError(safeError(error)));
    }
  }, [client, account, generation, session]);

  useEffect(() => {
    if (!job || !belongsHere || !job.outcome || job.outcome.status === 'unknown' || applyJobs.get(client) !== job) return;
    const {command, outcome} = job;
    setApplyJob(client);
    setOpen(true);
    setConfirm(false);
    if (outcome.status === 'applied') {
      setApplyError('');
      setNotice(job.calendarRefreshFailed
        ? 'Изменения применены. Не удалось обновить календарь. Откройте календарь заново.'
        : 'Выбранные изменения применены.');
      void loadPage(undefined, true);
      void loadReview(command.source);
      return;
    }
    const details = outcome.details;
    if (outcome.code === 'conflict_ack_required' && details?.status === 'conflict') {
      setSelected([...command.body.groups]);
      setWarning({date: details.date, token: details.conflictToken, command});
      void loadReview(command.source, true);
    } else {
      setApplyError(details?.status === 'blocked'
        ? `Нельзя применить изменения. На дату ${details.date} есть блокирующий конфликт в календаре.`
        : sourceError(outcome.code));
      setWarning(undefined);
      setReview(undefined);
      setSelected([]);
      setSource(command.source);
      setReviewError('Обновите обзор перед новой попыткой.');
    }
  }, [job, belongsHere, client, loadPage, loadReview]);

  async function submit(command: GoogleSourceCommand, retry?: ApplyJob) {
    const previous = applyJobs.get(client);
    const locked = previous?.session === session
      && (previous.command.account === account || !previous.outcome || previous.outcome.status === 'unknown');
    if (getGoogleSourceSession() !== session || command.account !== account
        || (retry ? previous !== retry || retry.outcome?.status !== 'unknown' : locked)) return;
    const active = {session, command};
    setApplyJob(client, active);
    setConfirm(false);
    setWarning(undefined);
    setApplyError('');
    setNotice('');
    let outcome: GoogleSourceApplyOutcome;
    try {
      outcome = await client.apply(command, undefined, session);
    } catch {
      outcome = {status: 'unknown', code: 'transport_or_invalid_response'};
    }
    let calendarRefreshFailed = false;
    if (outcome.status === 'applied' && getGoogleSourceSession() === session && onApplied) {
      try { await onApplied(); } catch { calendarRefreshFailed = true; }
    }
    if (applyJobs.get(client) === active) {
      setApplyJob(client, getGoogleSourceSession() === session ? {...active, outcome, calendarRefreshFailed} : undefined);
    }
  }

  const limitation = review && applyLimitation(review);
  const changedGroups = review?.changes ? groups.filter(group =>
    review.changes!.some(change => groupFields[group].includes(change.field))) : [];
  const warningCanApply = warning && review && !limitation
    && warning.command.body.version === review.version && warning.command.body.generation === review.generation;
  const showGoogleBoundaries = review?.currentSource && (review.currentSource.requiresManualCorrection
    || review.changes?.some(change => change.field === 'sourceInterval'));
  const toggleOpen = () => {
    if (!open) { setOpen(true); void loadPage(); return; }
    pageRead.current?.abort();
    pageRead.current = undefined;
    reviewRead.current?.abort();
    setOpen(false);
    setPageBusy(false);
    setSource(undefined);
    setReview(undefined);
    setReviewError('');
    setConfirm(false);
    setWarning(undefined);
  };

  return <section aria-label="Связанные туры Google" style={sourcePanel}>
    <button type="button" className="btn btn-secondary" ref={launchButton} aria-expanded={open} onClick={toggleOpen}>
      Изменения в связанных турах
    </button>
    {pending && <div role="status">
      {!job?.outcome ? 'Проверяем результат применения…' : belongsHere
        ? 'Результат неизвестен. Изменения могли сохраниться. Повторите ту же команду до перезагрузки приложения.'
        : 'Есть запрос с неизвестным результатом. Вернитесь к подключению, из которого его отправили.'}
      {belongsHere && job?.outcome?.status === 'unknown' && <button type="button" className="btn btn-secondary"
        onClick={() => { setOpen(true); void submit(job.command, job); }}>Повторить ту же команду</button>}
    </div>}
    {open && <>
      <p>Сравните Google Calendar со связанными турами в Guide OS. Изменения применяются только по вашему выбору.</p>
      <button type="button" className="btn btn-secondary" disabled={pageBusy}
        onClick={() => { void loadPage(); }}>Обновить список</button>
      {pageBusy && <p role="status">Загружаем список…</p>}
      {pageError && <p role="alert">{pageError}</p>}
      {page && !page.items.length && !pageBusy && <p>Связанных туров пока нет.</p>}
      {!!page?.items.length && <ul style={{display: 'grid', gap: 8, padding: 0, listStyle: 'none'}}>
        {page.items.map(item => <li key={item.id} style={{display: 'grid', gap: 4}}>
          <button type="button" className="btn btn-secondary" aria-pressed={source === item.id}
            style={{whiteSpace: 'normal', textAlign: 'start'}}
            onClick={() => { setNotice(''); setApplyError(''); void loadReview(item.id); }}>{item.title}</button>
          <span className="text-muted">{sourceStates[item.state]}</span>
        </li>)}
      </ul>}
      {page?.nextCursor && <button type="button" className="btn btn-secondary" disabled={pageBusy || !!pageError}
        onClick={() => { void loadPage(page.nextCursor!); }}>Показать ещё</button>}
      {notice && <p role="status">{notice}</p>}
      {applyError && <p role="alert">{applyError}</p>}
      {source && <section aria-label="Обзор изменений" style={sourcePanel}>
        <h4 ref={reviewHeading} tabIndex={-1}>Обзор изменений</h4>
        <button type="button" className="btn btn-secondary" disabled={!!warning}
          onClick={() => { setApplyError(''); setNotice(''); void loadReview(source); }}>Обновить обзор</button>
        <button type="button" className="btn btn-secondary" onClick={() => {
          reviewRead.current?.abort(); setSource(undefined); setReview(undefined); setConfirm(false); setWarning(undefined);
          launchButton.current?.focus();
        }}>Закрыть обзор</button>
        {reviewError && <p role="alert">{reviewError}</p>}
        {!review && !reviewError && <p role="status">Загружаем обзор…</p>}
        {review && <>
          {limitation && <p>{limitation}</p>}
          {!limitation && !review.changes?.length && <p>Нет новых изменений в Google.</p>}
          {!limitation && !!review.changes?.length && !changedGroups.length && <p>Нет изменений, которые можно применить.</p>}
          <fieldset style={{...sourcePanel, margin: 0}}>
            <legend>Поля тура</legend>
            {groups.map(group => <div key={group} style={{display: 'grid', gap: 4}}>
              {changedGroups.includes(group) && !limitation
                ? <label style={{paddingBlock: 6}}>
                  <input type="checkbox" checked={selected.includes(group)} disabled={applyLocked || confirm || !!warning}
                    onChange={event => setSelected(previous => event.target.checked
                      ? [...previous, group] : previous.filter(value => value !== group))} /> {groupLabels[group]}
                </label>
                : <strong>{groupLabels[group]}</strong>}
              <div><strong>Сейчас в Google:</strong> {googleValue(group, review.currentSource)}</div>
              {group === 'schedule' && showGoogleBoundaries && review.currentSource && <div>
                <strong>Границы события Google:</strong> {googleBoundaries(review.currentSource)}
              </div>}
              {review.localTours.length ? review.localTours.map((tour, index) => <div key={tour.id}>
                <strong>Сейчас в Guide OS{review.localTours.length > 1 ? ` (запись ${index + 1})` : ''}:</strong> {localValue(group, tour)}
              </div>) : <div><strong>Сейчас в Guide OS:</strong> Недоступно</div>}
              {changedGroups.includes(group) && review.baselineKnown && review.baseline && <div>
                <strong>Ранее в Google:</strong> {googleValue(group, review.baseline)}
                {group === 'schedule' && showGoogleBoundaries && <div>{googleBoundaries(review.baseline)}</div>}
              </div>}
            </div>)}
          </fieldset>
          {!limitation && !!changedGroups.length && !warning && !confirm && <button type="button" className="btn btn-primary"
            ref={confirmTrigger} disabled={applyLocked || !selected.length} onClick={() => setConfirm(true)}>Проверить выбранные изменения</button>}
          {confirm && <div role="group" aria-label="Подтверждение изменений" style={sourcePanel}
            onKeyDown={event => { if (event.key === 'Escape') { restoreConfirmFocus.current = true; setConfirm(false); } }}>
            <strong>Применить выбранные изменения к туру?</strong>
            <ul style={{margin: 0, paddingInlineStart: 20}}>
              {selected.map(group => <li key={group}>{groupLabels[group]}: {googleValue(group, review.currentSource)}</li>)}
            </ul>
            <button type="button" className="btn btn-primary" autoFocus disabled={applyLocked || !!limitation}
              onClick={() => { void submit(createGoogleSourceCommand(account, review, selected)); }}>Применить выбранное</button>
            <button type="button" className="btn btn-secondary" onClick={() => {
              restoreConfirmFocus.current = true; setConfirm(false);
            }}>Отмена</button>
          </div>}
        </>}
        {warning && <div role="group" aria-label="Подтверждение занятой даты" style={sourcePanel}>
          <p role="alert">Дата {warning.date} уже занята. Подтвердите применение: {warning.command.body.groups.map(group => groupLabels[group]).join(', ')}.</p>
          {review && !warningCanApply && <p>Данные изменились. Отмените подтверждение и обновите обзор.</p>}
          <button type="button" className="btn btn-primary" disabled={!warningCanApply || applyLocked} onClick={() => {
            if (warningCanApply) void submit(createGoogleSourceCommand(account, review, warning.command.body.groups, warning.token));
          }}>Подтвердить занятую дату и применить</button>
          <button type="button" className="btn btn-secondary" onClick={() => { setWarning(undefined); setSelected([]); }}>Отмена</button>
        </div>}
      </section>}
    </>}
  </section>;
}
