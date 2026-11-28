import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { GoogleCalendarConnection } from '@/features/settings/GoogleCalendarConnection';
import { ApiError, __testClearSession, __testSetSessionToken, createGoogleConnectionHttpClient,
  createGoogleConnectionMockClient, checkedGoogleAuthorizationUrl,
  createGoogleSourceHttpClient, createGoogleSourceMockClient, getGoogleSourceSession,
  type GoogleSourceApplyOutcome, type GoogleLinkedSourcePage, type GoogleSourceReview } from '@/api/httpClient';

afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.restoreAllMocks(); sessionStorage.clear();
  delete window.Telegram; __testClearSession(); });
beforeEach(() => { sessionStorage.clear(); __testSetSessionToken('synthetic-miniapp-session'); });
const mount = (client = createGoogleConnectionMockClient('connected')) => render(<GoogleCalendarConnection client={client} enabled />);
const calendars = () => screen.findByRole('checkbox', { name: /Рабочий календарь/ });
const reply = (data: unknown, status = 200) => new Response(JSON.stringify(status === 200 ? { data } : { error: data }),
  { status, headers: { 'Content-Type': 'application/json' } });

it('is default-off without requests', () => {
  const client = createGoogleConnectionMockClient(); const status = vi.spyOn(client, 'status');
  render(<GoogleCalendarConnection client={client} />);
  expect(screen.queryByRole('region', { name: 'Google Calendar' })).not.toBeInTheDocument();
  expect(status).not.toHaveBeenCalled();
});
it('shows loading until readiness is known', () => {
  const client = createGoogleConnectionMockClient();
  vi.spyOn(client, 'status').mockReturnValue(new Promise(() => {})); mount(client);
  expect(screen.getByText('Загрузка…')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Подключить Google' })).toBeDisabled();
});
it('never silently selects calendars; explicitly saves selection and empty selection', async () => {
  const client = createGoogleConnectionMockClient('connected'); const select = vi.spyOn(client, 'select'); mount(client);
  const work = await calendars(); expect(work).not.toBeChecked();
  expect(screen.getByRole('checkbox', { name: /Личный календарь/ })).not.toBeChecked();
  expect(select).not.toHaveBeenCalled();
  fireEvent.click(work); fireEvent.click(screen.getByRole('button', { name: 'Сохранить выбор' }));
  await waitFor(() => expect(select).toHaveBeenCalledWith('mock-google-account', 1, ['mock-work']));
  await waitFor(() => expect(screen.getByRole('checkbox', { name: /Рабочий календарь/ })).toBeChecked());
  fireEvent.click(screen.getByRole('checkbox', { name: /Рабочий календарь/ }));
  fireEvent.click(screen.getByRole('button', { name: 'Сохранить выбор' }));
  await waitFor(() => expect(select).toHaveBeenLastCalledWith('mock-google-account', 2, []));
});
it('restores server-selected calendars', async () => {
  const client = createGoogleConnectionMockClient('connected'); await client.select('mock-google-account', 1, ['mock-personal']);
  mount(client); await calendars(); expect(screen.getByRole('checkbox', { name: /Личный календарь/ })).toBeChecked();
});
it('does not infer readiness from connected', async () => {
  const client = createGoogleConnectionMockClient('not_ready'); const list = vi.spyOn(client, 'calendars'); mount(client);
  await screen.findByText(/сейчас не готов к работе/); expect(list).not.toHaveBeenCalled();
  expect(screen.queryByRole('checkbox')).not.toBeInTheDocument();
});
it('shows an empty calendar list', async () => {
  mount(createGoogleConnectionMockClient('empty')); await screen.findByText('Доступных календарей нет.');
  expect(screen.queryByRole('checkbox')).not.toBeInTheDocument();
});
it.each(['error', 'disabled'] as const)('handles %s without fallback', async state => {
  mount(createGoogleConnectionMockClient(state)); await screen.findByRole('alert');
  expect(screen.queryByRole('checkbox')).not.toBeInTheDocument();
  if (state === 'disabled') expect(screen.queryByRole('button', { name: 'Подключить Google' })).not.toBeInTheDocument();
});
it('offers a new OAuth flow for reauthorization', async () => {
  const client = createGoogleConnectionMockClient('reauthorization_required'); const start = vi.spyOn(client, 'start'); mount(client);
  await screen.findByText('Нужно подключить заново'); fireEvent.click(screen.getByRole('button', { name: 'Подключить Google заново' }));
  await calendars(); expect(start).toHaveBeenCalledTimes(1);
});
it('blocks reconnect with a fence and retains recovery after local disconnect', async () => {
  const client = createGoogleConnectionMockClient('recovery_required'); const start = vi.spyOn(client, 'start');
  const disconnect = vi.spyOn(client, 'disconnect'); mount(client); await screen.findByText('Требуется восстановление');
  expect(screen.getByRole('button', { name: 'Подключить Google заново' })).toBeDisabled();
  fireEvent.click(screen.getByRole('button', { name: 'Отключить' })); const dialog = screen.getByRole('dialog');
  expect(dialog).toHaveTextContent(/черновики будут удалены/);
  expect(dialog).toHaveTextContent(/Импортированные туры.*сохранятся/); expect(dialog).toHaveTextContent(/отозвать отдельно/);
  fireEvent.click(screen.getByRole('button', { name: 'Отмена' })); expect(disconnect).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: 'Отключить' }));
  fireEvent.click(screen.getByRole('button', { name: 'Да, отключить локально' }));
  await waitFor(() => expect(disconnect).toHaveBeenCalledWith('mock-google-account'));
  await waitFor(() => expect(screen.getByRole('button', { name: 'Подключить Google заново' })).toBeDisabled());
  expect(start).not.toHaveBeenCalled();
});
it('disconnects locally and reconnects through a new unfenced OAuth', async () => {
  mount(); await calendars(); fireEvent.click(screen.getByRole('button', { name: 'Отключить' }));
  fireEvent.click(screen.getByRole('button', { name: 'Да, отключить локально' }));
  await waitFor(() => expect(screen.getByRole('button', { name: 'Подключить Google' })).toBeEnabled());
  fireEvent.click(screen.getByRole('button', { name: 'Подключить Google' })); await calendars();
  expect(screen.getByRole('checkbox', { name: /Рабочий календарь/ })).not.toBeChecked();
});
it('re-reads server state on focus and visibility, ignores untrusted postMessage', async () => {
  const client = createGoogleConnectionMockClient(); const status = vi.spyOn(client, 'status'); mount(client);
  await screen.findByText('Google Calendar не подключён.'); const before = status.mock.calls.length;
  fireEvent(window, new MessageEvent('message', { data: { ready: true } })); expect(status).toHaveBeenCalledTimes(before);
  await client.start(); fireEvent.focus(window); await calendars();
  fireEvent(document, new Event('visibilitychange')); await waitFor(() => expect(status.mock.calls.length).toBeGreaterThan(before + 1));
});
it('handles a new fence on save without a bypass or raw provider error', async () => {
  const client = createGoogleConnectionMockClient('connected');
  vi.spyOn(client, 'select').mockRejectedValue(new ApiError('recovery_required', 'untrusted text', 409)); mount(client);
  await calendars(); fireEvent.click(screen.getByRole('button', { name: 'Сохранить выбор' })); await screen.findByRole('alert');
  expect(screen.getByRole('button', { name: 'Подключить Google заново' })).toBeDisabled();
  expect(screen.queryByText('untrusted text')).not.toBeInTheDocument(); expect(screen.queryByRole('checkbox')).not.toBeInTheDocument();
});
it('retries after offline failure', async () => {
  const client = createGoogleConnectionMockClient('connected'); vi.spyOn(client, 'status').mockRejectedValueOnce(new TypeError('offline'));
  mount(client); await screen.findByRole('alert'); fireEvent.click(screen.getByRole('button', { name: 'Обновить статус' })); await calendars();
});
it('uses encoded authenticated paths, never sends identity or revoke', async () => {
  const fetch = vi.fn().mockImplementation(async () => reply({})); vi.stubGlobal('fetch', fetch); const client = createGoogleConnectionHttpClient();
  await client.select('account/opaque', 7, ['calendar-one']); await client.disconnect('account/opaque');
  expect(fetch.mock.calls[0][0]).toBe('/app/v1/google-calendar/accounts/account%2Fopaque/calendars');
  expect(fetch.mock.calls[0][1].headers.get('Authorization')).toBe('Bearer synthetic-miniapp-session');
  expect(JSON.parse(fetch.mock.calls[0][1].body)).toEqual({ generation: 7, calendarIds: ['calendar-one'] });
  expect(fetch.mock.calls[1][1].body).toBe('{}'); expect(fetch.mock.calls.every(([url]) => !String(url).includes('revoke'))).toBe(true);
});
it.each([
  { accountId: 'account', status: 'connected', generation: 1 },
  { accountId: 'account', status: 'connected', ready: 'true', generation: 1 },
  { accountId: 'account', status: 'recovery_required', ready: true, generation: 1 },
])('rejects malformed readiness %o', async connection => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(reply({ connections: [connection] })));
  await expect(createGoogleConnectionHttpClient().status()).rejects.toMatchObject({ code: 'invalid_response' });
});
it('preserves recovery errors without mock fallback', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(reply({ code: 'recovery_required', message: 'Recovery' }, 409)));
  await expect(createGoogleConnectionHttpClient().status()).rejects.toMatchObject({ code: 'recovery_required' });
});
it.each(['javascript:alert(1)', 'https://accounts.google.com.evil.invalid/o/oauth2/v2/auth',
  'http://accounts.google.com/o/oauth2/v2/auth', 'https://user@accounts.google.com/o/oauth2/v2/auth'])('rejects unsafe auth URL %s', url => {
  expect(() => checkedGoogleAuthorizationUrl(url)).toThrow();
});
it('starts OAuth with no client-supplied identity', async () => {
  const fetch = vi.fn().mockResolvedValue(reply({ authorizationUrl: 'https://accounts.google.com/o/oauth2/v2/auth?state=synthetic',
    expiresAt: Math.floor(Date.now() / 1000) + 600 })); vi.stubGlobal('fetch', fetch);
  await createGoogleConnectionHttpClient().start(); expect(fetch.mock.calls[0][0]).toBe('/app/v1/google-calendar/oauth/start');
  expect(fetch.mock.calls[0][1].body).toBe('{}');
});
function externalClient() {
  const client = createGoogleConnectionMockClient();
  vi.spyOn(client, 'start').mockResolvedValue({ authorizationUrl: 'https://accounts.google.com/o/oauth2/v2/auth?state=synthetic',
    expiresAt: Math.floor(Date.now() / 1000) + 600 }); return client;
}
it('provides a noreferrer browser link; persists only boolean; checks manual return', async () => {
  mount(externalClient()); fireEvent.click(await screen.findByRole('button', { name: 'Подключить Google' }));
  const link = await screen.findByRole('link', { name: 'Продолжить в Google в браузере' });
  expect(link).toHaveAttribute('target', '_blank'); expect(link).toHaveAttribute('rel', 'noopener noreferrer');
  expect(sessionStorage.getItem('guide_os_google_oauth_pending')).toBe('1');
  expect(Object.values(sessionStorage).join()).not.toContain('state=');
  fireEvent.click(screen.getByRole('button', { name: 'Я вернулся — проверить подключение' }));
  await screen.findByText('Google Calendar не подключён.');
  expect(screen.queryByRole('link', { name: 'Продолжить в Google в браузере' })).not.toBeInTheDocument();
});
it('uses Telegram openLink on an explicit user click', async () => {
  const openLink = vi.fn(); window.Telegram = { WebApp: { openLink } } as typeof window.Telegram;
  mount(externalClient()); fireEvent.click(await screen.findByRole('button', { name: 'Подключить Google' }));
  fireEvent.click(await screen.findByRole('link', { name: 'Продолжить в Google в браузере' }));
  expect(openLink).toHaveBeenCalledWith('https://accounts.google.com/o/oauth2/v2/auth?state=synthetic');
});
it('handles denied consent by rechecking server state after return', async () => {
  mount(externalClient()); fireEvent.click(await screen.findByRole('button', { name: 'Подключить Google' }));
  await screen.findByRole('link', { name: 'Продолжить в Google в браузере' }); fireEvent.focus(window);
  await waitFor(() => expect(screen.queryByRole('link', { name: 'Продолжить в Google в браузере' })).not.toBeInTheDocument());
  expect(screen.getByText(/Если вы отменили подключение/)).toBeInTheDocument();
});

