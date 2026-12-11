import {
  API_BASE_URL,
  USE_MOCK_API,
  MOCK_TODAY,
  DEV_USER_ID,
  ENTRIES_RANGE_FROM,
  ENTRIES_RANGE_TO,
} from '@/config';
import type { GuideOsClient, GuideShopReadOptions, WriteOptions } from './client';
import type {
  AvailabilityPreview,
  AvailabilityPreviewParams,
  CalendarEntry,
  DailyTip,
  CommissionReportsSummary,
  CommissionReportsSummaryParams,
  DayOffFormValues,
  GuideProfile,
  GuideProfilePatch,
  ListPersonalCommissionsOptions,
  ListPersonalPlacesOptions,
  ListOfficialVisitsOptions,
  ListOfficialHistoryOptions,
  MiniAppAnalyticsEventName,
  OfficialCompaniesResult,
  OfficialCompany,
  OfficialHistoryResult,
  OfficialPointsSummary,
  OfficialVisit,
  OfficialVisitsResult,
  GuideOperatorAssignment,
  GuideOperatorAssignmentDetail,
  GuideOperatorAssignmentLists,
  GuideOperatorCancelDaysInput,
  GuideOperatorCancelDaysResult,
  GuideOperatorDecisionInput,
  GuideOperatorDecisionResult,
  GuideOperatorCriticalDecisionInput,
  GuideOperatorCriticalDecisionResult,
  GuideOperatorVersionAcknowledgeInput,
  GuideOperatorVersionAcknowledgeResult,
  GuideOperatorCalendarAccess,
  GuideOperatorCalendarAccessUpdateInput,
  GuideOperatorCalendarAccessUpdateResult,
  GuideRequest,
  GuideRequestActionResult,
  GuideRequestRespondInput,
  GuideRequestWithdrawInput,
  GuideOperatorConnection,
  GuideOperatorConnectionDecisionInput,
  GuideOperatorConnectionDecisionResult,
  PersonalCommission,
  PersonalCommissionInput,
  PersonalPlace,
  PersonalPlaceInput,
  ReportsSummary,
  ReportsSummaryParams,
  TourFormValues,
} from './types';

const SESSION_KEY = 'guide_os_session_token';

interface ApiEnvelope<T> {
  data?: T;
  error?: { code: string; message: string; details?: ConflictDetails };
}

interface ConflictDetails {
  conflict_kind: string;
  date: string;
  existing_entry: CalendarEntry;
  ack_field?: string;
  reason_code?: string;
}

export class ApiError extends Error {
  constructor(
    public readonly code: string,
    message: string,
    public readonly status: number,
  ) {
    super(message);
    this.name = 'ApiError';
  }
}

export class ApiConflictError extends ApiError {
  constructor(
    code: string,
    message: string,
    public readonly details: ConflictDetails,
  ) {
    super(code, message, 409);
    this.name = 'ApiConflictError';
  }
}

let sessionToken: string | null = null;
let sessionEpoch = 0;
const sessionListeners = new Set<() => void>();
export const getGoogleSourceSession = () => sessionEpoch;
export function subscribeGoogleSourceSession(listener: () => void): () => void {
  sessionListeners.add(listener);
  return () => { sessionListeners.delete(listener); };
}
let bootstrapPromise: Promise<void> | null = null;
let initDataBootstrapDone = false;

function hasTelegramInitData(): boolean {
  return Boolean(window.Telegram?.WebApp?.initData?.trim());
}

function readStoredToken(): string | null {
  try {
    return sessionStorage.getItem(SESSION_KEY);
  } catch {
    return null;
  }
}

function setSessionToken(token: string | null): void {
  if (sessionToken === token) return;
  sessionToken = token;
  sessionEpoch++;
  sessionListeners.forEach(listener => listener());
}

function persistToken(token: string | null): void {
  setSessionToken(token);
  try {
    if (token) sessionStorage.setItem(SESSION_KEY, token);
    else sessionStorage.removeItem(SESSION_KEY);
  } catch {
    /* ignore */
  }
}

function clearSession(): void {
  persistToken(null);
}

async function bootstrapSession(options?: { forceInitData?: boolean }): Promise<void> {
  const forceInitData = options?.forceInitData ?? false;
  const initData = window.Telegram?.WebApp?.initData?.trim();

  if (initData) {
    if (!forceInitData && initDataBootstrapDone) {
      return;
    }

    const res = await fetch(`${API_BASE_URL}/app/v1/session`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ init_data: initData }),
    });
    const json = (await res.json()) as ApiEnvelope<{ session_token: string }>;
    if (!res.ok || !json.data?.session_token) {
      const err = json.error;
      throw new ApiError(
        err?.code ?? 'auth_invalid',
        err?.message ?? 'Не удалось создать сессию.',
        res.status,
      );
    }
    persistToken(json.data.session_token);
    initDataBootstrapDone = true;
    return;
  }

  if (!forceInitData) {
    const stored = readStoredToken();
    if (stored) {
      setSessionToken(stored);
      return;
    }
  }

  const body: Record<string, string> = DEV_USER_ID ? { dev_user_id: DEV_USER_ID } : {};

  if (!body.dev_user_id) {
    throw new ApiError(
      'auth_required',
      'Нет Telegram initData. Укажите VITE_DEV_USER_ID для локальной разработки.',
      401,
    );
  }

  const res = await fetch(`${API_BASE_URL}/app/v1/session`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const json = (await res.json()) as ApiEnvelope<{ session_token: string }>;
  if (!res.ok || !json.data?.session_token) {
    const err = json.error;
    throw new ApiError(
      err?.code ?? 'auth_invalid',
      err?.message ?? 'Не удалось создать сессию.',
      res.status,
    );
  }
  persistToken(json.data.session_token);
}

async function ensureSession(options?: { forceInitData?: boolean }): Promise<void> {
  const forceInitData = options?.forceInitData ?? false;
  const initDataPresent = hasTelegramInitData();

  if (
    sessionToken &&
    !forceInitData &&
    (initDataPresent ? initDataBootstrapDone : true)
  ) {
    return;
  }

  if (!bootstrapPromise) {
    bootstrapPromise = bootstrapSession({ forceInitData }).finally(() => {
      bootstrapPromise = null;
    });
  }
  await bootstrapPromise;
}

function newIdempotencyKey(): string {
  return crypto.randomUUID();
}

function tourBody(form: TourFormValues, options?: WriteOptions): Record<string, unknown> {
  return {
    ...form,
    ack_date_warning: Boolean(options?.ackDateWarning),
  };
}

function dayOffBody(form: DayOffFormValues, options?: WriteOptions): Record<string, unknown> {
  return {
    startDate: form.startDate,
    endDate: form.endDate,
    ack_date_warning: Boolean(options?.ackDateWarning),
  };
}

/** Default timeout for official GuideShop Mini App GETs (documented in GSMA8 runbook). */
export const GUIDESHOP_GET_TIMEOUT_MS = 12_000;

const GUIDESHOP_TIMEOUT_MESSAGE = 'GuideShop временно недоступен. Попробуйте позже.';

function isGuideShopPath(path: string): boolean {
  const bare = path.split('?')[0] ?? path;
  return bare.startsWith('/app/v1/guideshop/');
}

function isAbortError(error: unknown): boolean {
  if (error instanceof DOMException && error.name === 'AbortError') return true;
  if (error instanceof Error && error.name === 'AbortError') return true;
  return false;
}

function combineAbortSignals(
  external: AbortSignal | undefined,
  timeout: AbortSignal,
): AbortSignal {
  if (!external) return timeout;
  if (typeof AbortSignal !== 'undefined' && 'any' in AbortSignal) {
    return AbortSignal.any([external, timeout]);
  }
  const controller = new AbortController();
  const onAbort = () => controller.abort();
  if (external.aborted || timeout.aborted) {
    controller.abort();
    return controller.signal;
  }
  external.addEventListener('abort', onAbort, { once: true });
  timeout.addEventListener('abort', onAbort, { once: true });
  return controller.signal;
}

type ApiRequestInit = RequestInit & {
  skipAuth?: boolean;
  /** Override default GuideShop GET timeout; set 0 to disable. */
  timeoutMs?: number;
};

async function parseApiResponse<T>(res: Response): Promise<T> {
  const json = (await res.json()) as ApiEnvelope<T>;
  if (!res.ok) {
    const err = json.error;
    const code = err?.code ?? 'internal_error';
    const message = err?.message ?? 'Ошибка запроса.';
    const details = err?.details;
    if (res.status === 409 && details?.conflict_kind && details.existing_entry) {
      throw new ApiConflictError(code, message, details);
    }
    throw new ApiError(code, message, res.status);
  }
  if (json.data === undefined) {
    throw new ApiError('internal_error', 'Пустой ответ сервера.', res.status);
  }
  return json.data;
}

function shouldRetryGuideShopGet(error: unknown, timedOut: boolean): boolean {
  if (error instanceof ApiError) {
    if (error.status === 401 || error.status === 403 || error.status === 404) {
      return false;
    }
    return error.status === 503 && error.code === 'temporarily_unavailable';
  }
  if (timedOut) return true;
  if (isAbortError(error)) return false;
  // Network / fetch failures
  return error instanceof TypeError;
}

async function apiRequestOnce<T>(
  path: string,
  fetchInit: RequestInit,
  skipAuth: boolean,
  options?: { parse: (response: Response) => Promise<T>; retryAuth: boolean; sourceSession?: number },
): Promise<T> {
  const checkSourceSession = () => {
    if (options?.sourceSession !== undefined && options.sourceSession !== getGoogleSourceSession()) {
      throw new ApiError('source_session_changed', 'Сессия Mini App изменилась.', 401);
    }
  };
  checkSourceSession();
  if (!skipAuth) await ensureSession();
  checkSourceSession();

  const headers = new Headers(fetchInit.headers);
  if (!headers.has('Content-Type') && fetchInit.body) {
    headers.set('Content-Type', 'application/json');
  }
  if (!skipAuth && sessionToken) {
    headers.set('Authorization', `Bearer ${sessionToken}`);
  }

  const doFetch = () =>
    fetch(`${API_BASE_URL}${path}`, {
      ...fetchInit,
      headers,
    });

  let res = await doFetch();
  if (!skipAuth && res.status === 401 && sessionToken && options?.retryAuth !== false) {
    clearSession();
    await ensureSession({ forceInitData: true });
    headers.set('Authorization', `Bearer ${sessionToken}`);
    res = await doFetch();
  }

  return options ? options.parse(res) : parseApiResponse<T>(res);
}

