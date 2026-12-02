import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import {
  __testClearSession, __testSetSessionToken, createGoogleConnectionHttpClient, createGoogleConnectionMockClient,
  createGoogleSourceCommand, createGoogleSourceMockClient, getGoogleSourceSession,
  type GoogleDeletionOutcome,
} from '@/api/httpClient';
import { mockClient } from '@/api/mock/store';
import { GoogleCalendarConnection } from '@/features/settings/GoogleCalendarConnection';

const prefix = '/app/v1/google-calendar';
const account = { accountId: 'stored/account + #?', status: 'disconnected' as const, generation: 7 };
const reply = (data: unknown) => Response.json({ data, meta: { request_id: 'synthetic-request' } });
const refusal = (code: string, status: number) => Response.json({
  error: { code, message: 'synthetic', details: {} }, meta: { request_id: 'synthetic-request' },
}, { status });
const api = createGoogleConnectionHttpClient;

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}

function stubFetch() {
  const fetch = vi.fn<typeof globalThis.fetch>();
  vi.stubGlobal('fetch', fetch);
  return fetch;
}

beforeEach(() => { __testSetSessionToken('synthetic-session'); });
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  __testClearSession();
});

it('uses the authenticated metadata route and preserves the opaque selector', async () => {
  const fetch = stubFetch().mockResolvedValueOnce(reply({ accounts: [account] }));
  await expect(api().deletionAccounts()).resolves.toEqual({ accounts: [account] });
  const [[url, init]] = fetch.mock.calls;
  expect(url).toBe(prefix + '/integration-data/accounts');
  expect(init?.body).toBeUndefined();
  expect(init?.cache).toBe('no-store');
  expect(new Headers(init?.headers).get('Authorization')).toBe('Bearer synthetic-session');
  fetch.mockResolvedValueOnce(reply({ accounts: [] }));
  await expect(api().deletionAccounts()).resolves.toEqual({ accounts: [] });
});

it.each([
  null,
  { accounts: [], extra: true },
  { accounts: [account, account] },
  { accounts: [{ ...account, ready: true }] },
  { accounts: [{ ...account, status: 'reauthorization_required' }] },
  { accounts: [{ ...account, generation: '7' }] },
  { accounts: [{ ...account, generation: Number.MAX_SAFE_INTEGER + 1 }] },
  { accounts: [{ ...account, accountId: '..' }] },
  { accounts: [{ ...account, accountId: ' padded' }] },
])('fails closed for invalid discovery data %#', async value => {
  stubFetch().mockResolvedValue(reply(value));
  await expect(api().deletionAccounts()).rejects.toMatchObject({ code: 'invalid_response' });
});

it('preserves structured discovery errors and lets callers cancel', async () => {
  const fetch = stubFetch().mockResolvedValueOnce(refusal('forbidden', 403));
  await expect(api().deletionAccounts()).rejects.toMatchObject({ code: 'forbidden', status: 403 });
  fetch.mockImplementationOnce((_input, init) => new Promise((_resolve, reject) => {
    init?.signal?.addEventListener('abort', () => reject(new DOMException('Cancelled', 'AbortError')));
  }));
  const controller = new AbortController();
  const pending = api().deletionAccounts(controller.signal);
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
  controller.abort();
  await expect(pending).rejects.toMatchObject({ name: 'AbortError' });
});

it('posts the exact selector and generation with no owner or idempotency replay', async () => {
  const fetch = stubFetch().mockResolvedValueOnce(reply({}));
  await expect(api().deleteIntegrationData(account.accountId, account.generation, getGoogleSourceSession()))
    .resolves.toEqual({ status: 'deleted' });
  expect(fetch).toHaveBeenCalledTimes(1);
  const [[url, init]] = fetch.mock.calls;
  expect(url).toBe(prefix + '/accounts/stored%2Faccount%20%2B%20%23%3F/delete-integration-data');
  expect(init).toMatchObject({ method: 'POST', body: '{"generation":7}', redirect: 'error', cache: 'no-store' });
  const sentHeaders = new Headers(init?.headers);
  expect(sentHeaders.get('Authorization')).toBe('Bearer synthetic-session');
  expect(sentHeaders.get('Idempotency-Key')).toBeNull();
});

it.each([['auth_required', 401], ['forbidden', 403], ['connection_unavailable', 409]] as const)(
  'never automatically repeats a deletion rejected with %s', async (code, status) => {
    const fetch = stubFetch().mockResolvedValueOnce(refusal(code, status));
    await expect(api().deleteIntegrationData(account.accountId, 7, getGoogleSourceSession()))
      .resolves.toEqual({ status: 'rejected', code, httpStatus: status });
    expect(fetch).toHaveBeenCalledTimes(1);
  });