it('does not overwrite recovery with a late response from an old client', async () => {
  let resolve!: (value: { connections: never[] }) => void;
  const old = createGoogleConnectionMockClient();
  vi.spyOn(old, 'status').mockReturnValue(new Promise(r => { resolve = r; }));
  const view = mount(old);
  view.rerender(<GoogleCalendarConnection enabled client={createGoogleConnectionMockClient('recovery_required')} />);
  await screen.findByText('Требуется восстановление'); resolve({ connections: [] });
  await waitFor(() => expect(screen.getByRole('button', { name: 'Подключить Google заново' })).toBeDisabled());
  expect(screen.queryByText('Google Calendar не подключён.')).not.toBeInTheDocument();
});

it('expires OAuth links instead of persisting or reusing them', async () => {
  vi.useFakeTimers();
  try {
    const client = externalClient();
    vi.mocked(client.start).mockResolvedValue({ authorizationUrl: 'https://accounts.google.com/o/oauth2/v2/auth?state=synthetic',
      expiresAt: Math.floor(Date.now() / 1000) + 1 });
    await act(async () => { mount(client); });
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Подключить Google' })); });
    expect(screen.getByRole('link', { name: 'Продолжить в Google в браузере' })).toBeInTheDocument();
    await act(async () => { vi.advanceTimersByTime(2000); });
    expect(screen.queryByRole('link', { name: 'Продолжить в Google в браузере' })).not.toBeInTheDocument();
    expect(screen.getByText(/Ссылка подключения истекла/)).toBeInTheDocument();
  } finally { vi.useRealTimers(); }
});