async function apiRequest<T>(path: string, init: ApiRequestInit = {}): Promise<T> {
  const { skipAuth = false, timeoutMs, signal: externalSignal, ...rest } = init;
  const normalizedExternalSignal = externalSignal ?? undefined;
  const method = (rest.method ?? 'GET').toUpperCase();
  const guideShopGet = method === 'GET' && isGuideShopPath(path);
  const effectiveTimeoutMs =
    timeoutMs !== undefined
      ? timeoutMs
      : guideShopGet
        ? GUIDESHOP_GET_TIMEOUT_MS
        : 0;

  const runWithTimeout = async (): Promise<{ result: T; timedOut: boolean }> => {
    if (effectiveTimeoutMs <= 0) {
      return {
        result: await apiRequestOnce<T>(
          path,
          { ...rest, signal: normalizedExternalSignal },
          skipAuth,
        ),
        timedOut: false,
      };
    }

    const timeoutController = new AbortController();
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      timeoutController.abort();
    }, effectiveTimeoutMs);

    try {
      const signal = combineAbortSignals(normalizedExternalSignal, timeoutController.signal);
      const result = await apiRequestOnce<T>(path, { ...rest, signal }, skipAuth);
      return { result, timedOut: false };
    } catch (error) {
      if (timedOut && isAbortError(error)) {
        throw new ApiError('temporarily_unavailable', GUIDESHOP_TIMEOUT_MESSAGE, 503);
      }
      if (normalizedExternalSignal?.aborted && isAbortError(error)) {
        throw error;
      }
      throw error;
    } finally {
      clearTimeout(timer);
    }
  };

  try {
    const first = await runWithTimeout();
    return first.result;
  } catch (error) {
    const timedOut =
      error instanceof ApiError &&
      error.code === 'temporarily_unavailable' &&
      error.message === GUIDESHOP_TIMEOUT_MESSAGE;
    if (!guideShopGet || !shouldRetryGuideShopGet(error, timedOut)) {
      throw error;
    }
    if (normalizedExternalSignal?.aborted) {
      throw error;
    }
    const second = await runWithTimeout();
    return second.result;
  }
}

