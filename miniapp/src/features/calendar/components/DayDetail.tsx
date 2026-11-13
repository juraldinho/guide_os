import { useEffect, useState } from 'react';
import { guideOsClient } from '@/api/createClient';
import { DailyTipsDay } from './DailyTipsSheet';
import { fmtDateLong } from '../lib/dates';
import {
  dayStatus,
  guideOperatorRoleLabel,
  entriesOnDate,
  getPartialAvailability,
  isGuideOperatorManaged,
  locationFor,
  sortEntriesForDay,
} from '../lib/dayStatus';
import {
  dayAvailabilitySummary,
  paymentLabel,
  statusLabel,
  timeLabel,
} from '../lib/format';
import { t } from '@/i18n/strings';
import { IconBack } from '@/components/ui/Icons';
import { useCalendar } from '../CalendarContext';

export function DayDetail() {
  const { entries, selectedDate, openFeed, openAdd, openDetail, openFreeDates } = useCalendar();
  const dayEntries = sortEntriesForDay(entriesOnDate(selectedDate, entries));
  const assignmentIds = [...new Set(dayEntries.map((e) => e.guideOperatorAssignmentId).filter(Boolean))];
  const assignmentKey = dayEntries.filter(isGuideOperatorManaged)
    .map((e) => `${e.guideOperatorAssignmentId}:${e.guideOperatorVersion ?? 1}`).join(',');
  const [roles, setRoles] = useState<Record<string, string>>({});
  useEffect(() => {
    let active = true;
    setRoles({});
    void Promise.all(assignmentIds.map(async (id) => {
      try {
        const detail = await guideOsClient.getGuideOperatorAssignment(id!);
        return [id!, detail ? guideOperatorRoleLabel(detail.assignment.role) : ''] as const;
      } catch {
        return [id!, ''] as const;
      }
    })).then((rows) => { if (active) setRoles(Object.fromEntries(rows)); });
    return () => { active = false; };
  }, [assignmentKey]);
  const status = dayStatus(selectedDate, entries);
  const partial = getPartialAvailability(selectedDate, entries);
  const summary = dayAvailabilitySummary(selectedDate, entries, partial, status);

  return (
    <main className="main">
      <div className="day-detail-header">
        <button type="button" className="icon-btn" onClick={openFeed} aria-label={t.backToFeed}>
          <IconBack />
        </button>
        <div className="day-detail-title">
          <h2 className="page-title" style={{ marginBottom: 4 }}>{fmtDateLong(selectedDate)}</h2>
          <p className="text-muted">{summary}</p>
        </div>
      </div>
      {partial && <div className="alert alert-info">{partial}</div>}
      {dayEntries.length === 0 ? (
        <p className="text-muted">{t.dayFullyFree}</p>
      ) : (
        dayEntries.map((e) => (
          <div
            key={e.id}
            className="day-detail-entry"
            onClick={() => openDetail(e.id)}
            role="button"
            tabIndex={0}
            onKeyDown={(event) => {
              if (event.key === 'Enter' || event.key === ' ') {
                event.preventDefault();
                openDetail(e.id);
              }
            }}
            data-testid={
              isGuideOperatorManaged(e) ? `go-calendar-entry-${e.id}` : undefined
            }
          >
            {e.type === 'day_off' ? (
              <>
                <div className="entry-title">{t.dayOff}</div>
                <div className="entry-row">{t.allDay}</div>
              </>
            ) : (
              <>
                <div className="entry-title">{e.title}</div>
                {isGuideOperatorManaged(e) ? (
                  <div className="entry-row guide-operator-inline-unread">
                    <span>{t.assignedViaGuideOperator}</span>
                    <span>{roles[e.guideOperatorAssignmentId!] || `Назначение ${assignmentIds.indexOf(e.guideOperatorAssignmentId) + 1}`}</span>
                    {e.guideOperatorVersionUnread ? (
                      <span
                        className="guide-operator-unread-dot"
                        role="status"
                        aria-label={t.guideOperatorUnreadAria}
                        data-testid={`go-calendar-unread-${e.id}`}
                      />
                    ) : null}
                    {e.guideOperatorPendingCritical ? (
                      <span
                        className="guide-operator-critical-badge"
                        role="status"
                        aria-label={t.guideOperatorCriticalPendingAria}
                        data-testid={`go-calendar-critical-${e.id}`}
                      >
                        {t.guideOperatorCriticalPendingBadge}
                      </span>
                    ) : null}
                  </div>
                ) : (
                  <div className="entry-row">
                    {timeLabel(e)} · {statusLabel(e.status)} · {paymentLabel(e.payment)}
                  </div>
                )}
                <div className="entry-row">
                  {e.company || '—'} · {locationFor(e, selectedDate)}
                </div>
                {!isGuideOperatorManaged(e) && e.income ? (
                  <div className="entry-row">${e.income}</div>
                ) : null}
                {isGuideOperatorManaged(e) && e.guideOperatorAgreedRemuneration ? (
                  <div className="entry-row" data-testid={`go-agreed-${e.id}`}>
                    {e.guideOperatorAgreedRemuneration.amountUsd === null
                      ? t.guideOperatorAgreedUnspecified
                      : `${t.guideOperatorAgreedLabel}: $${e.guideOperatorAgreedRemuneration.amountUsd}`}
                  </div>
                ) : null}
              </>
            )}
          </div>
        ))
      )}
      <DailyTipsDay />
      <button type="button" className="btn btn-primary btn-block" style={{ marginTop: 16 }} onClick={openAdd}>
        {t.add}
      </button>
      <button
        type="button"
        className="btn btn-secondary btn-block"
        style={{ marginTop: 8 }}
        onClick={openFreeDates}
      >
        {t.shareFreeDates}
      </button>
    </main>
  );
}
