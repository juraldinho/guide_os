import { useCallback, useEffect, useId, useRef, useState } from 'react';
import { ApiError } from '@/api/httpClient';
import { guideOsClient } from '@/api/createClient';
import type { GuideOperatorCalendarAccess } from '@/api/types';
import { t } from '@/i18n/strings';

const MONTH_NAMES = [
  'Январь',
  'Февраль',
  'Март',
  'Апрель',
  'Май',
  'Июнь',
  'Июль',
  'Август',
  'Сентябрь',
  'Октябрь',
  'Ноябрь',
  'Декабрь',
];

/** YYYY-MM -> "Декабрь 2026" (server provides the business-time month list). */
export function monthLabel(month: string): string {
  const [year, number] = month.split('-');
  return `${MONTH_NAMES[Number(number) - 1] ?? number} ${year}`;
}

export function nextMonths(currentMonth: string, count: number): string[] {
  const [year, number] = currentMonth.split('-').map(Number);
  return Array.from({ length: count }, (_, index) => {
    const total = year * 12 + (number - 1) + index;
    return `${Math.floor(total / 12)}-${String((total % 12) + 1).padStart(2, '0')}`;
  });
}

function updateErrorMessage(error: unknown): { message: string; stale: boolean } {
  if (error instanceof ApiError) {
    if (error.code === 'not_found') {
      return { message: t.guideOperatorCalendarAccessGone, stale: true };
    }
    if (error.code === 'validation_error' && error.message.trim()) {
      return { message: error.message, stale: false };
    }
  }
  return { message: t.guideOperatorCalendarAccessUpdateError, stale: false };
}

/**
 * GC-2B: per-company, per-month busy-day sharing chosen by the guide.
 * Every toggle is applied immediately; nothing is open by default.
 */
export function CalendarAccessSection({ refreshKey }: { refreshKey: string }) {
  const titleId = useId();
  const [data, setData] = useState<GuideOperatorCalendarAccess | null>(null);
  const [state, setState] = useState<'loading' | 'ready' | 'error'>('loading');
  const [pending, setPending] = useState<Record<string, boolean>>({});
  const [errors, setErrors] = useState<Record<string, string>>({});
  const inFlight = useRef<Set<string>>(new Set());

  const load = useCallback(async () => {
    setState('loading');
    try {
      const next = await guideOsClient.getGuideOperatorCalendarAccess();
      setData(next);
      setErrors({});
      setState('ready');
    } catch {
      setState('error');
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load, refreshKey]);

  const toggle = async (connectionId: string, month: string, open: boolean) => {
    if (!data || inFlight.current.has(connectionId)) return;
    inFlight.current.add(connectionId);
    const before = data.connections.find((row) => row.connectionId === connectionId);
    if (!before) {
      inFlight.current.delete(connectionId);
      return;
    }
    const previous = before.grantedMonths;
    const optimistic = open
      ? [...new Set([...previous, month])].sort()
      : previous.filter((value) => value !== month);
    const apply = (months: string[]) =>
      setData((current) =>
        current
          ? {
              ...current,
              connections: current.connections.map((row) =>
                row.connectionId === connectionId ? { ...row, grantedMonths: months } : row,
              ),
            }
          : current,
      );
    apply(optimistic);
    setPending((current) => ({ ...current, [connectionId]: true }));
    setErrors((current) => {
      const { [connectionId]: _removed, ...rest } = current;
      return rest;
    });
    try {
      const result = await guideOsClient.updateGuideOperatorCalendarAccess(connectionId, {
        grantMonths: open ? [month] : [],
        revokeMonths: open ? [] : [month],
      });
      apply([...result.grantedMonths].sort());
    } catch (error) {
      apply(previous);
      const { message, stale } = updateErrorMessage(error);
      setErrors((current) => ({ ...current, [connectionId]: message }));
      if (stale) void load();
    } finally {
      inFlight.current.delete(connectionId);
      setPending((current) => ({ ...current, [connectionId]: false }));
    }
  };

  return (
    <section
      className="guide-operator-calendar-access"
      aria-labelledby={titleId}
      data-testid="go-calendar-access-section"
    >
      <h3 id={titleId} className="guide-operator-section-title">
        {t.guideOperatorCalendarAccessTitle}
      </h3>
      {state === 'loading' && !data ? (
        <p className="text-muted">{t.guideOperatorCalendarAccessLoading}</p>
      ) : null}
      {state === 'error' ? (
        <div data-testid="go-calendar-access-error">
          <p role="alert">{t.guideOperatorCalendarAccessLoadError}</p>
          <button type="button" className="btn btn-secondary" onClick={() => void load()}>
            {t.guideOperatorCalendarAccessRetry}
          </button>
        </div>
      ) : null}
      {state !== 'error' && data ? (
        data.connections.length === 0 ? (
          <p className="text-muted" data-testid="go-calendar-access-empty">
            {t.guideOperatorCalendarAccessEmpty}
          </p>
        ) : (
          <>
            <p className="text-muted" data-testid="go-calendar-access-intro">
              {t.guideOperatorCalendarAccessIntro}
            </p>
            {data.connections.map((connection) => {
              const blockPending = pending[connection.connectionId] === true;
              const granted = new Set(connection.grantedMonths);
              return (
                <div
                  key={connection.connectionId}
                  className="card guide-operator-calendar-access-card"
                  data-testid={`go-calendar-access-${connection.connectionId}`}
                >
                  <strong>{connection.companyName}</strong>
                  <ul className="go-calendar-access-months">
                    {nextMonths(data.currentMonth, data.maxMonths).map((month) => {
                      const open = granted.has(month);
                      const name = `${monthLabel(month)} — ${connection.companyName}`;
                      return (
                        <li key={month} className="go-calendar-access-month">
                          <span>{monthLabel(month)}</span>
                          <button
                            type="button"
                            role="switch"
                            aria-checked={open}
                            aria-label={name}
                            className={`go-calendar-access-switch${open ? ' is-on' : ''}`}
                            disabled={blockPending}
                            data-testid={`go-calendar-access-switch-${connection.connectionId}-${month}`}
                            onClick={() => void toggle(connection.connectionId, month, !open)}
                          >
                            {open
                              ? t.guideOperatorCalendarAccessOpen
                              : t.guideOperatorCalendarAccessClosed}
                          </button>
                        </li>
                      );
                    })}
                  </ul>
                  {errors[connection.connectionId] ? (
                    <p role="alert" data-testid={`go-calendar-access-error-${connection.connectionId}`}>
                      {errors[connection.connectionId]}
                    </p>
                  ) : null}
                </div>
              );
            })}
          </>
        )
      ) : null}
    </section>
  );
}