export function createHttpClient(): GuideOsClient {
  return {
    async trackAnalyticsEvent(name: MiniAppAnalyticsEventName) {
      await apiRequest<Record<string, never>>('/app/v1/analytics/events', {
        method: 'POST',
        headers: { 'Idempotency-Key': newIdempotencyKey() },
        body: JSON.stringify({ name }),
      });
    },

    async listEntries() {
      const data = await apiRequest<{ entries: CalendarEntry[] }>(
        `/app/v1/entries?from=${ENTRIES_RANGE_FROM}&to=${ENTRIES_RANGE_TO}`,
      );
      return data.entries;
    },

    async getEntry(id: string) {
      try {
        return await apiRequest<CalendarEntry>(`/app/v1/entries/${encodeURIComponent(id)}`);
      } catch (e) {
        if (e instanceof ApiError && e.code === 'not_found') return null;
        throw e;
      }
    },

    async createTour(form: TourFormValues, options?: WriteOptions) {
      return apiRequest<CalendarEntry>('/app/v1/tours', {
        method: 'POST',
        headers: { 'Idempotency-Key': newIdempotencyKey() },
        body: JSON.stringify(tourBody(form, options)),
      });
    },

    async updateTour(id: string, form: TourFormValues, options?: WriteOptions) {
      return apiRequest<CalendarEntry>(`/app/v1/entries/${encodeURIComponent(id)}`, {
        method: 'PATCH',
        headers: { 'Idempotency-Key': newIdempotencyKey() },
        body: JSON.stringify(tourBody(form, options)),
      });
    },

    async createDayOff(form: DayOffFormValues, options?: WriteOptions) {
      return apiRequest<CalendarEntry>('/app/v1/day-offs', {
        method: 'POST',
        headers: { 'Idempotency-Key': newIdempotencyKey() },
        body: JSON.stringify(dayOffBody(form, options)),
      });
    },

    async deleteEntry(id: string) {
      await apiRequest<Record<string, never>>(`/app/v1/entries/${encodeURIComponent(id)}`, {
        method: 'DELETE',
        headers: { 'Idempotency-Key': newIdempotencyKey() },
      });
    },

    async updateDayLocations(id: string, locations: Record<string, string>) {
      return apiRequest<CalendarEntry>(`/app/v1/entries/${encodeURIComponent(id)}/day-locations`, {
        method: 'PATCH',
        headers: { 'Idempotency-Key': newIdempotencyKey() },
        body: JSON.stringify({ locations }),
      });
    },

    async getProfile() {
      return apiRequest<GuideProfile>('/app/v1/profile');
    },

    async updateProfile(patch: GuideProfilePatch) {
      return apiRequest<GuideProfile>('/app/v1/profile', {
        method: 'PATCH',
        headers: { 'Idempotency-Key': newIdempotencyKey() },
        body: JSON.stringify(patch),
      });
    },

    async getDailyTip(date: string) {
      return apiRequest<DailyTip>(`/app/v1/daily-tips/${encodeURIComponent(date)}`);
    },

    async listDailyTips(from: string, to: string) {
      const query = new URLSearchParams({ from, to });
      const result = await apiRequest<{ tips: DailyTip[] }>(`/app/v1/daily-tips?${query}`);
      return result.tips;
    },

    async setDailyTip(date: string, amount: number) {
      return apiRequest<DailyTip>(`/app/v1/daily-tips/${encodeURIComponent(date)}`, {
        method: 'PUT',
        body: JSON.stringify({ amount }),
      });
    },

    async getReportsSummary(params: ReportsSummaryParams) {
      const query = new URLSearchParams({
        from: params.from,
        to: params.to,
        status: params.status,
        payment: params.payment,
      });
      if (params.company) query.set('company', params.company);
      if (params.location) query.set('location', params.location);
      return apiRequest<ReportsSummary>(`/app/v1/reports/summary?${query.toString()}`);
    },

    async getCommissionReportsSummary(params: CommissionReportsSummaryParams) {
      const query = new URLSearchParams({
        from: params.from,
        to: params.to,
      });
      return apiRequest<CommissionReportsSummary>(
        `/app/v1/reports/commissions?${query.toString()}`,
      );
    },

    async previewAvailability(params: AvailabilityPreviewParams) {
      return apiRequest<AvailabilityPreview>('/app/v1/availability/preview', {
        method: 'POST',
        body: JSON.stringify({
          from: params.from,
          to: params.to,
          format: params.format ?? 'text',
        }),
      });
    },

    async listPersonalPlaces(options?: ListPersonalPlacesOptions) {
      const path =
        options?.includeInactive === true
          ? '/app/v1/personal-places?includeInactive=true'
          : '/app/v1/personal-places';
      const data = await apiRequest<{ places: PersonalPlace[] }>(path);
      return data.places;
    },

    async getPersonalPlace(id: string) {
      try {
        return await apiRequest<PersonalPlace>(
          `/app/v1/personal-places/${encodeURIComponent(id)}`,
        );
      } catch (e) {
        if (e instanceof ApiError && e.code === 'not_found') return null;
        throw e;
      }
    },

    async createPersonalPlace(input: PersonalPlaceInput) {
      return apiRequest<PersonalPlace>('/app/v1/personal-places', {
        method: 'POST',
        headers: { 'Idempotency-Key': newIdempotencyKey() },
        body: JSON.stringify(input),
      });
    },

    async updatePersonalPlace(id: string, input: PersonalPlaceInput) {
      return apiRequest<PersonalPlace>(
        `/app/v1/personal-places/${encodeURIComponent(id)}`,
        {
          method: 'PUT',
          headers: { 'Idempotency-Key': newIdempotencyKey() },
          body: JSON.stringify(input),
        },
      );
    },

    async deactivatePersonalPlace(id: string) {
      await apiRequest<Record<string, never>>(
        `/app/v1/personal-places/${encodeURIComponent(id)}/deactivate`,
        {
          method: 'POST',
          headers: { 'Idempotency-Key': newIdempotencyKey() },
        },
      );
    },

    async listPersonalCommissions(placeId: string, options?: ListPersonalCommissionsOptions) {
      const base = `/app/v1/personal-places/${encodeURIComponent(placeId)}/commissions`;
      const path = options?.includeInactive === true ? `${base}?includeInactive=true` : base;
      const data = await apiRequest<{ commissions: PersonalCommission[] }>(path);
      return data.commissions;
    },

    async getPersonalCommission(id: string) {
      try {
        return await apiRequest<PersonalCommission>(
          `/app/v1/personal-commissions/${encodeURIComponent(id)}`,
        );
      } catch (e) {
        if (e instanceof ApiError && e.code === 'not_found') return null;
        throw e;
      }
    },

    async createPersonalCommission(placeId: string, input: PersonalCommissionInput) {
      return apiRequest<PersonalCommission>(
        `/app/v1/personal-places/${encodeURIComponent(placeId)}/commissions`,
        {
          method: 'POST',
          headers: { 'Idempotency-Key': newIdempotencyKey() },
          body: JSON.stringify(input),
        },
      );
    },

    async updatePersonalCommission(id: string, input: PersonalCommissionInput) {
      return apiRequest<PersonalCommission>(
        `/app/v1/personal-commissions/${encodeURIComponent(id)}`,
        {
          method: 'PUT',
          headers: { 'Idempotency-Key': newIdempotencyKey() },
          body: JSON.stringify(input),
        },
      );
    },

    async deactivatePersonalCommission(id: string) {
      await apiRequest<Record<string, never>>(
        `/app/v1/personal-commissions/${encodeURIComponent(id)}/deactivate`,
        {
          method: 'POST',
          headers: { 'Idempotency-Key': newIdempotencyKey() },
        },
      );
    },

    async listOfficialCompanies(options?: GuideShopReadOptions) {
      return apiRequest<OfficialCompaniesResult>('/app/v1/guideshop/companies', {
        signal: options?.signal,
      });
    },

    async getOfficialCompany(id: string, options?: GuideShopReadOptions) {
      try {
        return await apiRequest<OfficialCompany>(
          `/app/v1/guideshop/companies/${encodeURIComponent(id)}`,
          { signal: options?.signal },
        );
      } catch (e) {
        if (e instanceof ApiError && e.code === 'not_found') return null;
        throw e;
      }
    },

    async listOfficialVisits(options?: ListOfficialVisitsOptions) {
      const params = new URLSearchParams();
      if (options?.cursor) params.set('cursor', options.cursor);
      const query = params.toString();
      return apiRequest<OfficialVisitsResult>(
        `/app/v1/guideshop/visits${query ? `?${query}` : ''}`,
        { signal: options?.signal },
      );
    },

    async getOfficialVisit(id: string, options?: GuideShopReadOptions) {
      try {
        return await apiRequest<OfficialVisit>(
          `/app/v1/guideshop/visits/${encodeURIComponent(id)}`,
          { signal: options?.signal },
        );
      } catch (e) {
        if (e instanceof ApiError && e.code === 'not_found') return null;
        throw e;
      }
    },

    async getOfficialPointsSummary(options?: GuideShopReadOptions) {
      return apiRequest<OfficialPointsSummary>('/app/v1/guideshop/points/summary', {
        signal: options?.signal,
      });
    },

    async listOfficialHistory(options?: ListOfficialHistoryOptions) {
      const params = new URLSearchParams();
      if (options?.cursor) params.set('cursor', options.cursor);
      const query = params.toString();
      return apiRequest<OfficialHistoryResult>(
        `/app/v1/guideshop/history${query ? `?${query}` : ''}`,
        { signal: options?.signal },
      );
    },

    async listPendingGuideOperatorAssignments() {
      const data = await apiRequest<{ assignments: GuideOperatorAssignment[] }>(
        '/app/v1/guide-operator/assignments/pending',
      );
      return data.assignments;
    },

    async listGuideOperatorAssignmentLists() {
      return apiRequest<GuideOperatorAssignmentLists>(
        '/app/v1/guide-operator/assignments/lists',
      );
    },

    async getGuideOperatorAssignment(id: string) {
      try {
        return await apiRequest<GuideOperatorAssignmentDetail>(
          `/app/v1/guide-operator/assignments/${encodeURIComponent(id)}`,
        );
      } catch (e) {
        if (e instanceof ApiError && e.code === 'not_found') return null;
        throw e;
      }
    },

    async acceptGuideOperatorAssignment(id: string, input: GuideOperatorDecisionInput) {
      return apiRequest<GuideOperatorDecisionResult>(
        `/app/v1/guide-operator/assignments/${encodeURIComponent(id)}/accept`,
        {
          method: 'POST',
          headers: { 'Idempotency-Key': input.decisionEventId },
          body: JSON.stringify({ decisionEventId: input.decisionEventId }),
        },
      );
    },

    async declineGuideOperatorAssignment(id: string, input: GuideOperatorDecisionInput) {
      return apiRequest<GuideOperatorDecisionResult>(
        `/app/v1/guide-operator/assignments/${encodeURIComponent(id)}/decline`,
        {
          method: 'POST',
          headers: { 'Idempotency-Key': input.decisionEventId },
          body: JSON.stringify({ decisionEventId: input.decisionEventId }),
        },
      );
    },

    async cancelGuideOperatorDays(id: string, input: GuideOperatorCancelDaysInput) {
      return apiRequest<GuideOperatorCancelDaysResult>(
        `/app/v1/guide-operator/assignments/${encodeURIComponent(id)}/cancel-days`,
        {
          method: 'POST',
          headers: { 'Idempotency-Key': input.decisionEventId },
          body: JSON.stringify(input),
        },
      );
    },

    async acknowledgeGuideOperatorVersion(
      id: string,
      input: GuideOperatorVersionAcknowledgeInput,
    ) {
      return apiRequest<GuideOperatorVersionAcknowledgeResult>(
        `/app/v1/guide-operator/assignments/${encodeURIComponent(id)}/acknowledge-version`,
        {
          method: 'POST',
          headers: { 'Idempotency-Key': input.decisionEventId },
          body: JSON.stringify({
            decisionEventId: input.decisionEventId,
            versionNumber: input.versionNumber,
          }),
        },
      );
    },

    async confirmGuideOperatorCriticalVersion(
      id: string,
      input: GuideOperatorCriticalDecisionInput,
    ) {
      return apiRequest<GuideOperatorCriticalDecisionResult>(
        `/app/v1/guide-operator/assignments/${encodeURIComponent(id)}/confirm-critical`,
        {
          method: 'POST',
          headers: { 'Idempotency-Key': input.decisionEventId },
          body: JSON.stringify({
            decisionEventId: input.decisionEventId,
            versionNumber: input.versionNumber,
          }),
        },
      );
    },

    async rejectGuideOperatorCriticalVersion(
      id: string,
      input: GuideOperatorCriticalDecisionInput,
    ) {
      return apiRequest<GuideOperatorCriticalDecisionResult>(
        `/app/v1/guide-operator/assignments/${encodeURIComponent(id)}/reject-critical`,
        {
          method: 'POST',
          headers: { 'Idempotency-Key': input.decisionEventId },
          body: JSON.stringify({
            decisionEventId: input.decisionEventId,
            versionNumber: input.versionNumber,
          }),
        },
      );
    },

    async listGuideOperatorConnections() {
      const data = await apiRequest<{ connections: GuideOperatorConnection[] }>(
        '/app/v1/guide-operator/connections',
      );
      return data.connections;
    },

    async confirmGuideOperatorConnection(
      id: string,
      input: GuideOperatorConnectionDecisionInput,
    ) {
      return apiRequest<GuideOperatorConnectionDecisionResult>(
        `/app/v1/guide-operator/connections/${encodeURIComponent(id)}/confirm`,
        {
          method: 'POST',
          headers: { 'Idempotency-Key': input.decisionEventId },
          body: JSON.stringify({ decisionEventId: input.decisionEventId }),
        },
      );
    },

    async declineGuideOperatorConnection(
      id: string,
      input: GuideOperatorConnectionDecisionInput,
    ) {
      return apiRequest<GuideOperatorConnectionDecisionResult>(
        `/app/v1/guide-operator/connections/${encodeURIComponent(id)}/decline`,
        {
          method: 'POST',
          headers: { 'Idempotency-Key': input.decisionEventId },
          body: JSON.stringify({ decisionEventId: input.decisionEventId }),
        },
      );
    },

    async getGuideOperatorCalendarAccess() {
      return apiRequest<GuideOperatorCalendarAccess>(
        '/app/v1/guide-operator/calendar-access',
      );
    },

    async updateGuideOperatorCalendarAccess(
      connectionId: string,
      input: GuideOperatorCalendarAccessUpdateInput,
    ) {
      return apiRequest<GuideOperatorCalendarAccessUpdateResult>(
        `/app/v1/guide-operator/connections/${encodeURIComponent(connectionId)}/calendar-access`,
        {
          method: 'PUT',
          body: JSON.stringify(
            'fullAccess' in input
              ? { fullAccess: input.fullAccess }
              : { grantMonths: input.grantMonths, revokeMonths: input.revokeMonths },
          ),
        },
      );
    },

    async listGuideRequests() {
      const data = await apiRequest<{ requests: GuideRequest[] }>(
        '/app/v1/guide-operator/requests',
      );
      return data.requests;
    },

    async getGuideRequest(recipientId: string) {
      return apiRequest<GuideRequest>(
        `/app/v1/guide-operator/requests/${encodeURIComponent(recipientId)}`,
      );
    },

    async respondToGuideRequest(recipientId: string, input: GuideRequestRespondInput) {
      return apiRequest<GuideRequestActionResult>(
        `/app/v1/guide-operator/requests/${encodeURIComponent(recipientId)}/respond`,
        {
          method: 'POST',
          headers: { 'Idempotency-Key': input.decisionEventId },
          body: JSON.stringify({
            decisionEventId: input.decisionEventId,
            kind: input.kind,
            totalUsd: input.totalUsd,
            comment: input.comment,
          }),
        },
      );
    },

    async withdrawGuideRequestResponse(recipientId: string, input: GuideRequestWithdrawInput) {
      return apiRequest<GuideRequestActionResult>(
        `/app/v1/guide-operator/requests/${encodeURIComponent(recipientId)}/withdraw`,
        {
          method: 'POST',
          headers: { 'Idempotency-Key': input.decisionEventId },
          body: JSON.stringify({ decisionEventId: input.decisionEventId }),
        },
      );
    },
  };
}

/** Test-only helpers */
export function __testClearSession(): void {
  clearSession();
  initDataBootstrapDone = false;
}

export function __testSetSessionToken(token: string): void {
  persistToken(token);
}


// GC4 DTOs mirror GC3c. OAuth code/state and Google credentials are never API inputs here.
export interface GoogleConnection {
  accountId: string;
  status: 'connected' | 'disconnected' | 'reauthorization_required' | 'recovery_required';
  ready: boolean;
  generation: number;
}
export interface GoogleCalendarList {
  generation: number;
  calendars: { id: string; title: string; timezone: string; selected: boolean }[];
}
export interface GoogleCandidateDraft {
  title: string; city: string; notes: string; startDate: string; endDate: string;
  startTime: string | null; endTime: string | null;
  status: 'reserved' | 'confirmed'; paymentStatus: 'unpaid' | 'paid';
}
export interface GoogleCandidate {
  id: string; generation: number; version: string; state: 'candidate' | 'source_removed';
  sourceLabel: string; title: string | null; startDate: string | null; endDate: string | null;
  dailyRate: string | null; estimatedTotal: string | null; sourceChanged: boolean | null; requiresCorrection: boolean;
}
export interface GoogleCandidateDetail extends GoogleCandidate {
  draft: GoogleCandidateDraft | null; source: GoogleCandidateDraft | null;
  sourceInterval: { start?: { date?: string; dateTime?: string; timeZone?: string };
    end?: { date?: string; dateTime?: string; timeZone?: string } } | null;
}
export interface GoogleCandidateEdit {
  generation: number; version: string; draft: GoogleCandidateDraft; dailyRate: string | null;
  reviewSource: boolean; intervalReviewed: boolean;
}
export interface GoogleLoadResult {
  status: 'loaded' | 'partial' | 'failed'; generation: number;
  window: { from: string; toExclusive: string; timezone: string };
  calendars: { calendarId: string; status: 'loaded' | 'failed'; candidates?: number; error?: string }[];
}
export interface GoogleConfirmation { generation: number; version: string; requestId: string; conflictToken: string | null }
export type GoogleConfirmationResult = { status: 'created'; entryId: string; groupId: string }
  | { status: 'conflict'; date: string; conflictToken: string }
  | { status: 'blocked'; date: string; reason: string } | { status: 'review_required' };
