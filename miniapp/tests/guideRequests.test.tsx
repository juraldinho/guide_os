import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { guideOsClient } from '@/api/createClient';
import { __testClearSession, __testSetSessionToken, ApiError, createHttpClient } from '@/api/httpClient';
import { buildMockGuideRequests } from '@/api/mock/data';
import { __resetMockStore } from '@/api/mock/store';
import type { GuideRequest } from '@/api/types';
import { ToastProvider } from '@/components/ui/Toast';
import { CalendarProvider } from '@/features/calendar/CalendarContext';
import { GuideOperatorPage } from '@/features/guideOperator/GuideOperatorPage';
import { GuideRequestsSection } from '@/features/guideOperator/GuideRequestsSection';
import {
  averagePerDay,
  canRespond,
  canWithdraw,
  formatDates,
  requestStatus,
} from '@/features/guideOperator/guideRequestFormat';
import { t } from '@/i18n/strings';

const OPEN = 'gxr_open_01';
const ACTIVE = 'gxr_active_01';
const CLOSED = 'gxr_closed_01';
const UUID_V4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

function renderSection() {
  return render(
    <ToastProvider>
      <GuideRequestsSection refreshKey="" />
    </ToastProvider>,
  );
}

function renderPage() {
  return render(
    <ToastProvider>
      <CalendarProvider>
        <GuideOperatorPage />
      </CalendarProvider>
    </ToastProvider>,
  );
}

async function openRequest(id: string) {
  renderSection();
  fireEvent.click(await screen.findByTestId(`go-request-${id}`));
  await screen.findByTestId('go-request-detail');
}

async function openForm() {
  await openRequest(OPEN);
  fireEvent.click(screen.getByTestId('go-request-respond'));
}

const sendButton = () => screen.getByTestId('go-request-send') as HTMLButtonElement;
const result = () => screen.getByTestId('go-request-result').textContent;
const typePrice = (value: string) =>
  fireEvent.change(screen.getByTestId('go-request-price'), { target: { value } });
const chooseCounter = () =>
  fireEvent.click(screen.getByLabelText(t.guideRequestChoiceCounter));
const statusOf = (id: string) =>
  within(screen.getByTestId(`go-request-${id}`)).getByTestId(`go-request-status-${id}`)
    .textContent;

const base = (): GuideRequest => buildMockGuideRequests()[0];
const withResponse = (
  state: GuideRequest['myResponse']['state'],
  patch: Partial<GuideRequest> = {},
): GuideRequest => ({
  ...base(),
  ...patch,
  myResponse: {
    state,
    kind: state === 'none' ? null : 'accept_rate',
    totalUsd: state === 'none' ? null : 320,
    averageUsd: state === 'none' ? null : 106.67,
    comment: null,
    at: null,
  },
});

beforeEach(() => {
  __resetMockStore();
  vi.restoreAllMocks();
});

afterEach(() => {
  cleanup();
});

describe('Guide Exchange section visibility', () => {
  it('is not shown at all when the server says the feature is off', async () => {
    const list = vi
      .spyOn(guideOsClient, 'listGuideRequests')
      .mockRejectedValue(new ApiError('integration_unavailable', 'off', 503));
    renderPage();
    await screen.findByTestId('go-calendar-access-section');
    await waitFor(() => expect(list).toHaveBeenCalled());
    expect(screen.queryByTestId('go-requests-section')).toBeNull();
    expect(screen.queryByText(t.guideRequestsTitle)).toBeNull();
    expect(screen.queryByText(t.guideRequestsLoadError)).toBeNull();
  });

  it('is mounted on the Guide Operator page and loads once when the feature is on', async () => {
    const list = vi.spyOn(guideOsClient, 'listGuideRequests');
    renderPage();
    expect(await screen.findByTestId('go-requests-section')).toBeTruthy();
    await screen.findByTestId('go-calendar-access-section');
    expect(list).toHaveBeenCalledTimes(1);
  });

  it.each([
    new ApiError('internal_error', 'boom', 500),
    new ApiError('temporarily_unavailable', 'later', 503),
    new TypeError('offline'),
  ])('shows a message with retry for %s', async (failure) => {
    vi.spyOn(guideOsClient, 'listGuideRequests').mockRejectedValueOnce(failure);
    renderSection();
    const error = await screen.findByTestId('go-requests-error');
    expect(within(error).getByText(t.guideRequestsLoadError)).toBeTruthy();
    fireEvent.click(within(error).getByText(t.retry));
    expect(await screen.findByTestId(`go-request-${OPEN}`)).toBeTruthy();
  });

  it('explains an empty list', async () => {
    vi.spyOn(guideOsClient, 'listGuideRequests').mockResolvedValue([]);
    renderSection();
    expect(await screen.findByTestId('go-requests-empty')).toBeTruthy();
  });
});