it.each([
  () => reply({ deleted: true }),
  () => Response.json({ data: {} }),
  () => new Response('invalid JSON', { status: 200 }),
  () => refusal('internal_error', 500),
])('treats an untrustworthy mutation response as unknown %#', async response => {
  const fetch = stubFetch().mockResolvedValueOnce(response());
  await expect(api().deleteIntegrationData(account.accountId, 7, getGoogleSourceSession()))
    .resolves.toEqual({ status: 'unknown' });
  expect(fetch).toHaveBeenCalledTimes(1);
});

it('treats timeout and network failure as unknown without retry', async () => {
  vi.useFakeTimers();
  const fetch = stubFetch().mockRejectedValueOnce(new TypeError('offline'))
    .mockImplementationOnce((_input, init) => new Promise((_resolve, reject) => {
      init?.signal?.addEventListener('abort', () => reject(new DOMException('Timed out', 'AbortError')));
    }));
  const client = api();
  const session = getGoogleSourceSession();
  await expect(client.deleteIntegrationData(account.accountId, 7, session)).resolves.toEqual({ status: 'unknown' });
  const pending = client.deleteIntegrationData(account.accountId, 7, session);
  await vi.advanceTimersByTimeAsync(30_000);
  await expect(pending).resolves.toEqual({ status: 'unknown' });
  expect(fetch).toHaveBeenCalledTimes(2);
});

it('rejects invalid deletion evidence and never dispatches an old selection under a new session', async () => {
  const fetch = stubFetch();
  const client = api();
  const session = getGoogleSourceSession();
  await expect(client.deleteIntegrationData(account.accountId, 0, session))
    .resolves.toMatchObject({ status: 'rejected', code: 'validation_error' });
  const pending = client.deleteIntegrationData(account.accountId, 7, session);
  __testSetSessionToken('replacement-session');
  await expect(pending).resolves.toMatchObject({ status: 'rejected', code: 'source_session_changed' });
  expect(fetch).not.toHaveBeenCalled();
});

const open = () => fireEvent.click(screen.getByRole('button', { name: 'Удалить данные интеграции' }));
const choose = async () => fireEvent.click(await screen.findByRole('button', { name: 'Выбрать аккаунт 1 для удаления' }));
const confirm = () => screen.getByRole('button', { name: 'Да, удалить данные' });

it('shows a disconnected account with Google off, supports cancel, then deletes once and preserves tours', async () => {
  const client = createGoogleConnectionMockClient('disabled');
  const status = vi.spyOn(client, 'status');
  const list = vi.spyOn(client, 'deletionAccounts');
  const remove = vi.spyOn(client, 'deleteIntegrationData');
  const tours = structuredClone(await mockClient.listEntries());
  expect(tours.length).toBeGreaterThan(0);
  render(<GoogleCalendarConnection client={client} enabled={false} />);
  expect(screen.getByText('Интеграция Google Calendar отключена.')).toBeInTheDocument();
  expect(list).not.toHaveBeenCalled();
  open();
  await screen.findByText(/Отключён локально/);
  await choose();
  const dialog = screen.getByRole('dialog', { name: 'Удалить данные Google Calendar?' });
  expect(dialog).toHaveTextContent(/черновики.*история импорта/);
  expect(dialog).toHaveTextContent(/скопированные из Google.*дубликаты/);
  expect(dialog).toHaveTextContent(/Разрешения в Google Account останутся/);
  expect(dialog).toHaveTextContent(/резервные копии.*квитанции/);
  fireEvent.click(within(dialog).getByRole('button', { name: 'Отмена' }));
  expect(remove).not.toHaveBeenCalled();
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  await choose();
  const button = confirm();
  fireEvent.click(button);
  fireEvent.click(button);
  await screen.findByText('Нет аккаунтов с данными для удаления.');
  expect(screen.getByText(/Данные интеграции удалены/)).toBeInTheDocument();
  expect(status).not.toHaveBeenCalled();
  expect(remove).toHaveBeenCalledTimes(1);
  expect(list).toHaveBeenCalledTimes(2);
  expect(await mockClient.listEntries()).toEqual(tours);
});

it('clears connection and source mock receipts when an enabled account is deleted', async () => {
  const client = createGoogleConnectionMockClient('connected');
  const sources = createGoogleSourceMockClient(undefined, undefined, undefined, client);
  const page = await sources.listLinkedSources('mock-google-account', 1);
  const review = await sources.review('mock-google-account', page.items[0].id, 1);
  const command = createGoogleSourceCommand('mock-google-account', review, ['title']);
  await expect(sources.apply(command)).resolves.toMatchObject({ status: 'applied' });
  const status = vi.spyOn(client, 'status');
  render(<GoogleCalendarConnection client={client} sourceClient={sources} enabled />);
  await screen.findByText('Подключено');
  open();
  await choose();
  fireEvent.click(confirm());
  await screen.findByText('Нет аккаунтов с данными для удаления.');
  await screen.findByText('Google Calendar не подключён.');
  expect(status).toHaveBeenCalledTimes(2);
  await expect(sources.apply(command)).resolves.toMatchObject({ status: 'rejected' });
  await client.start();
  const { connections: [reconnected] } = await client.status();
  await expect(sources.listLinkedSources(reconnected.accountId, reconnected.generation))
    .resolves.toMatchObject({ items: [] });
});