export interface GoogleBatchItem { id: string; confirmation: GoogleConfirmation }
export type GoogleBatchOutcome = GoogleConfirmationResult | { status: 'stale' | 'invalid' | 'unavailable' | 'recovery_required' | 'reauthorization_required' | 'unknown' };
export interface GoogleBatchResult { items: { id: string; requestId: string; result: GoogleBatchOutcome }[] }
export interface GoogleDeletionAccount {
  accountId: string;
  status: 'connected' | 'disconnected';
  generation: number;
}
export type GoogleDeletionOutcome = { status: 'deleted' } | { status: 'unknown' }
  | { status: 'rejected'; code: string; httpStatus: number };
function validConfirmationResult(result: GoogleBatchOutcome): boolean {
  return !!result && (result.status === 'created' ? typeof result.entryId === 'string' && /^[1-9][0-9]*$/.test(result.entryId) && typeof result.groupId === 'string' && !!result.groupId
    : result.status === 'conflict' ? typeof result.date === 'string' && /^[0-9a-f]{64}$/.test(result.conflictToken)
    : result.status === 'blocked' ? typeof result.date === 'string' && typeof result.reason === 'string'
    : ['review_required','stale','invalid','unavailable','recovery_required','reauthorization_required','unknown'].includes(result.status));
}
export interface GoogleConnectionClient {
  deletionAccounts(signal?: AbortSignal, session?: number): Promise<{ accounts: GoogleDeletionAccount[] }>;
  deleteIntegrationData(account: string, generation: number, session: number, signal?: AbortSignal): Promise<GoogleDeletionOutcome>;
  status(): Promise<{ connections: GoogleConnection[] }>;
  load(account: string, generation: number): Promise<GoogleLoadResult>;
  candidates(account: string, generation: number, after?: string): Promise<{ generation: number; candidates: GoogleCandidate[]; nextCursor: string | null }>;
  candidate(account: string, id: string, generation: number): Promise<GoogleCandidateDetail>;
  confirmBatch(account: string, items: GoogleBatchItem[]): Promise<GoogleBatchResult>;
  confirmCandidate(account: string, id: string, data: GoogleConfirmation): Promise<GoogleConfirmationResult>;
  saveCandidate(account: string, id: string, edit: GoogleCandidateEdit): Promise<GoogleCandidateDetail>;
  ignoreCandidate(account: string, id: string, generation: number, version: string): Promise<void>;
  start(): Promise<{ authorizationUrl: string | null; expiresAt: number }>;
  calendars(account: string): Promise<GoogleCalendarList>;
  select(account: string, generation: number, calendarIds: string[]): Promise<void>;
  disconnect(account: string): Promise<void>;
}
const googlePrefix = '/app/v1/google-calendar';
const invalidGoogleResponse = () => new ApiError('invalid_response', 'Некорректный ответ Google Calendar.', 502);
export function checkedGoogleAuthorizationUrl(value: string): string {
  const url = new URL(value);
  if (url.origin !== 'https://accounts.google.com' || url.pathname !== '/o/oauth2/v2/auth'
      || url.username || url.password || url.hash) throw invalidGoogleResponse();
  return url.href;
}
function validGoogleCandidate(value: GoogleCandidate): boolean {
  return Boolean(value && typeof value.id === 'string' && typeof value.version === 'string'
    && Number.isSafeInteger(value.generation) && value.generation > 0
    && ['candidate', 'source_removed'].includes(value.state) && typeof value.requiresCorrection === 'boolean'
    && (value.dailyRate === null || (typeof value.dailyRate === 'string' && /^(0|[1-9][0-9]*)$/.test(value.dailyRate)))
    && (value.sourceChanged === null || typeof value.sourceChanged === 'boolean'));
}
export function createGoogleConnectionHttpClient(): GoogleConnectionClient {
  const request = <T>(path: string, init?: RequestInit) =>
    apiRequest<T>(googlePrefix + path, { ...init, timeoutMs: 30000, cache: 'no-store' });
  const accountPath = (id: string) => '/accounts/' + encodeURIComponent(id);
  return {
    async deletionAccounts(signal, session) {
      signal?.throwIfAborted();
      const wire = await sourceRequest('/integration-data/accounts', { signal }, parseDeletionWire, session);
      signal?.throwIfAborted();
      checkDeletionSession(session);
      const error = deletionError(wire);
      if (error) throw error;
      if (wire.httpStatus !== 200 || wire.error !== undefined || !validDeletionAccounts(wire.data)) {
        throw invalidGoogleResponse();
      }
      return wire.data;
    },
    async deleteIntegrationData(account, generation, session, signal) {
      const invalid = invalidDeletionCommand(account, generation, session);
      if (invalid) return invalid;
      try {
        signal?.throwIfAborted();
        const wire = await sourceRequest(accountPath(account) + '/delete-integration-data', {
          method: 'POST', body: JSON.stringify({ generation }), signal, redirect: 'error',
        }, parseDeletionWire, session);
        if (signal?.aborted || session !== getGoogleSourceSession()) return { status: 'unknown' };
        if (wire.httpStatus === 200 && wire.error === undefined && isRecord(wire.data) && !Object.keys(wire.data).length) {
          return { status: 'deleted' };
        }
        const error = deletionError(wire);
        if (error && error.status < 500) return { status: 'rejected', code: error.code, httpStatus: error.status };
      } catch (error) {
        if (error instanceof ApiError && error.status === 401) {
          return { status: 'rejected', code: error.code, httpStatus: 401 };
        }
      }
      return { status: 'unknown' };
    },
    async load(account, generation) {
      const data = await request<GoogleLoadResult>(accountPath(account) + '/load', { method: 'POST', body: JSON.stringify({ generation }) });
      if (!['loaded', 'partial', 'failed'].includes(data.status) || !Number.isSafeInteger(data.generation)
          || !Array.isArray(data.calendars) || !data.window) throw invalidGoogleResponse();
      return data;
    },
    async candidates(account, generation, after) {
      const query = new URLSearchParams({ generation: String(generation) });
      if (after) query.set('after', after);
      const data = await request<{ generation: number; candidates: GoogleCandidate[]; nextCursor: string | null }>(accountPath(account) + '/candidates?' + query);
      if (data.generation !== generation || !Array.isArray(data.candidates) || data.candidates.some(c => !validGoogleCandidate(c))
          || (data.nextCursor !== null && typeof data.nextCursor !== 'string')) throw invalidGoogleResponse();
      return data;
    },
    async candidate(account, id, generation) {
      const data = await request<GoogleCandidateDetail>(accountPath(account) + '/candidates/' + encodeURIComponent(id) + '?generation=' + generation);
      if (!validGoogleCandidate(data) || data.generation !== generation) throw invalidGoogleResponse();
      return data;
    },
    async saveCandidate(account, id, edit) {
      const data = await request<GoogleCandidateDetail>(accountPath(account) + '/candidates/' + encodeURIComponent(id), { method: 'PUT', body: JSON.stringify(edit) });
      if (!validGoogleCandidate(data) || data.generation !== edit.generation) throw invalidGoogleResponse();
      return data;
    },
    async confirmBatch(account, items) {
      const result = await request<GoogleBatchResult>(accountPath(account) + '/candidates/confirm-batch',
        { method: 'POST', body: JSON.stringify({items}) });
      if (!result || !Array.isArray(result.items) || result.items.length !== items.length || result.items.some((row,index) =>
        row.id !== items[index].id || row.requestId !== items[index].confirmation.requestId || !validConfirmationResult(row.result))) throw invalidGoogleResponse();
      return result;
    },
    async confirmCandidate(account, id, data) {
      const result = await request<GoogleConfirmationResult>(accountPath(account) + '/candidates/' + encodeURIComponent(id) + '/confirm',
        { method: 'POST', body: JSON.stringify(data) });
      if (!result || !['created', 'conflict', 'blocked', 'review_required'].includes(result.status)
        || (result.status === 'created' && (typeof result.entryId !== 'string' || !/^[1-9][0-9]*$/.test(result.entryId) || typeof result.groupId !== 'string' || !result.groupId))
        || (result.status === 'conflict' && (typeof result.conflictToken !== 'string' || !/^[0-9a-f]{64}$/.test(result.conflictToken) || typeof result.date !== 'string'))
        || (result.status === 'blocked' && (typeof result.reason !== 'string' || typeof result.date !== 'string'))) throw invalidGoogleResponse();
      return result;
    },
    async ignoreCandidate(account, id, generation, version) {
      await request(accountPath(account) + '/candidates/' + encodeURIComponent(id) + '/ignore',
        { method: 'POST', body: JSON.stringify({ generation, version }) });
    },
    async status() {
      const data = await request<{ connections: GoogleConnection[] }>('/connections');
      if (!Array.isArray(data.connections) || data.connections.some(c => !c || typeof c.accountId !== 'string'
          || !c.accountId || !Number.isSafeInteger(c.generation) || c.generation <= 0 || typeof c.ready !== 'boolean'
          || !['connected', 'disconnected', 'reauthorization_required', 'recovery_required'].includes(c.status)
          || (c.ready && c.status !== 'connected'))) throw invalidGoogleResponse();
      return data;
    },
    async start() {
      const data = await request<{ authorizationUrl: string; expiresAt: number }>('/oauth/start',
        { method: 'POST', body: '{}' });
      if (!Number.isSafeInteger(data.expiresAt) || data.expiresAt <= Date.now() / 1000
          || typeof data.authorizationUrl !== 'string') throw invalidGoogleResponse();
      return { ...data, authorizationUrl: checkedGoogleAuthorizationUrl(data.authorizationUrl) };
    },
    async calendars(account) {
      const data = await request<GoogleCalendarList>(accountPath(account) + '/calendars');
      if (!Number.isSafeInteger(data.generation) || data.generation <= 0 || !Array.isArray(data.calendars)
          || data.calendars.some(c => !c || typeof c.id !== 'string' || !c.id || typeof c.title !== 'string'
            || typeof c.timezone !== 'string' || typeof c.selected !== 'boolean')
          || new Set(data.calendars.map(c => c.id)).size !== data.calendars.length) throw invalidGoogleResponse();
      return data;
    },
    async select(account, generation, calendarIds) {
      await request(accountPath(account) + '/calendars', { method: 'PUT', body: JSON.stringify({ generation, calendarIds }) });
    },
    async disconnect(account) {
      await request(accountPath(account) + '/disconnect', { method: 'POST', body: '{}' });
    },
  };
}