async function loadedCandidates() {
  const client = createGoogleConnectionMockClient('connected');
  await client.select('mock-google-account', 1, ['mock-work']);
  const view = mount(client);
  await waitFor(() => expect(screen.getByRole('button', {name:'Загрузить события'})).toBeEnabled());
  fireEvent.click(screen.getByRole('button', {name:'Загрузить события'}));
  await screen.findByRole('button', {name:/Google Calendar · Тур из Google/});
  return {client,view};
}
async function openFirstDraft() {
  const value = await loadedCandidates();
  fireEvent.click(screen.getByRole('button', {name:/Google Calendar · Тур из Google/}));
  await screen.findByRole('form', {name:'Редактор черновика Google Calendar'});
  return value;
}
it('manual load requires saved explicit selection and creates only labelled drafts', async () => {
  const client=createGoogleConnectionMockClient('connected'); mount(client);
  await calendars(); expect(screen.getByRole('button',{name:'Загрузить события'})).toBeDisabled();
  fireEvent.click(screen.getByRole('checkbox',{name:/Рабочий календарь/}));
  expect(screen.getByRole('button',{name:'Загрузить события'})).toBeDisabled();
  fireEvent.click(screen.getByRole('button',{name:'Сохранить выбор'}));
  await waitFor(()=>expect(screen.getByRole('button',{name:'Загрузить события'})).toBeEnabled());
  fireEvent.click(screen.getByRole('button',{name:'Загрузить события'}));
  await screen.findByRole('button',{name:/Google Calendar · Тур из Google/});
  expect(screen.getByText(/не занимают даты/)).toBeInTheDocument();
  expect(screen.queryByRole('button',{name:'Создать тур'})).not.toBeInTheDocument();
});
it('prefills full multi-day dates, visible defaults and unknown daily rate', async () => {
  const {client}=await openFirstDraft();
  const current=(await client.status()).connections[0];
  expect((await client.candidate('mock-google-account','1',current.generation)).sourceInterval?.end?.date).toBe('2026-08-31');
  expect(screen.getByLabelText('Дата начала')).toHaveValue('2026-08-26');
  expect(screen.getByLabelText('Дата окончания')).toHaveValue('2026-08-30');
  expect(screen.getByLabelText('Статус черновика')).toHaveValue('reserved');
  expect(screen.getByLabelText('Оплата черновика')).toHaveValue('unpaid');
  expect(screen.getByLabelText('Ставка за день, USD')).toHaveValue('');
  expect(screen.getByText(/0 — явно указанная нулевая ставка/)).toBeInTheDocument();
});
it('saves explicit zero, retains it across list reload and can clear to unknown', async () => {
  await openFirstDraft();
  fireEvent.change(screen.getByLabelText('Ставка за день, USD'),{target:{value:'0'}});
  fireEvent.click(screen.getByRole('button',{name:'Сохранить черновик'}));
  await screen.findByText('Черновик сохранён. Тур не создан.');
  expect(screen.getByLabelText('Ставка за день, USD')).toHaveValue('0');
  expect(screen.getByText(/Оценка за все дни: 0 USD/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button',{name:'К списку черновиков'}));
  fireEvent.click(screen.getByRole('button',{name:/Google Calendar · Тур из Google/}));
  await screen.findByRole('form'); expect(screen.getByLabelText('Ставка за день, USD')).toHaveValue('0');
  fireEvent.change(screen.getByLabelText('Ставка за день, USD'),{target:{value:''}});
  fireEvent.click(screen.getByRole('button',{name:'Сохранить черновик'}));
  await waitFor(()=>expect(screen.getByText('Оценка общей суммы пока недоступна.')).toBeInTheDocument());
});
it('retains persistent edits after source revisions and shows new source separately', async () => {
  const {client}=await openFirstDraft();
  fireEvent.change(screen.getByLabelText('Название'),{target:{value:'Моя правка'}});
  fireEvent.change(screen.getByLabelText('Ставка за день, USD'),{target:{value:'10'}});
  fireEvent.click(screen.getByRole('button',{name:'Сохранить черновик'}));
  await screen.findByText('Черновик сохранён. Тур не создан.');
  expect(screen.getByText(/Оценка за все дни: 50 USD/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button',{name:'К списку черновиков'}));
  fireEvent.click(screen.getByRole('button',{name:'Загрузить события'}));
  await screen.findByRole('button',{name:/Google Calendar · Моя правка/});
  fireEvent.click(screen.getByRole('button',{name:/Google Calendar · Моя правка/}));
  await screen.findByRole('form');
  expect(screen.getByLabelText('Название')).toHaveValue('Моя правка');
  expect(screen.getByLabelText('Ставка за день, USD')).toHaveValue('10');
  expect(screen.getByText(/Источник изменился. Ваши правки сохранены/)).toBeInTheDocument();
  expect(screen.getByText('Изменённый тур Google')).toBeInTheDocument();
  expect((await client.status()).connections[0].ready).toBe(true);
});
it('requires correction of an overnight interval and supports invalid-input retry', async () => {
  await loadedCandidates(); fireEvent.click(screen.getByRole('button',{name:/Google Calendar · Ночной переезд/}));
  await screen.findByRole('form');
  fireEvent.click(screen.getByLabelText('Я исправил интервал и проверил полные даты'));
  fireEvent.click(screen.getByRole('button',{name:'Сохранить черновик'}));
  await screen.findByText(/Проверьте название, даты, время и ставку/);
  expect(screen.getByLabelText('Время начала')).toHaveValue('23:00');
  fireEvent.click(screen.getByLabelText('Указать время на каждый день'));
  fireEvent.click(screen.getByRole('button',{name:'Сохранить черновик'}));
  await screen.findByText('Черновик сохранён. Тур не создан.');
  expect(screen.getByLabelText('Дата начала')).toHaveValue('2026-08-29');
  expect(screen.getByLabelText('Дата окончания')).toHaveValue('2026-08-30');
});
it('ignore remains ignored after repeated manual loading', async () => {
  await openFirstDraft(); fireEvent.click(screen.getByRole('button',{name:'Игнорировать'}));
  expect(screen.getByRole('dialog',{name:'Игнорировать черновик?'})).toHaveTextContent(/не вернётся/);
  fireEvent.click(screen.getByRole('button',{name:'Да, игнорировать'})); await screen.findByText('Черновик игнорируется.');
  expect(screen.queryByRole('button',{name:/Google Calendar · Тур из Google/})).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button',{name:'Загрузить события'}));
  await waitFor(()=>expect(screen.getByRole('button',{name:'Загрузить события'})).toBeEnabled());
  expect(screen.queryByRole('button',{name:/Google Calendar · Изменённый тур/})).not.toBeInTheDocument();
});
it('shows cancelled source as read-only and without a save/create action', async () => {
  await loadedCandidates(); fireEvent.click(screen.getByRole('button',{name:/Источник отменён или удалён/}));
  await screen.findByText(/Событие отменено или удалено в Google/);
  expect(screen.queryByRole('button',{name:'Сохранить черновик'})).not.toBeInTheDocument();
  expect(screen.queryByRole('button',{name:'Создать тур'})).not.toBeInTheDocument();
});
it('manual load reports an empty successful scan', async () => {
  const client=createGoogleConnectionMockClient('connected');
  await client.select('mock-google-account',1,['mock-work']);
  const original=client.load;
  vi.spyOn(client,'load').mockImplementation(async (...args)=>{const r=await original(...args);return {...r,calendars:r.calendars.map(c=>({...c,candidates:0}))};});
  vi.spyOn(client,'candidates').mockImplementation(async (_a,g)=>({generation:g,candidates:[],nextCursor:null}));
  mount(client); await waitFor(()=>expect(screen.getByRole('button',{name:'Загрузить события'})).toBeEnabled());
  fireEvent.click(screen.getByRole('button',{name:'Загрузить события'}));
  await screen.findByText('Загрузка завершена. Новых черновиков нет.');
});
it('manual load retries after network failure and reports partial outcomes', async () => {
  const client=createGoogleConnectionMockClient('connected');
  await client.select('mock-google-account',1,['mock-work']);
  const original=client.load;
  vi.spyOn(client,'load').mockRejectedValueOnce(new TypeError('offline')).mockImplementationOnce(async (...args)=>{
    const r=await original(...args); return {...r,status:'partial' as const};});
  mount(client); await waitFor(()=>expect(screen.getByRole('button',{name:'Загрузить события'})).toBeEnabled());
  fireEvent.click(screen.getByRole('button',{name:'Загрузить события'})); await screen.findByText(/Черновики недоступны/);
  fireEvent.click(screen.getByRole('button',{name:'Загрузить события'}));
  await screen.findByText(/Часть календарей не загрузилась/);
});
it('a pending candidate response cannot restore drafts after local disconnect', async () => {
  const {client}=await loadedCandidates();
  const original=client.candidate; let finish!:()=>void;
  vi.spyOn(client,'candidate').mockImplementation(async (...args)=>{
    const result=await original(...args); await new Promise<void>(resolve=>{finish=resolve;}); return result;});
  fireEvent.click(screen.getByRole('button',{name:/Google Calendar · Тур из Google/}));
  await waitFor(()=>expect(finish).toBeTypeOf('function'));
  fireEvent.click(screen.getByRole('button',{name:'Отключить'}));
  fireEvent.click(screen.getByRole('button',{name:'Да, отключить локально'}));
  await screen.findByText('Google Calendar не подключён.');
  await act(async()=>finish());
  expect(screen.queryByRole('form',{name:'Редактор черновика Google Calendar'})).not.toBeInTheDocument();
  expect(screen.queryByRole('region',{name:'Черновики Google Calendar'})).not.toBeInTheDocument();
});
it('stale mutation response hides the editor until explicit reload', async () => {
  const {client}=await openFirstDraft();
  vi.spyOn(client,'saveCandidate').mockRejectedValue(new ApiError('candidate_stale','sensitive provider text',409));
  fireEvent.click(screen.getByRole('button',{name:'Сохранить черновик'}));
  await screen.findByText(/Черновик изменился или подключение устарело/);
  expect(screen.queryByRole('form')).not.toBeInTheDocument();
  expect(screen.queryByText('sensitive provider text')).not.toBeInTheDocument();
});
it('candidate client uses generation/version and never owner or confirm endpoints', async () => {
  const mock=createGoogleConnectionMockClient('connected');await mock.select('mock-google-account',1,['mock-work']);
  await mock.load('mock-google-account',2);
  const detail=await mock.candidate('mock-google-account','1',3);
  const fetch=vi.fn().mockImplementation(async()=>reply(detail));vi.stubGlobal('fetch',fetch);
  const client=createGoogleConnectionHttpClient();
  await client.candidate('opaque/account','1',3);
  await client.saveCandidate('opaque/account','1',{generation:3,version:detail.version,draft:detail.draft!,dailyRate:'0',reviewSource:false,intervalReviewed:false});
  expect(fetch.mock.calls[0][0]).toBe('/app/v1/google-calendar/accounts/opaque%2Faccount/candidates/1?generation=3');
  const sent=JSON.parse(fetch.mock.calls[1][1].body);
  expect(sent.dailyRate).toBe('0');expect(sent.version).toBe(detail.version);
  expect(sent).not.toHaveProperty('user_id');expect(fetch.mock.calls.some(([url])=>/confirm|create|revoke/.test(url))).toBe(false);
});

it.each(['failed','reauth'] as const)('manual load handles %s without creating tours or hidden retries', async failure => {
  const client=createGoogleConnectionMockClient('connected');await client.select('mock-google-account',1,['mock-work']);
  const original=client.load;
  vi.spyOn(client,'load').mockImplementation(async (...args)=>{const r=await original(...args);return {...r,status:'failed' as const,
    calendars:r.calendars.map(c=>({...c,status:'failed' as const,error:failure==='reauth'?'reauthorization_required':'provider_unavailable'}))};});
  mount(client);await waitFor(()=>expect(screen.getByRole('button',{name:'Загрузить события'})).toBeEnabled());
  fireEvent.click(screen.getByRole('button',{name:'Загрузить события'}));
  if(failure==='reauth') {
    await screen.findByText('Разрешение Google недействительно. Подключите Google заново.');
    expect(screen.getByRole('button',{name:'Загрузить события'})).toBeDisabled();
  } else await screen.findByText('Загрузка не выполнена. Повторите загрузку.');
  expect(screen.queryByRole('button',{name:'Создать тур'})).not.toBeInTheDocument();
});

async function savedGc7Draft() {
  const value = await openFirstDraft();
  fireEvent.change(screen.getByLabelText('Ставка за день, USD'), {target:{value:'0'}});
  fireEvent.click(screen.getByRole('button',{name:'Сохранить черновик'}));
  await screen.findByText('Черновик сохранён. Тур не создан.');
  await waitFor(() => expect(screen.getByRole('button',{name:'Проверить и создать тур'})).toBeEnabled());
  return value;
}
it('GC7 requires saved explicit rate and separate review before creating', async () => {
  const {client} = await openFirstDraft(); const create = vi.spyOn(client,'confirmCandidate');
  expect(screen.getByRole('button',{name:'Проверить и создать тур'})).toBeDisabled();
  fireEvent.change(screen.getByLabelText('Ставка за день, USD'),{target:{value:'0'}});
  expect(screen.getByRole('button',{name:'Проверить и создать тур'})).toBeDisabled();
  fireEvent.click(screen.getByRole('button',{name:'Сохранить черновик'}));
  await waitFor(()=>expect(screen.getByRole('button',{name:'Проверить и создать тур'})).toBeEnabled());
  fireEvent.click(screen.getByRole('button',{name:'Проверить и создать тур'}));
  const dialog=screen.getByRole('dialog',{name:'Создать тур из черновика?'});
  expect(dialog).toHaveTextContent('0 USD');expect(dialog).toHaveTextContent('Бронь');expect(dialog).toHaveTextContent('Не оплачен');
  expect(create).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button',{name:'Отмена создания'}));expect(create).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button',{name:'Проверить и создать тур'}));
  fireEvent.click(screen.getByRole('button',{name:'Да, создать тур'}));
  await screen.findByText('Тур создан. Обновите календарь, чтобы увидеть изменения.');
  expect(create).toHaveBeenCalledTimes(1);
  expect(screen.getByRole('button',{name:'Открыть обновлённый календарь'})).toBeInTheDocument();
});
it('GC7 retains the identical request for retry after an ambiguous network failure', async () => {
  const {client}=await savedGc7Draft();
  const create=vi.spyOn(client,'confirmCandidate').mockRejectedValueOnce(new ApiError('network_error','',0));
  fireEvent.click(screen.getByRole('button',{name:'Проверить и создать тур'}));
  fireEvent.click(screen.getByRole('button',{name:'Да, создать тур'}));
  await screen.findByRole('alert');
  expect(screen.getByRole('dialog',{name:'Создать тур из черновика?'})).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button',{name:'Да, создать тур'}));
  await screen.findByText('Тур создан. Обновите календарь, чтобы увидеть изменения.');
  expect(create.mock.calls[0]).toEqual(create.mock.calls[1]);
});
it('GC7 requires explicit acknowledgement of the current date warning', async () => {
  const {client}=await savedGc7Draft();
  const create=vi.spyOn(client,'confirmCandidate').mockResolvedValueOnce({status:'conflict',date:'2026-08-26',conflictToken:'a'.repeat(64)});
  fireEvent.click(screen.getByRole('button',{name:'Проверить и создать тур'}));
  fireEvent.click(screen.getByRole('button',{name:'Да, создать тур'}));
  await screen.findByText(/На дате 2026-08-26 уже есть запись/);
  expect(create).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole('button',{name:'Создать на этой дате'}));
  await screen.findByText('Тур создан. Обновите календарь, чтобы увидеть изменения.');
  expect(create.mock.calls[1][2].conflictToken).toBe('a'.repeat(64));
  expect(create.mock.calls[1][2].requestId).toBe(create.mock.calls[0][2].requestId);
});
it.each(['blocked','review_required'] as const)('GC7 preserves the draft after %s', async status => {
  const {client}=await savedGc7Draft();
  vi.spyOn(client,'confirmCandidate').mockResolvedValueOnce(status==='blocked'
    ? {status,date:'2026-08-26',reason:'Измените время или дату.'}:{status});
  fireEvent.click(screen.getByRole('button',{name:'Проверить и создать тур'}));
  fireEvent.click(screen.getByRole('button',{name:'Да, создать тур'}));
  await waitFor(()=>expect(screen.queryByRole('dialog',{name:'Создать тур из черновика?'})).not.toBeInTheDocument());
  expect(screen.getByLabelText('Ставка за день, USD')).toHaveValue('0');
});
it('GC7 HTTP client uses session auth and rejects malformed confirmation responses', async () => {
  const client=createGoogleConnectionHttpClient();
  const fetcher=vi.fn().mockResolvedValueOnce(reply({status:'created',entryId:'123',groupId:'group'}))
    .mockResolvedValueOnce(reply({status:'created'}));vi.stubGlobal('fetch',fetcher);
  const data={generation:3,version:'b'.repeat(64),requestId:crypto.randomUUID(),conflictToken:null};
  expect((await client.confirmCandidate('account','1',data)).status).toBe('created');
  const [url,init]=fetcher.mock.calls[0];
  expect(String(url)).toContain('/candidates/1/confirm');expect(JSON.parse(init.body)).toEqual(data);
  expect(new Headers(init.headers).get('Authorization')).toBe('Bearer synthetic-miniapp-session');
  await expect(client.confirmCandidate('account','1',data)).rejects.toMatchObject({code:'invalid_response'});
});

async function batchReview() {
  const value=await savedGc7Draft();
  fireEvent.click(screen.getByRole('button',{name:'К списку черновиков'}));
  fireEvent.click(await screen.findByRole('checkbox',{name:/Выбрать Тур из Google/}));
  fireEvent.click(screen.getByRole('button',{name:'Проверить выбранные (1)'}));
  await screen.findByRole('dialog',{name:'Подтвердить выбранные черновики'});
  return value;
}
it('GC8 requires explicit selection and review and reports success per item',async()=>{
  const {client}=await batchReview();
  const batch=vi.spyOn(client,'confirmBatch');
  const dialog=screen.getByRole('dialog',{name:'Подтвердить выбранные черновики'});
  expect(dialog).toHaveTextContent('Ставка за день: 0 USD');
  expect(dialog).toHaveTextContent('Бронь');expect(dialog).toHaveTextContent('Не оплачен');
  expect(batch).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button',{name:'Подтвердить выбранные туры'}));
  await screen.findByText('Тур создан');expect(batch).toHaveBeenCalledTimes(1);
  expect(screen.getByRole('button',{name:'Подтвердить выбранные туры'})).toBeDisabled();
});
it('GC8 retains exact bodies after committed response loss and component interruption',async()=>{
  const {client,view}=await batchReview();
  const original=client.confirmBatch.bind(client);
  const batch=vi.spyOn(client,'confirmBatch').mockImplementationOnce(async(account,items)=>{
    await original(account,items);throw new ApiError('network_error','',0);
  });
  fireEvent.click(screen.getByRole('button',{name:'Подтвердить выбранные туры'}));
  await screen.findByText('Результат неизвестен. Повторите прежний запрос');
  const sent=structuredClone(batch.mock.calls[0][1]);
  view.unmount();mount(client);
  await screen.findByRole('dialog',{name:'Подтвердить выбранные черновики'});
  fireEvent.click(screen.getByRole('button',{name:'Повторить запросы с неизвестным результатом'}));
  await screen.findByText('Тур создан');
  expect(batch.mock.calls[1][1]).toEqual(sent);
});
it('GC8 warning acknowledgement applies only to the reviewed item and requires another click',async()=>{
  const {client}=await batchReview();
  const batch=vi.spyOn(client,'confirmBatch').mockImplementationOnce(async(_account,items)=>({items:items.map(i=>({id:i.id,requestId:i.confirmation.requestId,result:{status:'conflict' as const,date:'2027-02-01',conflictToken:'a'.repeat(64)}}))}));
  fireEvent.click(screen.getByRole('button',{name:'Подтвердить выбранные туры'}));
  await screen.findByText('Нужно подтвердить занятую дату');
  expect(batch).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole('button',{name:/Подтверждаю занятую дату для/}));
  expect(batch).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole('button',{name:'Подтвердить выбранные туры'}));
  await screen.findByText('Тур создан');
  expect(batch.mock.calls[1][1][0].confirmation.conflictToken).toBe('a'.repeat(64));
});
it.each(['blocked','review_required','stale','invalid','unavailable','unknown'] as const)('GC8 shows distinct %s outcome without claiming success',async status=>{
  const {client}=await batchReview();
  vi.spyOn(client,'confirmBatch').mockImplementationOnce(async(_account,items)=>({items:items.map(i=>({id:i.id,requestId:i.confirmation.requestId,
    result:status==='blocked'?{status,date:'2027-02-01',reason:'Пересечение времени'}:{status}}))}));
  fireEvent.click(screen.getByRole('button',{name:'Подтвердить выбранные туры'}));
  await screen.findByText('Обработка завершена. Проверьте результат каждого черновика.');
  expect(screen.queryByText('Тур создан')).not.toBeInTheDocument();
  expect(screen.getByRole('dialog',{name:'Подтвердить выбранные черновики'})).not.toHaveTextContent('Ожидает подтверждения');
});
it('GC8 client binds ordered result IDs and keys and rejects malformed responses',async()=>{
  const items=[{id:'1',confirmation:{generation:3,version:'a'.repeat(64),requestId:crypto.randomUUID(),conflictToken:null}}];
  const fetch=vi.fn().mockResolvedValue(reply({items:[{id:'2',requestId:items[0].confirmation.requestId,result:{status:'created',entryId:'1',groupId:'group'}}]}));
  vi.stubGlobal('fetch',fetch);
  await expect(createGoogleConnectionHttpClient().confirmBatch('opaque/account',items)).rejects.toBeInstanceOf(ApiError);
  expect(fetch.mock.calls[0][0]).toBe('/app/v1/google-calendar/accounts/opaque%2Faccount/candidates/confirm-batch');
  expect(JSON.parse(fetch.mock.calls[0][1].body)).toEqual({items});
});

