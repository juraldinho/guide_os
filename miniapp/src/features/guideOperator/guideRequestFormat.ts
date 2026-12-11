import { ApiError } from '@/api/httpClient';
import type { GuideRequest } from '@/api/types';
import { TIMEZONE } from '@/config';
import { guideOperatorRoleLabel } from '@/features/calendar/lib/dayStatus';
import { MONTH_NAMES } from '@/i18n/ru';
import { t } from '@/i18n/strings';

export function usd(amount: number): string {
  return `${amount} $`;
}

/** Whole dollars per day; "≈" marks a total that does not divide evenly. */
export function averagePerDay(total: number, dayCount: number): string {
  const exact = total % dayCount === 0;
  return `${exact ? '' : '≈ '}${usd(Math.round(total / dayCount))}`;
}

function nextDate(date: string): string {
  const [year, month, day] = date.split('-').map(Number);
  return new Date(Date.UTC(year, month - 1, day + 1)).toISOString().slice(0, 10);
}

export function formatDate(date: string): string {
  const [, month, day] = date.split('-').map(Number);
  return `${day} ${MONTH_NAMES[month - 1]}`;
}

/** Sorted dates as "12–14 мая, 16 мая 2027". Gaps between days stay visible. */
export function formatDates(dates: string[]): string {
  const ranges: [string, string][] = [];
  for (const date of dates) {
    const last = ranges[ranges.length - 1];
    if (last && nextDate(last[1]) === date) last[1] = date;
    else ranges.push([date, date]);
  }
  const severalYears = new Set(dates.map((date) => date.slice(0, 4))).size > 1;
  const full = (date: string) =>
    severalYears ? `${formatDate(date)} ${date.slice(0, 4)}` : formatDate(date);
  const text = ranges
    .map(([from, to]) => {
      if (from === to) return full(from);
      if (from.slice(0, 7) === to.slice(0, 7)) return `${Number(from.slice(8))}–${full(to)}`;
      return `${full(from)} – ${full(to)}`;
    })
    .join(', ');
  return severalYears || !dates.length ? text : `${text} ${dates[0].slice(0, 4)}`;
}

export function formatDeadline(value: string): string {
  const moment = new Date(value);
  if (Number.isNaN(moment.getTime())) return value;
  return new Intl.DateTimeFormat('ru-RU', {
    timeZone: TIMEZONE,
    day: 'numeric',
    month: 'long',
    hour: '2-digit',
    minute: '2-digit',
  }).format(moment);
}

export function cityNames(request: GuideRequest): string {
  return [
    ...request.cityCodes.map((code) => t.guideRequestCities[code] ?? code),
    ...request.customCities,
  ].join(', ');
}

export function roleName(request: GuideRequest): string {
  if (request.role === 'other' && request.roleOtherLabel) return request.roleOtherLabel;
  return guideOperatorRoleLabel(request.role);
}

export interface RequestStatus {
  title: string;
  note: string | null;
  tone: 'open' | 'waiting' | 'success' | 'muted';
}

function isPastDeadline(request: GuideRequest, now: number): boolean {
  return Date.parse(request.responseDeadline) <= now;
}

export function canRespond(request: GuideRequest, now = Date.now()): boolean {
  return (
    request.state === 'open' &&
    request.myResponse.state !== 'active' &&
    !isPastDeadline(request, now)
  );
}

export function canWithdraw(request: GuideRequest): boolean {
  return (
    request.myResponse.state === 'active' &&
    (request.state === 'open' || request.state === 'guide_selected')
  );
}

