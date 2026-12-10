import { useCallback, useEffect, useId, useRef, useState } from 'react';
import { ApiError } from '@/api/httpClient';
import { guideOsClient } from '@/api/createClient';
import type {
  GuideOperatorCalendarAccess,
  GuideOperatorCalendarAccessConnection,
  GuideOperatorCalendarAccessUpdateInput,
} from '@/api/types';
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

type Access = Pick<GuideOperatorCalendarAccessConnection, 'grantedMonths' | 'fullAccess'>;

function accessSummary(connection: Access, months: string[]): string {
  if (connection.fullAccess) return t.guideOperatorCalendarAccessSummaryAll;
  const open = months.filter((month) => connection.grantedMonths.includes(month)).length;
  return open
    ? `${t.guideOperatorCalendarAccessSummaryMonths} ${open}`
    : t.guideOperatorCalendarAccessSummaryNone;
}

/**
 * GC-2B: busy-day sharing chosen by the guide, one company at a time: the whole
 * calendar with one button, or single months.
 * Every choice is applied immediately; nothing is open by default.
 */
export function CalendarAccessSection({ refreshKey }: { refreshKey: string }) {
  const titleId = useId();
  const [data, setData] = useState<GuideOperatorCalendarAccess | null>(null);
  const [state, setState] = useState<'loading' | 'ready' | 'error'>('loading');
  const [pending, setPending] = useState<Record<string, boolean>>({});
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [selectedId, setSelectedId] = useState<string | null>(null);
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

  const change = async (
    connectionId: string,
    optimistic: (before: Access) => Access,
    input: GuideOperatorCalendarAccessUpdateInput,
  ) => {
    if (!data || inFlight.current.has(connectionId)) return;
    const before = data.connections.find((row) => row.connectionId === connectionId);
    if (!before) return;
    inFlight.current.add(connectionId);
    const previous: Access = {
      grantedMonths: before.grantedMonths,
      fullAccess: before.fullAccess,
    };
    const apply = (access: Access) =>
      setData((current) =>
        current
          ? {
              ...current,
              connections: current.connections.map((row) =>
                row.connectionId === connectionId ? { ...row, ...access } : row,
              ),
            }
          : current,
      );
    apply(optimistic(previous));
    setPending((current) => ({ ...current, [connectionId]: true }));
    setErrors((current) => {
      const { [connectionId]: _removed, ...rest } = current;
      return rest;
    });
    try {
      const result = await guideOsClient.updateGuideOperatorCalendarAccess(connectionId, input);
      apply({
        grantedMonths: [...result.grantedMonths].sort(),
        fullAccess: result.fullAccess,
      });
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

  const toggleMonth = (connectionId: string, month: string, open: boolean) =>
    change(
      connectionId,
      (before) => ({
        ...before,
        grantedMonths: open
          ? [...new Set([...before.grantedMonths, month])].sort()
          : before.grantedMonths.filter((value) => value !== month),
      }),
      { grantMonths: open ? [month] : [], revokeMonths: open ? [] : [month] },
    );

  const toggleAll = (connectionId: string, open: boolean) =>
    change(
      connectionId,
      (before) => ({
        grantedMonths: open ? before.grantedMonths : [],
        fullAccess: open,
      }),
      { fullAccess: open },
    );

  const months = data ? nextMonths(data.currentMonth, data.maxMonths) : [];
  const selected = data?.connections.find((row) => row.connectionId === selectedId);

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
            {!selected ? (
              data.connections.map((connection) => (
                <button
                  key={connection.connectionId}
                  type="button"
                  className="card card-pad-sm go-calendar-access-company"
                  data-testid={`go-calendar-access-${connection.connectionId}`}
                  onClick={() => setSelectedId(connection.connectionId)}
                >
                  <span>
                    <strong>{connection.companyName}</strong>
                    <span className="text-muted">{accessSummary(connection, months)}</span>
                  </span>
                  <span aria-hidden="true">›</span>
                </button>
              ))
            ) : (
              <CompanyAccess
                connection={selected}
                months={months}
                busy={pending[selected.connectionId] === true}
                error={errors[selected.connectionId]}
                onBack={() => setSelectedId(null)}
                onToggleAll={(open) => void toggleAll(selected.connectionId, open)}
                onToggleMonth={(month, open) =>
                  void toggleMonth(selected.connectionId, month, open)
                }
              />
            )}
          </>
        )
      ) : null}
    </section>
  );
}

function CompanyAccess({
  connection,
  months,
  busy,
  error,
  onBack,
  onToggleAll,
  onToggleMonth,
}: {
  connection: GuideOperatorCalendarAccessConnection;
  months: string[];
  busy: boolean;
  error: string | undefined;
  onBack: () => void;
  onToggleAll: (open: boolean) => void;
  onToggleMonth: (month: string, open: boolean) => void;
}) {
  const { connectionId, companyName, fullAccess } = connection;
  const granted = new Set(connection.grantedMonths);
  return (
    <div
      className="card card-pad-sm guide-operator-calendar-access-card"
      data-testid={`go-calendar-access-company-${connectionId}`}
    >
      <button type="button" className="go-calendar-access-back" onClick={onBack}>
        {t.guideOperatorCalendarAccessBack}
      </button>
      <strong>{companyName}</strong>
      <button
        type="button"
        className={`btn ${fullAccess ? 'btn-secondary' : 'btn-primary'}`}
        disabled={busy}
        data-testid={`go-calendar-access-all-${connectionId}`}
        onClick={() => onToggleAll(!fullAccess)}
      >
        {fullAccess
          ? t.guideOperatorCalendarAccessCloseAll
          : t.guideOperatorCalendarAccessOpenAll}
      </button>
      <p className="text-muted" role="status">
        {fullAccess
          ? t.guideOperatorCalendarAccessAllOpened
          : t.guideOperatorCalendarAccessOpenAllHint}
      </p>
      {error ? (
        <p role="alert" data-testid={`go-calendar-access-error-${connectionId}`}>
          {error}
        </p>
      ) : null}
      {!fullAccess ? (
        <>
          <p className="text-muted">{t.guideOperatorCalendarAccessByMonth}</p>
          <ul className="go-calendar-access-months">
            {months.map((month) => {
              const open = granted.has(month);
              return (
                <li key={month} className="go-calendar-access-month">
                  <span>{monthLabel(month)}</span>
                  <button
                    type="button"
                    role="switch"
                    aria-checked={open}
                    aria-label={`${monthLabel(month)} — ${companyName}`}
                    className={`go-calendar-access-switch${open ? ' is-on' : ''}`}
                    disabled={busy}
                    data-testid={`go-calendar-access-switch-${connectionId}-${month}`}
                    onClick={() => onToggleMonth(month, !open)}
                  >
                    {open
                      ? t.guideOperatorCalendarAccessOpen
                      : t.guideOperatorCalendarAccessClosed}
                  </button>
                </li>
              );
            })}
          </ul>
        </>
      ) : null}
    </div>
  );
}