describe('Guide Exchange list and detail', () => {
  it('shows company, dates, cities, guide type, pay, deadline and own status on cards', async () => {
    renderSection();
    const card = await screen.findByTestId(`go-request-${OPEN}`);
    const text = card.textContent ?? '';
    for (const part of [
      'Registan Travel',
      '12–14 мая 2027',
      'Самарканд, Бухара, Нурата',
      t.guideOperatorRoleMain,
      '320 $',
      '≈ 107 $ в день',
      t.guideRequestDeadlineShort,
      t.guideRequestStatusOpen,
    ]) {
      expect(text).toContain(part);
    }
    const other = screen.getByTestId(`go-request-${ACTIVE}`).textContent ?? '';
    expect(other).toContain('Гид гастрономического тура');
    expect(other).toContain('90 $ в день');
    expect(other).not.toContain('≈');
    expect(statusOf(ACTIVE)).toBe(t.guideRequestStatusSent);
  });

  it('shows every day of pay and the optional fields in the detail', async () => {
    await openRequest(OPEN);
    const detail = screen.getByTestId('go-request-detail').textContent ?? '';
    expect(screen.getByTestId('go-request-days').querySelectorAll('li')).toHaveLength(3);
    expect(detail).toContain('14 мая120 $');
    expect(detail).toContain('Французский');
    expect(detail).toContain(`${t.guideRequestFieldGroupSize}12`);
    expect(detail).toContain('Группа из Франции');
  });

  it('omits fields that are null', async () => {
    await openRequest(ACTIVE);
    const detail = screen.getByTestId('go-request-detail').textContent ?? '';
    expect(detail).not.toContain(t.guideRequestFieldLanguage);
    expect(detail).not.toContain(t.guideRequestFieldGroupSize);
    expect(detail).not.toContain(t.guideRequestFieldDescription);
    expect(detail).not.toContain('null');
  });

  it('rounds the average to whole dollars and marks it only when not exact', () => {
    expect(averagePerDay(320, 3)).toBe('≈ 107 $');
    expect(averagePerDay(100, 3)).toBe('≈ 33 $');
    expect(averagePerDay(5, 2)).toBe('≈ 3 $');
    expect(averagePerDay(180, 2)).toBe('90 $');
  });

  it('keeps gaps between days visible', () => {
    expect(formatDates(['2027-05-12', '2027-05-13', '2027-05-16'])).toBe('12–13 мая, 16 мая 2027');
    expect(formatDates(['2027-05-31', '2027-06-01'])).toBe('31 мая – 1 июня 2027');
    expect(formatDates(['2027-12-31', '2028-01-01'])).toBe('31 декабря 2027 – 1 января 2028');
  });
});