export type GoogleMockState = 'disconnected' | 'connected' | 'not_ready' | 'reauthorization_required'
  | 'recovery_required' | 'disabled' | 'empty' | 'error';
const mockDeletionEpochs = new WeakMap<object, number>();
/** Explicit mock mode only; never a fallback after an HTTP failure. No Google navigation. */
export function createGoogleConnectionMockClient(initial: GoogleMockState = 'disconnected'): GoogleConnectionClient {
  let state = initial;
  let hasAccount = initial !== 'disconnected';
  let generation = 1;
  let selected: string[] = [];
  let scans = 0;
  const ignored = new Set<string>();
  const confirmations = new Map<string, { fingerprint: string; result: GoogleConfirmationResult }>();
  const rows = new Map<string, { draft: GoogleCandidateDraft | null; source: GoogleCandidateDraft | null;
    rate: string | null; revision: number; reviewed: number; interval: boolean; edit: number }>();
  const clone = <T>(value: T): T => JSON.parse(JSON.stringify(value));
  const stale = () => new ApiError('candidate_stale', 'Черновик изменился. Обновите список.', 409);
  const check = () => {
    if (state === 'disabled') throw new ApiError('integration_disabled', 'Интеграция отключена.', 503);
    if (state === 'error') throw new ApiError('provider_unavailable', 'Google временно недоступен.', 502);
  };
  const ready = (account = 'mock-google-account', expected = generation) => {
    check();
    if (state === 'recovery_required') throw new ApiError('recovery_required', 'Требуется восстановление.', 409);
    if (!['connected', 'empty'].includes(state)) throw new ApiError('reauthorization_required', 'Подключите Google заново.', 409);
    if (account !== 'mock-google-account' || expected !== generation) throw stale();
  };
  const dto = (id: string): GoogleCandidateDetail => {
    const row = rows.get(id);
    if (!row || ignored.has(id)) throw stale();
    const d = row.draft;
    const days = d ? (Date.parse(d.endDate) - Date.parse(d.startDate)) / 86400000 + 1 : 0;
    return clone({ id, generation, version: `mock-${generation}-${id}-${row.revision}-${row.edit}`.padEnd(64, '0'),
      state: d ? 'candidate' : 'source_removed', sourceLabel: 'Google Calendar', title: d?.title ?? null,
      startDate: d?.startDate ?? null, endDate: d?.endDate ?? null, dailyRate: row.rate,
      estimatedTotal: row.rate !== null && days > 0 && row.interval ? String(BigInt(row.rate) * BigInt(days)) : null,
      sourceChanged: row.reviewed !== row.revision, requiresCorrection: !row.interval,
      draft: d, source: row.source, sourceInterval: row.source ? (row.source.startTime ? {
        start: {dateTime: row.source.startDate+'T'+row.source.startTime+':00+05:00'},
        end: {dateTime: row.source.endDate+'T'+row.source.endTime+':00+05:00'}
      } : {start:{date:row.source.startDate},end:{date:new Date(Date.parse(row.source.endDate)+86400000).toISOString().slice(0,10)}}) : null });
  };
  const client: GoogleConnectionClient = {
    async deletionAccounts(signal, session) {
      signal?.throwIfAborted();
      checkDeletionSession(session);
      return { accounts: hasAccount ? [{
        accountId: 'mock-google-account', status: ['disconnected', 'disabled'].includes(state) ? 'disconnected' : 'connected',
        generation,
      }] : [] };
    },
    async deleteIntegrationData(account, expected, session, signal) {
      const invalid = invalidDeletionCommand(account, expected, session);
      if (invalid) return invalid;
      if (signal?.aborted) return { status: 'unknown' };
      if (!hasAccount || account !== 'mock-google-account' || expected !== generation) {
        return { status: 'rejected', code: 'connection_unavailable', httpStatus: 409 };
      }
      hasAccount = false;
      generation++;
      selected = []; scans = 0;
      rows.clear(); ignored.clear(); confirmations.clear();
      mockDeletionEpochs.set(client, (mockDeletionEpochs.get(client) ?? 0) + 1);
      if (state !== 'disabled' && state !== 'error' && state !== 'recovery_required') state = 'disconnected';
      return { status: 'deleted' };
    },
    async load(account, expected) {
      ready(account, expected);
      if (!selected.length) throw new ApiError('validation_error', 'Сначала выберите календари.', 400);
      generation++; scans++;
      if (state !== 'empty') {
        const source: GoogleCandidateDraft = {title: scans > 1 ? 'Изменённый тур Google' : 'Тур из Google', city: 'Самарканд', notes: 'Сбор у музея',
          startDate:'2026-08-26', endDate:'2026-08-30', startTime:null, endTime:null, status:'reserved', paymentStatus:'unpaid'};
        if (!rows.has('1')) rows.set('1', {draft:clone(source), source, rate:null, revision:1, reviewed:1, interval:true, edit:0});
        else { const row=rows.get('1')!; row.source=source; row.revision++; }
        if (!rows.has('2')) { const night={...source,title:'Ночной переезд', startDate:'2026-08-29',endDate:'2026-08-30',startTime:'23:00',endTime:'01:00'};
          rows.set('2',{draft:clone(night),source:night,rate:null,revision:1,reviewed:1,interval:false,edit:0}); }
        if (!rows.has('3')) rows.set('3',{draft:null,source:null,rate:null,revision:1,reviewed:1,interval:true,edit:0});
      }
      const [y,m,d]=MOCK_TODAY.split('-').map(Number);
      const last=new Date(Date.UTC(y+1,m,0)).getUTCDate();
      return {status:'loaded',generation,window:{from:MOCK_TODAY+'T00:00:00+05:00',
        toExclusive:`${y+1}-${String(m).padStart(2,'0')}-${String(Math.min(d,last)).padStart(2,'0')}T00:00:00+05:00`,timezone:'Asia/Tashkent'},
        calendars:selected.map(calendarId=>({calendarId,status:'loaded' as const,candidates:[...rows.keys()].filter(id=>!ignored.has(id)&&rows.get(id)?.draft).length}))};
    },
    async candidates(account, expected) {
      ready(account, expected);
      return {generation,candidates:[...rows.keys()].filter(id=>!ignored.has(id)).map(dto),nextCursor:null};
    },
    async candidate(account, id, expected) { ready(account, expected); return dto(id); },
    async saveCandidate(account, id, edit) {
      ready(account, edit.generation);
      const old=dto(id); const d=edit.draft;
      if (old.version !== edit.version || !old.draft) throw stale();
      if (!d.title.trim() || !/^\d{4}-\d{2}-\d{2}$/.test(d.startDate) || !/^\d{4}-\d{2}-\d{2}$/.test(d.endDate)
          || !Number.isFinite(Date.parse(d.startDate)) || !Number.isFinite(Date.parse(d.endDate)) || d.endDate < d.startDate
          || ((d.startTime !== null || d.endTime !== null) && (!d.startTime || !d.endTime || d.startTime >= d.endTime))
          || (old.requiresCorrection && !edit.intervalReviewed)
          || (edit.dailyRate !== null && (!/^(0|[1-9][0-9]{0,18})$/.test(edit.dailyRate) || BigInt(edit.dailyRate) > 9223372036854775807n)))
        throw new ApiError('validation_error','Исправьте поля черновика.',400);
      const row=rows.get(id)!; row.draft=clone(d); row.rate=edit.dailyRate; row.interval=true; row.edit++;
      if (edit.reviewSource) row.reviewed=row.revision;
      return dto(id);
    },
    async confirmBatch(account, items) {
      if (!items.length || items.length > 20 || new Set(items.map(i=>i.id)).size !== items.length || new Set(items.map(i=>i.confirmation.requestId)).size !== items.length)
        throw new ApiError('validation_error','Некорректный выбор.',400);
      const results: GoogleBatchResult['items'] = [];
      for (const item of items) {
        let result: GoogleBatchOutcome;
        try { result = await this.confirmCandidate(account,item.id,item.confirmation); }
        catch (error) { result = {status: error instanceof ApiError ? error.code === 'candidate_stale' ? 'stale' : error.status === 400 ? 'invalid' : 'unavailable' : 'unknown'}; }
        results.push({id:item.id,requestId:item.confirmation.requestId,result});
      }
      return {items:results};
    },
    async confirmCandidate(account,id,data) {
      check();
      const fingerprint = JSON.stringify([account,id,data]);
      const receipt = confirmations.get(data.requestId);
      if (receipt) { if (receipt.fingerprint !== fingerprint) throw stale(); return clone(receipt.result); }
      ready(account,data.generation);
      const current = dto(id);
      if (current.version !== data.version || current.state !== 'candidate' || current.sourceChanged !== false || current.requiresCorrection) throw stale();
      if (current.dailyRate === null) throw new ApiError('validation_error','Укажите ставку.',400);
      const result: GoogleConfirmationResult = {status:'created',entryId:'9001',groupId:'mock-import-group-'+id};
      confirmations.set(data.requestId,{fingerprint,result}); ignored.add(id);
      return clone(result);
    },
    async ignoreCandidate(account,id,expected,version) {
      ready(account,expected); if (dto(id).version!==version) throw stale(); ignored.add(id);
    },
    async status() {
      check();
      return {connections:!hasAccount || state==='disconnected'?[]:[{accountId:'mock-google-account',
        status:state==='recovery_required'||state==='reauthorization_required'?state:'connected',
        ready:state==='connected'||state==='empty',generation}]};
    },
    async start() {
      check(); if(state==='recovery_required') throw new ApiError('recovery_required','Требуется восстановление.',409);
      state='connected';hasAccount=true;generation++;selected=[];rows.clear();
      return {authorizationUrl:null,expiresAt:Math.floor(Date.now()/1000)+600};
    },
    async calendars() {
      ready(); return {generation,calendars:state==='empty'?[]:[
        {id:'mock-work',title:'Рабочий календарь',timezone:'Asia/Tashkent',selected:selected.includes('mock-work')},
        {id:'mock-personal',title:'Личный календарь',timezone:'Asia/Tashkent',selected:selected.includes('mock-personal')}]};
    },
    async select(account,expected,ids) {
      ready(account,expected); if(ids.some(id=>!['mock-work','mock-personal'].includes(id))) throw invalidGoogleResponse();
      selected=[...ids];generation++;
    },
    async disconnect() {
      check();generation++;selected=[];rows.clear();if(state!=='recovery_required')state='disconnected';
    },
  };
  return client;
}
export const googleConnectionClient = USE_MOCK_API ? createGoogleConnectionMockClient() : createGoogleConnectionHttpClient();