it.each<GoogleDeletionOutcome>([
  { status: 'unknown' },
  { status: 'rejected', code: 'connection_unavailable', httpStatus: 409 },
])('refreshes and demands a new explicit selection when the account remains after %j', async outcome => {
  const client = createGoogleConnectionMockClient('disabled');
  const refresh = deferred<{ accounts: [typeof account] }>();
  vi.spyOn(client, 'deletionAccounts').mockResolvedValueOnce({ accounts: [account] }).mockReturnValueOnce(refresh.promise);
  const remove = vi.spyOn(client, 'deleteIntegrationData').mockResolvedValueOnce(outcome).mockResolvedValueOnce({ status: 'deleted' });
  render(<GoogleCalendarConnection client={client} enabled={false} />);
  open();
  await choose();
  fireEvent.click(confirm());
  await screen.findByText(outcome.status === 'unknown' ? /Не удалось подтвердить результат/ : /Аккаунт изменился/);
  expect(screen.getByText('Загрузка данных аккаунтов…')).toBeInTheDocument();
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: /Выбрать аккаунт/ })).not.toBeInTheDocument();
  await act(async () => refresh.resolve({ accounts: [{ ...account, generation: 8 }] }));
  await screen.findByText(/Аккаунт по-прежнему в списке/);
  expect(remove).toHaveBeenCalledTimes(1);
  expect(screen.queryByText(/Данные интеграции удалены/)).not.toBeInTheDocument();
  await choose();
  fireEvent.click(confirm());
  await screen.findByText(/Данные интеграции удалены/);
  expect(remove.mock.calls.map(call => call[1])).toEqual([7, 8]);
});

it('reports an absent account after an uncertain request without claiming success', async () => {
  const client = createGoogleConnectionMockClient('disabled');
  vi.spyOn(client, 'deletionAccounts').mockResolvedValueOnce({ accounts: [account] }).mockResolvedValueOnce({ accounts: [] });
  const remove = vi.spyOn(client, 'deleteIntegrationData').mockResolvedValueOnce({ status: 'unknown' });
  render(<GoogleCalendarConnection client={client} enabled={false} />);
  open();
  await choose();
  fireEvent.click(confirm());
  await screen.findByText(/Это не подтверждает, что его удалил этот запрос/);
  expect(screen.queryByText(/Данные интеграции удалены/)).not.toBeInTheDocument();
  expect(remove).toHaveBeenCalledTimes(1);
});

it('separates discovery failure from an empty list and allows a fresh read', async () => {
  const client = createGoogleConnectionMockClient('disabled');
  vi.spyOn(client, 'deletionAccounts').mockRejectedValueOnce(new TypeError('offline'));
  render(<GoogleCalendarConnection client={client} enabled={false} />);
  open();
  await screen.findByText(/Не удалось загрузить список аккаунтов/);
  expect(screen.queryByText(/Нет аккаунтов/)).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Обновить список аккаунтов' }));
  await screen.findByText(/Отключён локально/);
});

it('discards late discovery and invalidates an open confirmation when the session changes', async () => {
  const client = createGoogleConnectionMockClient('disabled');
  const late = deferred<{ accounts: [typeof account] }>();
  const list = vi.spyOn(client, 'deletionAccounts').mockReturnValueOnce(late.promise);
  const remove = vi.spyOn(client, 'deleteIntegrationData');
  render(<GoogleCalendarConnection client={client} enabled={false} />);
  open();
  act(() => __testSetSessionToken('replacement-session'));
  expect(list.mock.calls[0][0]?.aborted).toBe(true);
  await act(async () => late.resolve({ accounts: [account] }));
  expect(screen.queryByRole('button', { name: /Выбрать аккаунт/ })).not.toBeInTheDocument();
  open();
  await choose();
  const oldConfirmation = confirm();
  act(() => __testSetSessionToken('third-session'));
  expect(oldConfirmation).not.toBeInTheDocument();
  fireEvent.click(oldConfirmation);
  expect(remove).not.toHaveBeenCalled();
});

it('ignores a deletion response after the initiating session is replaced', async () => {
  const client = createGoogleConnectionMockClient('disabled');
  const late = deferred<GoogleDeletionOutcome>();
  const list = vi.spyOn(client, 'deletionAccounts');
  const remove = vi.spyOn(client, 'deleteIntegrationData').mockReturnValueOnce(late.promise);
  render(<GoogleCalendarConnection client={client} enabled={false} />);
  open();
  await choose();
  fireEvent.click(confirm());
  act(() => __testSetSessionToken('replacement-session'));
  expect(remove.mock.calls[0][3]?.aborted).toBe(true);
  await act(async () => late.resolve({ status: 'deleted' }));
  expect(screen.queryByText(/Данные интеграции удалены/)).not.toBeInTheDocument();
  expect(list).toHaveBeenCalledTimes(1);
});