describe('Guide Exchange responding', () => {
  it("agrees to the company's pay with a trimmed comment", async () => {
    const respond = vi.spyOn(guideOsClient, 'respondToGuideRequest');
    await openForm();
    expect(screen.getByRole('radio', { name: /Принять оплату компании/ })).toBeTruthy();
    expect(result()).toContain('320 $');
    fireEvent.change(screen.getByTestId('go-request-comment'), {
      target: { value: '  Буду рад  ' },
    });
    expect(screen.getByTestId('go-request-comment').getAttribute('maxlength')).toBe('500');
    fireEvent.click(sendButton());
    expect(await screen.findByTestId('go-request-my-response')).toBeTruthy();
    expect(respond).toHaveBeenCalledWith(OPEN, {
      decisionEventId: expect.stringMatching(UUID_V4),
      kind: 'accept_rate',
      totalUsd: 320,
      comment: 'Буду рад',
    });
    expect(statusOf(OPEN)).toBe(t.guideRequestStatusSent);
    expect(screen.queryByTestId('go-request-respond')).toBeNull();
    expect(screen.getByTestId('go-request-withdraw')).toBeTruthy();
  });

  it('takes an own price as a total for the period', async () => {
    const respond = vi.spyOn(guideOsClient, 'respondToGuideRequest');
    await openForm();
    chooseCounter();
    expect(sendButton().disabled).toBe(true);
    typePrice('400');
    expect(result()).toContain('400 $');
    expect(result()).toContain('≈ 133 $');
    fireEvent.click(sendButton());
    await screen.findByTestId('go-request-my-response');
    expect(respond.mock.calls[0][1]).toMatchObject({
      kind: 'counter',
      totalUsd: 400,
      comment: null,
    });
  });

  it('takes an own price per day and shows the resulting total before sending', async () => {
    const respond = vi.spyOn(guideOsClient, 'respondToGuideRequest');
    await openForm();
    chooseCounter();
    fireEvent.click(screen.getByRole('button', { name: t.guideRequestModePerDay }));
    typePrice('150');
    expect(result()).toContain('450 $');
    expect(result()).toContain('150 $ в день');
    expect(result()).not.toContain('≈');
    expect(respond).not.toHaveBeenCalled();
    fireEvent.click(sendButton());
    await screen.findByTestId('go-request-my-response');
    expect(respond.mock.calls[0][1]).toMatchObject({ kind: 'counter', totalUsd: 450 });
  });

  it.each([
    ['0', t.guideRequestPriceInvalid],
    ['1.5', t.guideRequestPriceInvalid],
    ['-10', t.guideRequestPriceInvalid],
    ['abc', t.guideRequestPriceInvalid],
    ['99999999999999999999', t.guideRequestPriceInvalid],
    ['320', t.guideRequestPriceSame],
  ])('does not send the own price %s', async (value, message) => {
    await openForm();
    chooseCounter();
    typePrice(value);
    expect(screen.getByTestId('go-request-price-error').textContent).toBe(message);
    expect(sendButton().disabled).toBe(true);
    expect(screen.queryByTestId('go-request-result')).toBeNull();
  });

  it('withdraws a response and lets the guide respond again', async () => {
    const withdraw = vi.spyOn(guideOsClient, 'withdrawGuideRequestResponse');
    const respond = vi.spyOn(guideOsClient, 'respondToGuideRequest');
    await openRequest(ACTIVE);
    expect(screen.getByTestId('go-request-my-response').textContent).toContain('220 $');
    expect(screen.queryByTestId('go-request-respond')).toBeNull();
    fireEvent.click(screen.getByTestId('go-request-withdraw'));
    fireEvent.click(await screen.findByTestId('go-request-respond'));
    expect(withdraw.mock.calls[0][1].decisionEventId).toMatch(UUID_V4);
    fireEvent.click(sendButton());
    await screen.findByTestId('go-request-my-response');
    expect(respond.mock.calls[0][1].decisionEventId).not.toBe(
      withdraw.mock.calls[0][1].decisionEventId,
    );
    expect(statusOf(ACTIVE)).toBe(t.guideRequestStatusSent);
  });

  it('reuses the decision id when retrying the same action only', async () => {
    const respond = vi
      .spyOn(guideOsClient, 'respondToGuideRequest')
      .mockRejectedValue(new TypeError('offline'));
    await openForm();
    for (let attempt = 1; attempt <= 2; attempt += 1) {
      fireEvent.click(sendButton());
      await waitFor(() => expect(sendButton().disabled).toBe(false));
    }
    expect(screen.getByTestId('go-request-error').textContent).toBe(t.guideRequestErrorNetwork);
    chooseCounter();
    typePrice('500');
    fireEvent.click(sendButton());
    await waitFor(() => expect(respond).toHaveBeenCalledTimes(3));
    const ids = respond.mock.calls.map((call) => call[1].decisionEventId);
    expect(ids[1]).toBe(ids[0]);
    expect(ids[2]).not.toBe(ids[0]);
  });

  it('sends once on a double tap', async () => {
    const respond = vi
      .spyOn(guideOsClient, 'respondToGuideRequest')
      .mockReturnValue(new Promise(() => {}));
    await openForm();
    const button = sendButton();
    fireEvent.click(button);
    fireEvent.click(button);
    expect(respond).toHaveBeenCalledTimes(1);
    expect(sendButton().disabled).toBe(true);
    expect(sendButton().textContent).toBe(t.guideRequestSending);
  });
});