// GC9d1 is independent of connection/editor UI and never mutates the calendar store.
export type GoogleSourceGroup = 'title' | 'city' | 'notes' | 'schedule';
export interface GoogleSourceSnapshot {
  title: string; city: string; notes: string; startDate: string; endDate: string;
  startTime: string | null; endTime: string | null; allDay: boolean;
  timezone: string; requiresManualCorrection: boolean;
  sourceInterval: NonNullable<GoogleCandidateDetail['sourceInterval']>;
}
export interface GoogleLocalTour {
  id: number; title: string | null; company: string | null; city: string | null; note: string | null;
  start_date: string; end_date: string; start_time: string | null; end_time: string | null;
  status: string; payment_status: string | null; income: number | null;
  entry_type: string; source: string; tour_group_id: string;
}
export interface GoogleSourceReview {
  id: string; generation: number; version: string; state: 'candidate' | 'linked' | 'source_removed';
  sourceLabel: string; sourceRemoved: boolean; baselineKnown: boolean;
  baselineRevision: string | null; currentRevision: string; confirmationRevision: string | null;
  sourceChanged: boolean | null; baseline: GoogleSourceSnapshot | null; currentSource: GoogleSourceSnapshot | null;
  changes: { field: keyof GoogleSourceSnapshot; before: string | boolean | null | GoogleSourceSnapshot['sourceInterval']; after: string | boolean | null | GoogleSourceSnapshot['sourceInterval'] }[] | null;
  candidate: { draft: GoogleCandidateDraft; dailyRate: string | null; version: string; requiresCorrection: boolean } | null;
  tourGroupId: string | null; linkedTourEligible: boolean; localTours: GoogleLocalTour[];
  futureApplyFields: string[];
}
export interface GoogleSourceCommand {
  readonly account: string; readonly source: string;
  readonly body: Readonly<{ generation: number; version: string; commandKey: string;
    groups: readonly GoogleSourceGroup[]; conflictToken: string | null }>;
}
export type GoogleSourceDetails = { status: 'conflict'; date: string; conflictToken: string }
  | { status: 'blocked'; date: string; reason: string }
  | { status: 'review_required' | 'correction_required' };
export type GoogleSourceApplyOutcome = { status: 'applied'; entryId: string; groupId: string }
  | { status: 'rejected'; code: string; httpStatus: number; details: GoogleSourceDetails | null }
  | { status: 'unknown'; code: string; httpStatus?: number };
export type GoogleLinkedSourceSummary = { id: string; title: string } & (
  | { state: 'changed'; baselineKnown: true; hasDifferences: true; sourceRemoved: false }
  | { state: 'unchanged'; baselineKnown: true; hasDifferences: false; sourceRemoved: false }
  | { state: 'source_removed'; baselineKnown: boolean; hasDifferences: null; sourceRemoved: true }
  | { state: 'baseline_unknown'; baselineKnown: false; hasDifferences: null; sourceRemoved: false }
  | { state: 'source_unavailable'; baselineKnown: true; hasDifferences: null; sourceRemoved: false }
);
export interface GoogleLinkedSourcePage {
  generation: number;
  items: GoogleLinkedSourceSummary[];
  nextCursor: string | null;
}
export interface GoogleLinkedSourceOptions {
  pageSize?: number;
  cursor?: string;
  signal?: AbortSignal;
}
export interface GoogleSourceClient {
  listLinkedSources(account: string, generation: number, options?: GoogleLinkedSourceOptions): Promise<GoogleLinkedSourcePage>;
  review(account: string, source: string, generation: number, signal?: AbortSignal): Promise<GoogleSourceReview>;
  apply(command: GoogleSourceCommand, signal?: AbortSignal, sourceSession?: number): Promise<GoogleSourceApplyOutcome>;
}
const sourceGroups: readonly GoogleSourceGroup[] = ['title','city','notes','schedule'];
const isRecord = (value: unknown): value is Record<string, unknown> => typeof value === 'object' && value !== null && !Array.isArray(value);
const hexEvidence = (value: unknown): value is string => typeof value === 'string' && /^[0-9a-f]{64}$/.test(value);
const nullableString = (value: unknown) => value === null || typeof value === 'string';
const validSourceCursor = (value: unknown): value is string =>
  typeof value === 'string' && value.length > 0 && value.length <= 2048;

function linkedSourcePageSize(generation: number, {pageSize = 20, cursor}: GoogleLinkedSourceOptions): number {
  if (!Number.isSafeInteger(generation) || generation <= 0
      || !Number.isInteger(pageSize) || pageSize < 1 || pageSize > 50
      || (cursor !== undefined && !validSourceCursor(cursor))) {
    throw new ApiError('validation_error', 'Некорректные параметры списка источников.', 400);
  }
  return pageSize;
}

function linkedSourceSummary(value: unknown): value is GoogleLinkedSourceSummary {
  if (!isRecord(value) || Object.keys(value).length !== 6
      || typeof value.id !== 'string' || !value.id.trim()
      || typeof value.title !== 'string' || !value.title.trim()
      || typeof value.baselineKnown !== 'boolean') return false;
  if (value.state === 'source_removed') return value.sourceRemoved === true && value.hasDifferences === null;
  if (value.sourceRemoved !== false) return false;
  switch (value.state) {
    case 'changed': return value.baselineKnown && value.hasDifferences === true;
    case 'unchanged': return value.baselineKnown && value.hasDifferences === false;
    case 'baseline_unknown': return !value.baselineKnown && value.hasDifferences === null;
    case 'source_unavailable': return value.baselineKnown && value.hasDifferences === null;
    default: return false;
  }
}

function linkedSourcePage(value: unknown, generation: number, pageSize: number): value is GoogleLinkedSourcePage {
  return isRecord(value) && Object.keys(value).length === 3 && value.generation === generation
    && Array.isArray(value.items) && value.items.length <= pageSize && value.items.every(linkedSourceSummary)
    && (value.nextCursor === null || (value.items.length === pageSize && validSourceCursor(value.nextCursor)));
}
function sourceSnapshot(value: unknown): value is GoogleSourceSnapshot {
  if (!isRecord(value)) return false;
  return ['title','city','notes','startDate','endDate','timezone'].every(k=>typeof value[k]==='string')
    && nullableString(value.startTime) && nullableString(value.endTime)
    && typeof value.allDay==='boolean' && typeof value.requiresManualCorrection==='boolean'
    && isRecord(value.sourceInterval) && Object.entries(value.sourceInterval).every(([key,point])=>
      ['start','end'].includes(key) && isRecord(point) && Object.entries(point).every(([k,v])=>['date','dateTime','timeZone'].includes(k) && typeof v==='string'));
}
function sourceCandidate(value: unknown): boolean {
  if (!isRecord(value) || !isRecord(value.draft)) return false;
  const d=value.draft;
  return ['title','city','notes','startDate','endDate'].every(k=>typeof d[k]==='string')
    && nullableString(d.startTime) && nullableString(d.endTime)
    && ['reserved','confirmed'].includes(String(d.status)) && ['paid','unpaid'].includes(String(d.paymentStatus))
    && (value.dailyRate===null || typeof value.dailyRate==='string' && /^(0|[1-9][0-9]*)$/.test(value.dailyRate))
    && typeof value.version==='string' && typeof value.requiresCorrection==='boolean';
}
function sourceReview(value: unknown): value is GoogleSourceReview {
  if (!isRecord(value)) return false;
  const snapshot = (v: unknown) => v===null || sourceSnapshot(v);
  const diffValue = (v: unknown) => v===null || typeof v==='string' || typeof v==='boolean' ||
    (isRecord(v) && Object.keys(v).every(k=>['start','end'].includes(k)) && Object.values(v).every(p=>isRecord(p) && Object.entries(p).every(([k,x])=>['date','dateTime','timeZone'].includes(k)&&typeof x==='string')));
  const fields=['title','city','notes','startDate','endDate','startTime','endTime','allDay','timezone','requiresManualCorrection','sourceInterval'];
  return typeof value.id==='string' && /^[1-9][0-9]*$/.test(value.id) && Number.isSafeInteger(value.generation) && Number(value.generation)>0
    && hexEvidence(value.version) && ['candidate','linked','source_removed'].includes(String(value.state)) && typeof value.sourceLabel==='string'
    && ['sourceRemoved','baselineKnown','linkedTourEligible'].every(k=>typeof value[k]==='boolean')
    && nullableString(value.baselineRevision) && typeof value.currentRevision==='string' && nullableString(value.confirmationRevision)
    && (value.sourceChanged===null || typeof value.sourceChanged==='boolean') && snapshot(value.baseline) && snapshot(value.currentSource)
    && (!value.baselineKnown || (value.baseline!==null && typeof value.baselineRevision==='string'))
    && (value.baselineKnown || value.changes===null)
    && (!value.sourceRemoved || value.currentSource===null)
    && (value.changes===null || (Array.isArray(value.changes) && value.changes.every(d=>isRecord(d)&&fields.includes(String(d.field))&&diffValue(d.before)&&diffValue(d.after))))
    && (value.candidate===null || sourceCandidate(value.candidate))
    && nullableString(value.tourGroupId) && Array.isArray(value.localTours) && value.localTours.every(t=>isRecord(t)
      && Number.isSafeInteger(t.id) && Number(t.id)>0 && ['title','company','city','note','start_time','end_time','payment_status'].every(k=>nullableString(t[k]))
      && ['start_date','end_date','status','entry_type','source','tour_group_id'].every(k=>typeof t[k]==='string')
      && (t.income===null || typeof t.income==='number' && Number.isFinite(t.income)))
    && Array.isArray(value.futureApplyFields) && value.futureApplyFields.length===7 && new Set(value.futureApplyFields).size===7
    && value.futureApplyFields.every(f=>['title','city','notes','startDate','endDate','startTime','endTime'].includes(String(f)));
}
export function createGoogleSourceCommand(account: string, review: GoogleSourceReview, groups: readonly GoogleSourceGroup[], conflictToken: string | null = null): GoogleSourceCommand {
  if (!sourceReview(review) || !account || !groups.length || new Set(groups).size!==groups.length || groups.some(g=>!sourceGroups.includes(g)) || (conflictToken!==null && !hexEvidence(conflictToken)))
    throw new ApiError('validation_error','Некорректная команда.',400);
  return Object.freeze({account,source:review.id,body:Object.freeze({generation:review.generation,version:review.version,
    commandKey:crypto.randomUUID(),groups:Object.freeze([...groups].sort()),conflictToken})});
}
interface SourceWire { httpStatus: number; data: unknown; error: unknown }
async function parseSourceWire(response: Response): Promise<SourceWire> {
  const value: unknown = await response.json();
  if (!isRecord(value)) throw invalidGoogleResponse();
  return {httpStatus:response.status,data:value.data,error:value.error};
}
async function sourceRequest(path: string, init: RequestInit, parse = parseSourceWire, sourceSession?: number): Promise<SourceWire> {
  const controller=new AbortController();const timer=setTimeout(()=>controller.abort(),30000);
  try { return await apiRequestOnce<SourceWire>(googlePrefix+path,{...init,cache:'no-store',signal:combineAbortSignals(init.signal ?? undefined,controller.signal)},false,{parse,retryAuth:false,sourceSession}); }
  finally { clearTimeout(timer); }
}
function validDeletionAccountId(value: unknown): value is string {
  return typeof value === 'string' && !!value && [...value].length <= 1024 && value === value.trim()
    && value !== '.' && value !== '..' && !/[\x00-\x1f\x7f]|[\uD800-\uDFFF]/u.test(value);
}