function closedStatus(request: GuideRequest): RequestStatus {
  const muted = (title: string, note: string): RequestStatus => ({ title, note, tone: 'muted' });
  switch (request.closeReason) {
    case 'filled':
      // Only the chosen guide keeps an assignment id on a filled request.
      return request.assignmentId
        ? {
            title: t.guideRequestStatusYouSelected,
            note: t.guideRequestStatusFilledNote,
            tone: 'success',
          }
        : muted(t.guideRequestStatusOtherSelected, t.guideRequestStatusClosedNote);
    case 'cancelled':
      return muted(t.guideRequestStatusCancelled, t.guideRequestStatusCancelledNote);
    case 'removed':
      return muted(t.guideRequestStatusRemoved, t.guideRequestStatusRemovedNote);
    case 'offer_declined':
      return muted(t.guideRequestStatusDeclined, t.guideRequestStatusClosedNote);
    case 'offer_withdrawn':
      return muted(t.guideRequestStatusOfferWithdrawn, t.guideRequestStatusOfferWithdrawnNote);
    default:
      return muted(t.guideRequestStatusClosedNote, '');
  }
}

/** One plain-language status for the card and the detail screen. */
export function requestStatus(request: GuideRequest, now = Date.now()): RequestStatus {
  const mine = request.myResponse.state;
  if (request.state === 'closed') return closedStatus(request);
  if (request.state === 'you_selected') {
    return {
      title: t.guideRequestStatusYouSelected,
      note: t.guideRequestStatusYouSelectedNote,
      tone: 'success',
    };
  }
  if (request.state === 'guide_selected') {
    const note =
      mine === 'withdrawn'
        ? t.guideRequestStatusWithdrawn
        : mine === 'lapsed'
          ? t.guideRequestStatusLapsed
          : null;
    return { title: t.guideRequestStatusOtherSelected, note, tone: 'muted' };
  }
  if (mine === 'active') {
    return { title: t.guideRequestStatusSent, note: t.guideRequestStatusSentNote, tone: 'waiting' };
  }
  const expired = isPastDeadline(request, now);
  if (mine === 'withdrawn') {
    return {
      title: t.guideRequestStatusWithdrawn,
      note: expired ? t.guideRequestStatusExpired : t.guideRequestStatusAgainNote,
      tone: 'muted',
    };
  }
  if (mine === 'lapsed') {
    return {
      title: t.guideRequestStatusLapsed,
      note: expired ? t.guideRequestStatusExpired : t.guideRequestStatusLapsedNote,
      tone: 'muted',
    };
  }
  return expired
    ? { title: t.guideRequestStatusExpired, note: null, tone: 'muted' }
    : { title: t.guideRequestStatusOpen, note: null, tone: 'open' };
}

export type PriceMode = 'total' | 'perDay';

/** The guide's own price turned into a total for the period, or why it cannot be sent. */
export function ownPrice(
  text: string,
  mode: PriceMode,
  request: GuideRequest,
): { total: number | null; error: string | null } {
  const value = text.trim();
  if (!value) return { total: null, error: null };
  const total = Number(value) * (mode === 'perDay' ? request.dayCount : 1);
  if (!/^\d+$/.test(value) || !Number.isSafeInteger(total) || total < 1) {
    return { total: null, error: t.guideRequestPriceInvalid };
  }
  if (total === request.totalUsd) return { total: null, error: t.guideRequestPriceSame };
  return { total, error: null };
}

/** Message for a failed respond/withdraw, and whether the list must be reloaded. */
export function actionFailure(error: unknown): { message: string; refresh: boolean } {
  if (!(error instanceof ApiError)) {
    return { message: t.guideRequestErrorNetwork, refresh: false };
  }
  switch (error.code) {
    case 'request_not_available':
      return { message: t.guideRequestErrorNotAvailable, refresh: true };
    case 'not_found':
      return { message: t.guideRequestErrorNotFound, refresh: true };
    case 'response_exists':
      return { message: t.guideRequestErrorExists, refresh: true };
    case 'not_actionable':
      return { message: t.guideRequestErrorNotActionable, refresh: true };
    case 'integration_unavailable':
      return { message: t.guideRequestErrorUnavailable, refresh: true };
    case 'idempotency_conflict':
      return { message: t.guideRequestErrorConflict, refresh: false };
    case 'validation_error':
      return { message: error.message.trim() || t.guideRequestErrorValidation, refresh: false };
    case 'unauthenticated':
    case 'forbidden':
      return { message: t.guideRequestErrorSession, refresh: false };
    default:
      return { message: t.guideRequestErrorNetwork, refresh: false };
  }
}