describe('Guide Exchange errors', () => {
  it.each([
    ['request_not_available', 409, t.guideRequestErrorNotAvailable, true],
    ['not_found', 404, t.guideRequestErrorNotFound, true],
    ['response_exists', 409, t.guideRequestErrorExists, true],
    ['not_actionable', 409, t.guideRequestErrorNotActionable, true],
    ['idempotency_conflict', 409, t.guideRequestErrorConflict, false],
    ['unauthenticated', 401, t.guideRequestErrorSession, false],
    ['forbidden', 403, t.guideRequestErrorSession, false],
    ['internal_error', 500, t.guideRequestErrorNetwork, false],
  ])('explains %s', async (code, status, message, refreshes) => {
    vi.spyOn(guideOsClient, 'respondToGuideRequest').mockRejectedValue(
      new ApiError(code, 'raw server text', status),
    );
    const list = vi.spyOn(guideOsClient, 'listGuideRequests');
    await openForm();
    fireEvent.click(sendButton());
    expect(await screen.findByText(message)).toBeTruthy();
    expect(list).toHaveBeenCalledTimes(refreshes ? 2 : 1);
    expect(screen.queryByText('raw server text')).toBeNull();
  });

  it("shows the server's explanation for a validation error", async () => {
    vi.spyOn(guideOsClient, 'respondToGuideRequest').mockRejectedValue(
      new ApiError('validation_error', 'Комментарий не длиннее 500 символов.', 400),
    );
    await openForm();
    fireEvent.click(sendButton());
    expect(await screen.findByText('Комментарий не длиннее 500 символов.')).toBeTruthy();
  });

  it('hides the section when the feature is switched off during an action', async () => {
    await openForm();
    vi.spyOn(guideOsClient, 'respondToGuideRequest').mockRejectedValue(
      new ApiError('integration_unavailable', 'off', 503),
    );
    vi.spyOn(guideOsClient, 'listGuideRequests').mockRejectedValue(
      new ApiError('integration_unavailable', 'off', 503),
    );
    fireEvent.click(sendButton());
    await waitFor(() => expect(screen.queryByTestId('go-requests-section')).toBeNull());
  });

  it.each([
    ['request_not_available', t.guideRequestErrorNotAvailable],
    ['not_found', t.guideRequestErrorNotFound],
  ])('closes a vanished request and keeps the reason visible (%s)', async (code, message) => {
    await openForm();
    vi.spyOn(guideOsClient, 'respondToGuideRequest').mockRejectedValue(
      new ApiError(code, 'raw', 409),
    );
    vi.spyOn(guideOsClient, 'listGuideRequests').mockResolvedValue(
      buildMockGuideRequests().slice(1),
    );
    fireEvent.click(sendButton());
    expect((await screen.findByTestId('go-requests-notice')).textContent).toBe(message);
    expect(screen.queryByTestId('go-request-form')).toBeNull();
    expect(screen.queryByTestId(`go-request-${OPEN}`)).toBeNull();
  });

  it('handles a request that disappeared before it was opened', async () => {
    vi.spyOn(guideOsClient, 'getGuideRequest').mockRejectedValue(
      new ApiError('not_found', 'raw', 404),
    );
    vi.spyOn(guideOsClient, 'listGuideRequests')
      .mockResolvedValueOnce(buildMockGuideRequests())
      .mockResolvedValue(buildMockGuideRequests().slice(1));
    renderSection();
    fireEvent.click(await screen.findByTestId(`go-request-${OPEN}`));
    expect((await screen.findByTestId('go-requests-notice')).textContent).toBe(
      t.guideRequestErrorNotFound,
    );
    expect(screen.queryByTestId('go-request-detail')).toBeNull();
  });
});