function validDeletionAccounts(value: unknown): value is { accounts: GoogleDeletionAccount[] } {
  if (!isRecord(value) || Object.keys(value).length !== 1 || !Array.isArray(value.accounts)) return false;
  const selectors = new Set<string>();
  return value.accounts.every(row => {
    if (!isRecord(row) || Object.keys(row).length !== 3 || !validDeletionAccountId(row.accountId)
        || (row.status !== 'connected' && row.status !== 'disconnected')
        || typeof row.generation !== 'number' || !Number.isSafeInteger(row.generation) || row.generation <= 0
        || selectors.has(row.accountId)) return false;
    selectors.add(row.accountId);
    return true;
  });
}

function checkDeletionSession(session?: number) {
  if (session !== undefined && session !== getGoogleSourceSession()) {
    throw new ApiError('source_session_changed', 'Сессия Mini App изменилась.', 401);
  }
}

function invalidDeletionCommand(account: string, generation: number, session: number): GoogleDeletionOutcome | undefined {
  if (session !== getGoogleSourceSession()) {
    return { status: 'rejected', code: 'source_session_changed', httpStatus: 401 };
  }
  if (!validDeletionAccountId(account) || !Number.isSafeInteger(generation) || generation <= 0) {
    return { status: 'rejected', code: 'validation_error', httpStatus: 400 };
  }
}

async function parseDeletionWire(response: Response): Promise<SourceWire> {
  const value: unknown = await response.json().catch(error => {
    if (isAbortError(error)) throw error;
    throw invalidGoogleResponse();
  });
  if (!isRecord(value) || Object.keys(value).length !== 2 || !isRecord(value.meta)
      || typeof value.meta.request_id !== 'string' || !value.meta.request_id.trim()) throw invalidGoogleResponse();
  return { httpStatus: response.status, data: value.data, error: value.error };
}

const deletionErrorCodes: Readonly<Record<number, string>> = {
  400: 'validation_error', 401: 'auth_required', 403: 'forbidden',
  409: 'connection_unavailable', 413: 'validation_error', 500: 'internal_error',
};
function deletionError(wire: SourceWire): ApiError | undefined {
  const code = deletionErrorCodes[wire.httpStatus];
  if (code && wire.data === undefined && isRecord(wire.error) && wire.error.code === code) {
    return new ApiError(code, 'Операция с данными Google Calendar недоступна.', wire.httpStatus);
  }
}

const linkedSourceErrorStatuses: Readonly<Record<string, number>> = {
  validation_error: 400, auth_required: 401, forbidden: 403, candidate_stale: 409,
  recovery_required: 409, reauthorization_required: 409, connection_unavailable: 409,
  internal_error: 500, provider_unavailable: 502, integration_disabled: 503,
};
const linkedSourcesUnavailable = (code: string, status: number) =>
  new ApiError(code, 'Список источников Google Calendar недоступен.', status);

async function parseLinkedSourceWire(response: Response): Promise<SourceWire> {
  try {
    return await parseSourceWire(response);
  } catch (error) {
    if (isAbortError(error)) throw error;
    if (response.status >= 500) throw linkedSourcesUnavailable('server_error', response.status);
    throw invalidGoogleResponse();
  }
}
function sourceApplyResponse(wire: SourceWire): GoogleSourceApplyOutcome {
  const data=wire.data;
  if (wire.httpStatus===200 && isRecord(data) && data.status==='applied' && typeof data.entryId==='string' && /^[1-9][0-9]*$/.test(data.entryId) && typeof data.groupId==='string' && !!data.groupId)
    return {status:'applied',entryId:data.entryId,groupId:data.groupId};
  if (wire.httpStatus===503 && isRecord(wire.error) && wire.error.code==='integration_disabled') return {status:'rejected',code:'integration_disabled',httpStatus:503,details:null};
  if (wire.httpStatus>=500) return {status:'unknown',code:'server_error',httpStatus:wire.httpStatus};
  const err=wire.error;
  if (!isRecord(err) || typeof err.code!=='string') return {status:'unknown',code:'invalid_response',httpStatus:wire.httpStatus};
  const expected: Record<string,number> = {validation_error:400,auth_required:401,forbidden:403,integration_disabled:503,candidate_stale:409,
    review_required:409,conflict_ack_required:409,calendar_conflict:409,correction_required:422,recovery_required:409,reauthorization_required:409,connection_unavailable:409};
  if (!(expected[err.code]===wire.httpStatus || err.code==='validation_error'&&wire.httpStatus===413)) return {status:'unknown',code:'invalid_response',httpStatus:wire.httpStatus};
  let details: GoogleSourceDetails | null=null;
  const d=err.details;
  if (err.code==='conflict_ack_required') {
    if (!isRecord(d)||d.status!=='conflict'||typeof d.date!=='string'||!hexEvidence(d.conflictToken)) return {status:'unknown',code:'invalid_response'};
    details={status:'conflict',date:d.date,conflictToken:d.conflictToken};
  } else if (err.code==='calendar_conflict') {
    if (!isRecord(d)||d.status!=='blocked'||typeof d.date!=='string'||typeof d.reason!=='string') return {status:'unknown',code:'invalid_response'};
    details={status:'blocked',date:d.date,reason:d.reason};
  } else if (err.code==='review_required'||err.code==='correction_required') {
    if (!isRecord(d)||d.status!==err.code) return {status:'unknown',code:'invalid_response'};
    details={status:err.code};
  }
  return {status:'rejected',code:err.code,httpStatus:wire.httpStatus,details};
}
export function createGoogleSourceHttpClient(): GoogleSourceClient {
  const attempted=new Map<string,string>();
  const collection = (account: string) => '/accounts/' + encodeURIComponent(account) + '/sources';
  const path=(account:string,id:string)=>collection(account)+'/'+encodeURIComponent(id);
  return {
    async listLinkedSources(account, generation, options = {}) {
      const pageSize = linkedSourcePageSize(generation, options);
      options.signal?.throwIfAborted();
      const query = new URLSearchParams({generation: String(generation)});
      if (options.pageSize !== undefined) query.set('pageSize', String(pageSize));
      if (options.cursor !== undefined) query.set('cursor', options.cursor);
      const wire = await sourceRequest(collection(account) + '?' + query, {signal: options.signal}, parseLinkedSourceWire);
      if (wire.httpStatus !== 200) {
        const code = isRecord(wire.error) ? wire.error.code : undefined;
        if (typeof code === 'string' && linkedSourceErrorStatuses[code] === wire.httpStatus) {
          throw linkedSourcesUnavailable(code, wire.httpStatus);
        }
        if (wire.httpStatus >= 500) throw linkedSourcesUnavailable('server_error', wire.httpStatus);
        throw invalidGoogleResponse();
      }
      if (wire.error !== undefined || !linkedSourcePage(wire.data, generation, pageSize)) throw invalidGoogleResponse();
      return wire.data;
    },
    async review(account,id,generation,signal) {
      const wire=await sourceRequest(path(account,id)+'/review?'+new URLSearchParams({generation:String(generation)}),{signal});
      if (wire.httpStatus!==200) throw new ApiError(isRecord(wire.error)&&typeof wire.error.code==='string'?wire.error.code:'invalid_response','Просмотр недоступен.',wire.httpStatus);
      if (!sourceReview(wire.data)||wire.data.id!==id||wire.data.generation!==generation) throw invalidGoogleResponse();
      return wire.data;
    },
    async apply(command,signal,sourceSession) {
      const serialized=JSON.stringify([command.account,command.source,command.body]);
      const previous=attempted.get(command.body.commandKey);
      if (previous && previous!==serialized) return {status:'rejected',code:'command_key_reuse',httpStatus:400,details:null};
      attempted.set(command.body.commandKey,serialized);
      try { return sourceApplyResponse(await sourceRequest(path(command.account,command.source)+'/apply',{method:'POST',body:JSON.stringify(command.body),signal},parseSourceWire,sourceSession)); }
      catch (error) {
        if (error instanceof ApiError && error.code === 'source_session_changed') {
          return {status:'rejected',code:error.code,httpStatus:401,details:null};
        }
        return {status:'unknown',code:'transport_or_invalid_response'};
      }
    },
  };
}
function demoSourceReviews(): GoogleSourceReview[] {
  return ['changed', 'unchanged', 'source_removed', 'baseline_unknown'].map((state, index) => {
    const id = String(101 + index);
    const title = ['Обзорная экскурсия', 'Прогулка по Самарканду', 'Поездка в Бухару', 'Встреча у музея'][index];
    const date = `2027-02-0${index + 1}`;
    const groupId = 'mock-source-group-' + id;
    const snapshot: GoogleSourceSnapshot = {
      title, city: 'Самарканд', notes: '', startDate: date, endDate: date, startTime: null, endTime: null,
      allDay: true, timezone: 'Asia/Tashkent', requiresManualCorrection: false,
      sourceInterval: {start: {date}, end: {date: `2027-02-0${index + 2}`}},
    };
    const changed = state === 'changed';
    const sourceRemoved = state === 'source_removed';
    const baselineKnown = state !== 'baseline_unknown';
    const baselineRevision = 'mock:baseline:' + id;
    const currentRevision = changed || sourceRemoved || !baselineKnown ? 'mock:current:' + id : baselineRevision;
    const currentTitle = changed ? 'Вечерняя обзорная экскурсия' : title;
    const currentSource = sourceRemoved ? null : {...snapshot, title: currentTitle};
    return {
      id, generation: 1, version: id.padStart(64, '0'), state: sourceRemoved ? 'source_removed' : 'linked',
      sourceLabel: 'Google Calendar', sourceRemoved, baselineKnown, currentRevision,
      baselineRevision: baselineKnown ? baselineRevision : null,
      confirmationRevision: baselineKnown ? baselineRevision : null,
      sourceChanged: baselineKnown ? changed || sourceRemoved : null,
      baseline: baselineKnown ? snapshot : null, currentSource,
      changes: !baselineKnown || sourceRemoved ? null : changed ? [{field: 'title', before: title, after: currentTitle}] : [],
      candidate: null, tourGroupId: groupId, linkedTourEligible: true,
      localTours: [{id: 9101 + index, title, company: null, city: snapshot.city, note: '',
        start_date: date, end_date: date, start_time: null, end_time: null, status: 'confirmed',
        payment_status: 'paid', income: 0, entry_type: 'tour', source: 'mini_app', tour_group_id: groupId}],
      futureApplyFields: ['title', 'city', 'notes', 'startDate', 'endDate', 'startTime', 'endTime'],
    };
  });
}