it('GC8 multiple selection preserves successes and retries only unknown item bodies',async()=>{
  const {client,view}=await savedGc7Draft();
  const detail=await client.candidate('mock-google-account','1',3);
  view.unmount();
  const second={...detail,id:'20',title:'Второй тур',version:'b'.repeat(64)};
  vi.spyOn(client,'candidates').mockResolvedValue({generation:3,candidates:[detail,second],nextCursor:null});
  vi.spyOn(client,'candidate').mockImplementation(async(_account,id)=>id==='20'?second:detail);
  mount(client);
  fireEvent.click(await screen.findByRole('checkbox',{name:/Выбрать Тур из Google/}));
  fireEvent.click(screen.getByRole('checkbox',{name:'Выбрать Второй тур'}));
  fireEvent.click(screen.getByRole('button',{name:'Проверить выбранные (2)'}));
  await screen.findByRole('dialog',{name:'Подтвердить выбранные черновики'});
  const batch=vi.spyOn(client,'confirmBatch').mockImplementationOnce(async(_account,items)=>({items:items.map((i,index)=>({id:i.id,requestId:i.confirmation.requestId,
    result:index===0?{status:'created' as const,entryId:'9001',groupId:'group'}:{status:'unknown' as const}}))}))
    .mockImplementationOnce(async(_account,items)=>({items:items.map(i=>({id:i.id,requestId:i.confirmation.requestId,result:{status:'created' as const,entryId:'9002',groupId:'group2'}}))}));
  fireEvent.click(screen.getByRole('button',{name:'Подтвердить выбранные туры'}));
  await screen.findByText('Результат неизвестен. Повторите прежний запрос');
  expect(screen.getByText('Тур создан')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button',{name:'Повторить запросы с неизвестным результатом'}));
  await waitFor(()=>expect(screen.getAllByText('Тур создан')).toHaveLength(2));
  expect(batch.mock.calls[1][1]).toEqual([batch.mock.calls[0][1][1]]);
});

const sourceAccount = 'mock-google-account';
const openSources = async () => {
  const entry = await screen.findByRole('button', {name: 'Изменения в связанных турах'});
  await waitFor(() => expect(screen.getByRole('button', {name:'Обновить статус'})).toBeEnabled());
  await act(async () => { fireEvent.click(entry); });
};
const sourceList = () => screen.getByRole('region', {name: 'Связанные туры Google'});
const reviewPanel = () => screen.getByRole('region', {name: 'Обзор изменений'});
const withSourceClient = (sourceClient = createGoogleSourceMockClient(), onSourceApplied = vi.fn(async () => {})) => {
  const client = createGoogleConnectionMockClient('connected');
  const view = <GoogleCalendarConnection client={client} sourceClient={sourceClient} enabled onSourceApplied={onSourceApplied} />;
  return {...render(view), client, sourceClient, onSourceApplied, view};
};
function deferred<T>() {
  let resolve!: (value: T) => void;
  return {promise: new Promise<T>(r => { resolve = r; }), resolve};
}
const row = (id: string, title: string): GoogleLinkedSourcePage['items'][number] =>
  ({id, title, state:'changed', baselineKnown:true, hasDifferences:true, sourceRemoved:false});
const page = (items: GoogleLinkedSourcePage['items'], nextCursor: string | null = null, generation = 1) =>
  ({generation, items, nextCursor});
const openDemoReview = async () => {
  await openSources();
  fireEvent.click(await screen.findByRole('button', {name: 'Обзорная экскурсия'}));
  await within(reviewPanel()).findByRole('checkbox', {name:'Название'});
};
const pickTitle = () => {
  fireEvent.click(within(reviewPanel()).getByRole('checkbox', {name:'Название'}));
  fireEvent.click(within(reviewPanel()).getByRole('button', {name:'Проверить выбранные изменения'}));
  return within(reviewPanel()).getByRole('button', {name:'Применить выбранное'});
};

it('GC9 discovery pages explicitly, deduplicates by selector and replaces the chain on refresh', async () => {
  const source = createGoogleSourceMockClient();
  const more = deferred<GoogleLinkedSourcePage>();
  const list = vi.spyOn(source,'listLinkedSources')
    .mockResolvedValueOnce(page([row('1','Первый тур')], 'opaque/+='))
    .mockReturnValueOnce(more.promise)
    .mockResolvedValueOnce(page([]));
  const review = vi.spyOn(source,'review');
  const apply = vi.spyOn(source,'apply');
  withSourceClient(source);
  const entry = await screen.findByRole('button', {name:'Изменения в связанных турах'});
  expect(list).not.toHaveBeenCalled();
  fireEvent.click(entry);
  const loadMore = await within(sourceList()).findByRole('button',{name:'Показать ещё'});
  fireEvent.click(loadMore);
  fireEvent.click(loadMore);
  expect(list).toHaveBeenCalledTimes(2);
  expect(list).toHaveBeenLastCalledWith(sourceAccount,1,expect.objectContaining({cursor:'opaque/+='}));
  await act(async () => more.resolve(page([row('1','Первый тур обновлён'),row('2','Второй тур')])));
  expect(within(sourceList()).getAllByRole('button',{name:/Первый тур/})).toHaveLength(1);
  expect(within(sourceList()).getByRole('button',{name:'Первый тур обновлён'})).toBeVisible();
  expect(within(sourceList()).getByRole('button',{name:'Второй тур'})).toBeVisible();
  expect(within(sourceList()).queryByRole('button',{name:'Показать ещё'})).not.toBeInTheDocument();
  fireEvent.click(within(sourceList()).getByRole('button',{name:'Обновить список'}));
  await screen.findByText('Связанных туров пока нет.');
  expect(screen.queryByText('Второй тур')).not.toBeInTheDocument();
  expect(list).toHaveBeenLastCalledWith(sourceAccount,1,expect.objectContaining({cursor:undefined}));
  expect(review).not.toHaveBeenCalled();
  expect(apply).not.toHaveBeenCalled();
});

it('GC9 resets pages across account and generation changes and ignores obsolete responses', async () => {
  const source = createGoogleSourceMockClient();
  const oldPage = deferred<GoogleLinkedSourcePage>();
  const oldReview = deferred<GoogleSourceReview>();
  const lateReview = await source.review(sourceAccount,'101',1);
  const list = vi.spyOn(source,'listLinkedSources')
    .mockReturnValueOnce(oldPage.promise)
    .mockResolvedValueOnce(page([row('101','Другой тур')],null,2))
    .mockResolvedValueOnce(page([],null,3));
  const review = vi.spyOn(source,'review').mockReturnValueOnce(oldReview.promise);
  const connection = createGoogleConnectionMockClient('connected');
  const entries = [
    {accountId:sourceAccount,status:'connected' as const,ready:true,generation:1},
    {accountId:'secondary',status:'connected' as const,ready:true,generation:2},
  ];
  vi.spyOn(connection,'status').mockImplementation(async () => ({connections:entries.map(c=>({...c}))}));
  vi.spyOn(connection,'calendars').mockResolvedValue({generation:1,calendars:[]});
  render(<GoogleCalendarConnection client={connection} sourceClient={source} enabled />);
  await openSources();
  const second = await screen.findByRole('button',{name:'Аккаунт 2'});
  await waitFor(() => expect(second).toBeEnabled());
  await act(async () => { fireEvent.click(second); });
  expect(list.mock.calls[0][2]?.signal?.aborted).toBe(true);
  expect(screen.getByRole('button',{name:'Изменения в связанных турах'})).toHaveAttribute('aria-expanded','false');
  await openSources();
  fireEvent.click(await screen.findByRole('button',{name:'Другой тур'}));
  expect(review).toHaveBeenCalledWith('secondary','101',2,expect.any(AbortSignal));
  await act(async () => oldPage.resolve(page([row('102','Устаревшая страница')])));
  expect(screen.queryByText('Устаревшая страница')).not.toBeInTheDocument();
  entries[1].generation = 3;
  const refreshStatus = await screen.findByRole('button',{name:'Обновить статус'});
  await act(async () => { fireEvent.click(refreshStatus); });
  await waitFor(() => expect(review.mock.calls[0][3]?.aborted).toBe(true));
  await act(async () => oldReview.resolve(lateReview));
  expect(screen.queryByRole('region',{name:'Обзор изменений'})).not.toBeInTheDocument();
  await openSources();
  await screen.findByText('Связанных туров пока нет.');
  expect(list).toHaveBeenLastCalledWith('secondary',3,expect.objectContaining({cursor:undefined}));
});

it('GC9 compares Google, local and baseline values and confirms a partial apply once', async () => {
  const source = createGoogleSourceMockClient();
  const initial = await source.review(sourceAccount,'101',1);
  initial.localTours[0].title = 'Локальная правка';
  initial.currentSource!.city = 'Бухара';
  initial.changes!.push({field:'city',before:'Самарканд',after:'Бухара'});
  initial.currentSource!.startTime = '12:00'; initial.currentSource!.endTime = '13:00'; initial.currentSource!.allDay = false;
  initial.changes!.push({field:'startTime',before:null,after:'12:00'});
  const updated: GoogleSourceReview = {
    ...structuredClone(initial), version:'d'.repeat(64), changes:initial.changes!.filter(c=>c.field !== 'title'),
  };
  updated.localTours[0].title = initial.currentSource!.title;
  updated.baseline!.title = initial.currentSource!.title;
  const read = vi.spyOn(source,'review').mockResolvedValueOnce(initial).mockResolvedValueOnce(initial).mockResolvedValueOnce(updated);
  const list = vi.spyOn(source,'listLinkedSources');
  const response = deferred<GoogleSourceApplyOutcome>();
  const apply = vi.spyOn(source,'apply').mockReturnValueOnce(response.promise);
  const {onSourceApplied} = withSourceClient(source);
  await openDemoReview();
  const section = within(reviewPanel());
  expect(section.getByText(/Локальная правка/)).toHaveTextContent(/Сейчас в Guide OS:/);
  expect(section.getByText(/Вечерняя обзорная экскурсия/)).toHaveTextContent(/Сейчас в Google:/);
  expect(section.getAllByText('Ранее в Google:')).toHaveLength(3);
  expect(section.getByRole('checkbox',{name:'Название'})).not.toBeChecked();
  expect(section.getByRole('checkbox',{name:'Даты и время'})).not.toBeChecked();
  expect(section.queryByRole('checkbox',{name:/Оплата|Доход|Время начала/})).not.toBeInTheDocument();
  fireEvent.click(section.getByRole('button',{name:'Обновить обзор'}));
  await section.findByRole('checkbox',{name:'Название'});
  expect(apply).not.toHaveBeenCalled();
  const confirm = pickTitle();
  expect(section.getByRole('group',{name:'Подтверждение изменений'})).toHaveTextContent('Название: Вечерняя обзорная экскурсия');
  expect(apply).not.toHaveBeenCalled();
  fireEvent.click(confirm);
  fireEvent.click(confirm);
  expect(apply).toHaveBeenCalledTimes(1);
  expect(apply.mock.calls[0][0].body.groups).toEqual(['title']);
  await act(async () => response.resolve({status:'applied',entryId:'9101',groupId:'fixture'}));
  await screen.findByText('Выбранные изменения применены.');
  expect(onSourceApplied).toHaveBeenCalledTimes(1);
  expect(list).toHaveBeenCalledTimes(2);
  expect(read).toHaveBeenCalledTimes(3);
  expect(await section.findByRole('checkbox',{name:'Город'})).not.toBeChecked();
  expect(section.queryByRole('checkbox',{name:'Название'})).not.toBeInTheDocument();
});

it('GC9 retains unknown outcome across settings unmount and retries the exact object once', async () => {
  const source = createGoogleSourceMockClient();
  const apply = vi.spyOn(source,'apply')
    .mockResolvedValueOnce({status:'unknown',code:'synthetic_response_loss'})
    .mockResolvedValueOnce({status:'applied',entryId:'9101',groupId:'fixture'});
  const {unmount,view} = withSourceClient(source);
  await openDemoReview();
  fireEvent.click(pickTitle());
  await screen.findByText(/Результат неизвестен/);
  expect(within(reviewPanel()).getByRole('checkbox',{name:'Название'})).toBeDisabled();
  const original = apply.mock.calls[0][0];
  unmount(); render(view);
  const retry = await screen.findByRole('button',{name:'Повторить ту же команду'});
  fireEvent.click(retry); fireEvent.click(retry);
  expect(apply).toHaveBeenCalledTimes(2);
  expect(apply.mock.calls[1][0]).toBe(original);
  await screen.findByText('Выбранные изменения применены.');
});

it('GC9 retires retry on session change and the transport checks the session at dispatch', async () => {
  const source = createGoogleSourceMockClient();
  const apply = vi.spyOn(source,'apply').mockResolvedValueOnce({status:'unknown',code:'synthetic_response_loss'});
  withSourceClient(source);
  await openDemoReview();
  fireEvent.click(pickTitle());
  const retry = await screen.findByRole('button',{name:'Повторить ту же команду'});
  const fetch = vi.fn();
  vi.stubGlobal('fetch',fetch);
  const request = createGoogleSourceHttpClient().apply(apply.mock.calls[0][0],undefined,getGoogleSourceSession());
  act(() => __testSetSessionToken('replacement-session'));
  expect(retry).not.toBeInTheDocument();
  fireEvent.click(retry);
  expect(apply).toHaveBeenCalledTimes(1);
  await expect(request).resolves.toMatchObject({status:'rejected',code:'source_session_changed'});
  expect(fetch).not.toHaveBeenCalled();
});

it('GC9 requests explicit acknowledgement using the exact warned selection and token', async () => {
  const source = createGoogleSourceMockClient();
  const token = 'b'.repeat(64);
  const apply = vi.spyOn(source,'apply')
    .mockResolvedValueOnce({status:'rejected',code:'conflict_ack_required',httpStatus:409,
      details:{status:'conflict',date:'2027-02-01',conflictToken:token}})
    .mockResolvedValueOnce({status:'applied',entryId:'9101',groupId:'fixture'});
  withSourceClient(source);
  await openDemoReview();
  fireEvent.click(pickTitle());
  await screen.findByText(/2027-02-01 уже занята/);
  const acknowledge = await screen.findByRole('button',{name:'Подтвердить занятую дату и применить'});
  await waitFor(() => expect(acknowledge).toBeEnabled());
  expect(apply).toHaveBeenCalledTimes(1);
  expect(screen.queryByText(token)).not.toBeInTheDocument();
  fireEvent.click(acknowledge);
  const [first,second] = apply.mock.calls.map(([command])=>command.body);
  expect(second).toMatchObject({groups:first.groups,version:first.version,generation:first.generation,conflictToken:token});
  expect(second.commandKey).not.toBe(first.commandKey);
  await screen.findByText('Выбранные изменения применены.');
});

it.each([
  ['candidate_stale', null, /Данные устарели/],
  ['calendar_conflict', {status:'blocked',date:'2027-02-01',reason:'private'}, /блокирующий конфликт/],
] as const)('GC9 handles definitive %s without offering a retry or acknowledgement',async(code,details,message)=>{
  const source = createGoogleSourceMockClient();
  const apply = vi.spyOn(source,'apply').mockResolvedValueOnce({status:'rejected',code,httpStatus:409,details});
  withSourceClient(source);
  await openDemoReview();
  fireEvent.click(pickTitle());
  await screen.findByText(message);
  expect(screen.queryByText('private')).not.toBeInTheDocument();
  expect(screen.queryByRole('button',{name:/Повторить ту же команду|Подтвердить занятую дату/})).not.toBeInTheDocument();
  fireEvent.click(within(reviewPanel()).getByRole('button',{name:'Обновить обзор'}));
  await within(reviewPanel()).findByRole('checkbox',{name:'Название'});
  expect(apply).toHaveBeenCalledTimes(1);
});

it.each(['removed','unknown','interval','multirow'] as const)('GC9 shows %s review without selectable mutations',async state=>{
  const source = createGoogleSourceMockClient();
  const review = await source.review(sourceAccount,state==='removed'?'103':state==='unknown'?'104':'101',1);
  if (state === 'interval') review.currentSource!.requiresManualCorrection = true;
  if (state === 'multirow') review.localTours.push({...review.localTours[0],id:9999});
  vi.spyOn(source,'review').mockResolvedValueOnce(review);
  const apply = vi.spyOn(source,'apply');
  withSourceClient(source);
  await openSources();
  fireEvent.click(await screen.findByRole('button',{name:
    state==='removed'?'Поездка в Бухару':state==='unknown'?'Встреча у музея':'Обзорная экскурсия'}));
  const panel = within(reviewPanel());
  await panel.findByText({
    removed:/Источник удалён из Google/,unknown:/Исходная версия неизвестна/,
    interval:/Интервал Google нельзя применить/,multirow:/Структура связанного тура/,
  }[state]);
  expect(panel.queryByRole('checkbox')).not.toBeInTheDocument();
  expect(panel.queryByRole('button',{name:/Применить выбранное/})).not.toBeInTheDocument();
  if (state === 'unknown') expect(panel.queryByText('Ранее в Google:')).not.toBeInTheDocument();
  expect(apply).not.toHaveBeenCalled();
});

it('GC9 shows retry only on the original account and keeps an unresolved command across account changes', async () => {
  const source = createGoogleSourceMockClient();
  const apply = vi.spyOn(source,'apply').mockResolvedValue({status:'unknown',code:'synthetic_response_loss'});
  const connection = createGoogleConnectionMockClient('connected');
  vi.spyOn(connection,'status').mockResolvedValue({connections:[
    {accountId:sourceAccount,status:'connected',ready:true,generation:1},
    {accountId:'other-google-account',status:'connected',ready:true,generation:1},
  ]});
  vi.spyOn(connection,'calendars').mockResolvedValue({generation:1,calendars:[]});
  render(<GoogleCalendarConnection client={connection} sourceClient={source} enabled />);
  await openDemoReview();
  fireEvent.click(pickTitle());
  const retry = await screen.findByRole('button',{name:'Повторить ту же команду'});
  await act(async () => { fireEvent.click(screen.getByRole('button',{name:'Аккаунт 2'})); });
  await screen.findByText(/Вернитесь к подключению/);
  expect(screen.queryByRole('button',{name:'Повторить ту же команду'})).not.toBeInTheDocument();
  fireEvent.click(retry);
  expect(apply).toHaveBeenCalledTimes(1);
  await act(async () => { fireEvent.click(screen.getByRole('button',{name:'Аккаунт 1'})); });
  fireEvent.click(await screen.findByRole('button',{name:'Повторить ту же команду'}));
  await screen.findByText(/Результат неизвестен/);
  expect(apply).toHaveBeenCalledTimes(2);
  expect(apply.mock.calls[1][0]).toBe(apply.mock.calls[0][0]);
});

it.each([
  ['recovery_required',409,'Подключение требует восстановления.'],
  ['reauthorization_required',409,'Разрешение Google недействительно. Подключите Google заново.'],
  ['internal_error',500,'Не удалось выполнить запрос. Проверьте соединение и повторите.'],
] as const)('GC9 renders safe listing error %s without an empty fallback',async(code,status,message)=>{
  const source = createGoogleSourceMockClient();
  vi.spyOn(source,'listLinkedSources').mockRejectedValueOnce(new ApiError(code,'private upstream body',status));
  withSourceClient(source);
  await openSources();
  expect(await within(sourceList()).findByRole('alert')).toHaveTextContent(message);
  expect(screen.queryByText('private upstream body')).not.toBeInTheDocument();
  expect(screen.queryByText('Связанных туров пока нет.')).not.toBeInTheDocument();
});