describe('Guide Exchange statuses', () => {
  const cases: [string, GuideRequest, string, string | null][] = [
    ['open', withResponse('none'), t.guideRequestStatusOpen, null],
    ['sent', withResponse('active'), t.guideRequestStatusSent, t.guideRequestStatusSentNote],
    [
      'withdrawn',
      withResponse('withdrawn'),
      t.guideRequestStatusWithdrawn,
      t.guideRequestStatusAgainNote,
    ],
    ['lapsed', withResponse('lapsed'), t.guideRequestStatusLapsed, t.guideRequestStatusLapsedNote],
    [
      'guide_selected',
      withResponse('active', { state: 'guide_selected' }),
      t.guideRequestStatusOtherSelected,
      null,
    ],
    [
      'you_selected',
      withResponse('active', { state: 'you_selected', assignmentId: 'a1' }),
      t.guideRequestStatusYouSelected,
      t.guideRequestStatusYouSelectedNote,
    ],
    [
      'filled, chosen',
      withResponse('active', { state: 'closed', closeReason: 'filled', assignmentId: 'a1' }),
      t.guideRequestStatusYouSelected,
      t.guideRequestStatusFilledNote,
    ],
    [
      'filled, not chosen',
      withResponse('active', { state: 'closed', closeReason: 'filled' }),
      t.guideRequestStatusOtherSelected,
      t.guideRequestStatusClosedNote,
    ],
    [
      'cancelled',
      withResponse('active', { state: 'closed', closeReason: 'cancelled' }),
      t.guideRequestStatusCancelled,
      t.guideRequestStatusCancelledNote,
    ],
    [
      'removed',
      withResponse('active', { state: 'closed', closeReason: 'removed' }),
      t.guideRequestStatusRemoved,
      t.guideRequestStatusRemovedNote,
    ],
    [
      'offer_declined',
      withResponse('active', { state: 'closed', closeReason: 'offer_declined' }),
      t.guideRequestStatusDeclined,
      t.guideRequestStatusClosedNote,
    ],
    [
      'offer_withdrawn',
      withResponse('active', { state: 'closed', closeReason: 'offer_withdrawn' }),
      t.guideRequestStatusOfferWithdrawn,
      t.guideRequestStatusOfferWithdrawnNote,
    ],
  ];

  it.each(cases)('says it plainly: %s', async (_name, request, title, note) => {
    expect(requestStatus(request)).toMatchObject({ title, note });
    vi.spyOn(guideOsClient, 'listGuideRequests').mockResolvedValue([request]);
    renderSection();
    const card = await screen.findByTestId(`go-request-${request.recipientId}`);
    expect(statusOf(request.recipientId)).toBe(title);
    if (note) expect(card.textContent).toContain(note);
  });

  it('offers only the actions the server would accept', () => {
    expect(canRespond(withResponse('none'))).toBe(true);
    expect(canRespond(withResponse('withdrawn'))).toBe(true);
    expect(canRespond(withResponse('lapsed'))).toBe(true);
    expect(canRespond(withResponse('active'))).toBe(false);
    expect(canRespond(withResponse('none', { state: 'guide_selected' }))).toBe(false);
    expect(canWithdraw(withResponse('active'))).toBe(true);
    expect(canWithdraw(withResponse('active', { state: 'guide_selected' }))).toBe(true);
    expect(canWithdraw(withResponse('active', { state: 'you_selected' }))).toBe(false);
    expect(canWithdraw(withResponse('active', { state: 'closed' }))).toBe(false);
  });

  it('treats a passed deadline as no longer open', () => {
    const late = withResponse('none', { responseDeadline: '2020-01-01T00:00:00+05:00' });
    expect(canRespond(late)).toBe(false);
    expect(requestStatus(late).title).toBe(t.guideRequestStatusExpired);
  });

  it('has no actions on a closed request', async () => {
    await openRequest(CLOSED);
    expect(screen.queryByTestId('go-request-respond')).toBeNull();
    expect(screen.queryByTestId('go-request-withdraw')).toBeNull();
  });
});

describe('Guide Exchange HTTP client', () => {
  afterEach(() => {
    __testClearSession();
    vi.unstubAllGlobals();
  });

  it('uses the server routes and camelCase bodies', async () => {
    const calls: [string, RequestInit][] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init: RequestInit) => {
        calls.push([String(url), init]);
        const data = String(url).endsWith('/requests') ? { requests: [base()] } : base();
        return new Response(JSON.stringify({ data }), { status: 200 });
      }),
    );
    __testSetSessionToken('test-token');
    const client = createHttpClient();
    expect(await client.listGuideRequests()).toHaveLength(1);
    await client.getGuideRequest('r 1');
    await client.respondToGuideRequest('r1', {
      decisionEventId: 'd1',
      kind: 'counter',
      totalUsd: 400,
      comment: null,
    });
    await client.withdrawGuideRequestResponse('r1', { decisionEventId: 'd2' });

    expect(calls.map(([url]) => url)).toEqual([
      '/app/v1/guide-operator/requests',
      '/app/v1/guide-operator/requests/r%201',
      '/app/v1/guide-operator/requests/r1/respond',
      '/app/v1/guide-operator/requests/r1/withdraw',
    ]);
    expect(JSON.parse(String(calls[2][1].body))).toEqual({
      decisionEventId: 'd1',
      kind: 'counter',
      totalUsd: 400,
      comment: null,
    });
    expect(JSON.parse(String(calls[3][1].body))).toEqual({ decisionEventId: 'd2' });
  });
});