function mockLinkedSourceSummary(review: GoogleSourceReview): GoogleLinkedSourceSummary {
  const tour = review.localTours[0];
  const summary = {id: review.id, title: tour?.title?.trim() || tour?.company?.trim() || 'Тур'};
  if (review.sourceRemoved) {
    return {...summary, state: 'source_removed', baselineKnown: review.baselineKnown, hasDifferences: null, sourceRemoved: true};
  }
  if (!review.baselineKnown) return {...summary, state: 'baseline_unknown', baselineKnown: false, hasDifferences: null, sourceRemoved: false};
  if (!review.currentSource || !review.changes) return {...summary, state: 'source_unavailable', baselineKnown: true, hasDifferences: null, sourceRemoved: false};
  return review.changes.length
    ? {...summary, state: 'changed', baselineKnown: true, hasDifferences: true, sourceRemoved: false}
    : {...summary, state: 'unchanged', baselineKnown: true, hasDifferences: false, sourceRemoved: false};
}

/** Fixture-driven mock for discovery, review and explicit apply/retry. */
export function createGoogleSourceMockClient(
  reviews?: readonly GoogleSourceReview[],
  outcomes?: readonly GoogleSourceApplyOutcome[],
  account = 'mock-google-account',
  connection?: Pick<GoogleConnectionClient, 'status'>,
): GoogleSourceClient {
  const rows = structuredClone([...(reviews ?? demoSourceReviews())]);
  const demoApply = reviews === undefined && outcomes === undefined;
  const stale = () => linkedSourcesUnavailable('candidate_stale', 409);
  const cursorOffsets = new Map<string, {generation: number; pageSize: number; offset: number}>();
  let cursorGeneration: number | undefined;
  const receipts=new Map<string,{body:string;result:GoogleSourceApplyOutcome}>();
  const attempted=new Map<string,string>();let next=0;
  let deletionEpoch = connection ? mockDeletionEpochs.get(connection) ?? 0 : 0;

  function clearDeletedMockData() {
    if (!connection) return;
    const currentEpoch = mockDeletionEpochs.get(connection) ?? 0;
    if (currentEpoch === deletionEpoch) return;
    deletionEpoch = currentEpoch;
    rows.length = 0;
    cursorOffsets.clear();
    attempted.clear();
    receipts.clear();
  }

  async function ready(requestedAccount: string, generation: number): Promise<void> {
    if (requestedAccount !== account) throw stale();
    if (!connection) {
      if (rows.length ? !rows.some(row => row.generation === generation) : generation !== 1) throw stale();
      return;
    }
    const {connections} = await connection.status();
    clearDeletedMockData();
    const current = connections.find(row => row.accountId === account);
    if (!current || current.generation !== generation) throw stale();
    if (current.status === 'recovery_required' || current.status === 'reauthorization_required') {
      throw linkedSourcesUnavailable(current.status, 409);
    }
    if (!current.ready) throw linkedSourcesUnavailable('connection_unavailable', 409);
  }

  const forGeneration = (row: GoogleSourceReview, generation: number) => !!connection || row.generation === generation;
  return {
    async listLinkedSources(requestedAccount, generation, options = {}) {
      const pageSize = linkedSourcePageSize(generation, options);
      options.signal?.throwIfAborted();
      await ready(requestedAccount, generation);
      options.signal?.throwIfAborted();
      if (cursorGeneration !== generation) {
        cursorOffsets.clear();
        cursorGeneration = generation;
      }
      const cursor = options.cursor === undefined ? undefined : cursorOffsets.get(options.cursor);
      if (options.cursor !== undefined && (!cursor || cursor.generation !== generation || cursor.pageSize !== pageSize)) throw stale();
      const start = cursor?.offset ?? 0;
      const linked = rows.filter(row => forGeneration(row, generation) && row.state !== 'candidate' && row.localTours.length);
      const end = start + pageSize;
      let nextCursor: string | null = null;
      if (end < linked.length) {
        nextCursor = [...cursorOffsets].find(([, page]) => page.pageSize === pageSize && page.offset === end)?.[0] ?? crypto.randomUUID();
        cursorOffsets.set(nextCursor, {generation, pageSize, offset: end});
      }
      return {generation, items: linked.slice(start, end).map(mockLinkedSourceSummary), nextCursor};
    },
    async review(_account,id,generation,signal) {
      signal?.throwIfAborted();
      await ready(_account, generation);
      signal?.throwIfAborted();
      const found = rows.find(row => row.id === id && forGeneration(row, generation));
      if (!found) throw stale();
      return structuredClone({...found, generation});
    },
    async apply(command,signal) {
      clearDeletedMockData();
      if (signal?.aborted) return {status:'unknown',code:'transport_or_invalid_response'};
      const body=JSON.stringify([command.account,command.source,command.body]);
      const previous=attempted.get(command.body.commandKey);
      if (previous && previous!==body) return {status:'rejected',code:'command_key_reuse',httpStatus:400,details:null};
      attempted.set(command.body.commandKey,body);
      if (command.account!==account) return {status:'rejected',code:'candidate_stale',httpStatus:409,details:null};
      const old=receipts.get(command.body.commandKey);
      if (old) return old.body===body?structuredClone(old.result):{status:'rejected',code:'candidate_stale',httpStatus:409,details:null};
      let result: GoogleSourceApplyOutcome;
      if (demoApply) {
        try {
          await ready(command.account, command.body.generation);
        } catch (error) {
          if (!(error instanceof ApiError)) throw error;
          return {status:'rejected',code:error.code,httpStatus:error.status,details:null};
        }
        if (signal?.aborted) return {status:'unknown',code:'transport_or_invalid_response'};
        const replay = receipts.get(command.body.commandKey);
        if (replay) return structuredClone(replay.result);
        const row = rows.find(item => item.id === command.source);
        if (!row || row.version !== command.body.version || row.sourceRemoved) {
          return {status:'rejected',code:'candidate_stale',httpStatus:409,details:null};
        }
        if (!row.baselineKnown) return {status:'rejected',code:'review_required',httpStatus:409,details:{status:'review_required'}};
        const {groups, conflictToken} = command.body;
        if (row.changes?.length !== 1 || row.changes[0].field !== 'title' || !row.currentSource
            || groups.length !== 1 || groups[0] !== 'title' || conflictToken !== null) {
          return {status:'rejected',code:'validation_error',httpStatus:400,details:null};
        }
        // One scripted transition for the demo. The mock calendar remains independent.
        row.localTours[0].title = row.currentSource.title;
        row.baseline = row.currentSource;
        row.baselineRevision = row.currentRevision;
        row.sourceChanged = false;
        row.changes = [];
        row.version = 'f'.repeat(64);
        result = {status:'applied', entryId:String(row.localTours[0].id), groupId:row.localTours[0].tour_group_id};
      } else {
        result = structuredClone(outcomes?.[next++] ?? {status:'unknown',code:'mock_outcome_missing'});
      }
      if (result.status==='applied') receipts.set(command.body.commandKey,{body,result});
      return structuredClone(result);
    },
  };
}
export const googleSourceClient: GoogleSourceClient = USE_MOCK_API
  ? createGoogleSourceMockClient(undefined, undefined, undefined, googleConnectionClient)
  : createGoogleSourceHttpClient();
