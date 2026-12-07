import { useRef, useState } from 'react';
import { ApiError } from '@/api/httpClient';
import type {
  GuideOperatorAssignmentDetail,
  GuideOperatorCancelDaysInput,
  GuideOperatorCancellation,
} from '@/api/types';
import { t } from '@/i18n/strings';

const REASON_LIMIT = 500;

function showDate(value: string): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  return match ? `${match[3]}.${match[2]}.${match[1]}` : value;
}

export function cancelledBannerText(detail: GuideOperatorAssignmentDetail): string {
  const whole = detail.cancellations?.find((row) => row.whole);
  return whole?.actor === 'guide' ? t.guideOperatorCancelledByYouBanner : t.guideOperatorCancelledBanner;
}

export function CancellationHistory({ items }: { items: GuideOperatorCancellation[] }) {
  if (items.length === 0) return null;
  return (
    <section className="guide-operator-cancellations" data-testid="go-cancellation-history">
      <h3 className="guide-operator-section-title">{t.guideOperatorCancellationHistory}</h3>
      <ul>
        {items.map((item) => (
          <li key={`${item.cancelledAt}-${item.actor}`}>
            <strong>{t.guideOperatorCancellationBy(item.actor, item.whole)}</strong>
            {item.days.length > 0 ? <p>{item.days.map((day) => showDate(day.date)).join(', ')}</p> : null}
            <p className="guide-operator-wrap">{t.guideOperatorCancellationReasonShown(item.reason)}</p>
          </li>
        ))}
      </ul>
    </section>
  );
}

interface Day {
  id: string;
  date: string;
  title: string;
}

function daysInForce(detail: GuideOperatorAssignmentDetail): Day[] {
  const pkg = detail.workingPackage;
  if (pkg.schema_version !== 'assignment.working_package.v2' || !Array.isArray(pkg.days)) return [];
  return pkg.days.flatMap((value) => {
    const row = value as Record<string, unknown> | null;
    if (typeof row?.tour_day_id !== 'string' || typeof row.date !== 'string') return [];
    return [{ id: row.tour_day_id, date: row.date, title: typeof row.title === 'string' ? row.title : '' }];
  });
}

export function GuideCancellation({
  detail,
  submitting,
  onSubmit,
}: {
  detail: GuideOperatorAssignmentDetail;
  submitting: boolean;
  onSubmit: (input: GuideOperatorCancelDaysInput) => Promise<void>;
}) {
  const days = daysInForce(detail);
  const wholeOnly = days.length === 0 || detail.pendingCriticalVersion !== null;
  const [open, setOpen] = useState(false);
  const [mode, setMode] = useState<'days' | 'whole'>('days');
  const [selected, setSelected] = useState<string[]>([]);
  const [reason, setReason] = useState('');
  const [error, setError] = useState<string | null>(null);
  // A retry of the same request must keep the same event id.
  const attempt = useRef<{ command: string; id: string } | null>(null);

  if (!open) {
    return (
      <div className="guide-operator-actions">
        <button
          type="button"
          className="btn btn-danger btn-block"
          disabled={submitting}
          data-testid="go-cancel-open"
          onClick={() => setOpen(true)}
        >
          {t.guideOperatorCancelParticipation}
        </button>
      </div>
    );
  }

  const whole = wholeOnly || mode === 'whole';
  const dayIds = whole ? [] : days.filter((day) => selected.includes(day.id)).map((day) => day.id);
  const text = reason.trim();
  const ready = /\p{L}/u.test(text) && (whole || dayIds.length > 0);

  const submit = async () => {
    const command = JSON.stringify([whole, dayIds, text]);
    if (attempt.current?.command !== command) attempt.current = { command, id: crypto.randomUUID() };
    setError(null);
    try {
      await onSubmit({ decisionEventId: attempt.current.id, whole, dayIds, reason: text });
    } catch (failure) {
      if (failure instanceof ApiError && failure.message.trim()) setError(failure.message);
      else if (failure instanceof TypeError) setError(t.guideOperatorOfflineError);
      else setError(t.guideOperatorDecisionError);
    }
  };

  return (
    <div className="guide-operator-confirm" role="group" aria-label={t.guideOperatorCancelParticipation}>
      <p><strong>{t.guideOperatorCancelParticipation}</strong></p>
      <p className="text-muted">{t.guideOperatorCancelWarning}</p>
      {wholeOnly ? (
        <p className="text-muted">{t.guideOperatorCancelWholeOnly}</p>
      ) : (
        <>
          <label className="guide-operator-choice">
            <input type="radio" name="go-cancel-mode" checked={mode === 'days'} disabled={submitting}
              onChange={() => setMode('days')} />
            <span>{t.guideOperatorCancelSomeDays}</span>
          </label>
          <label className="guide-operator-choice">
            <input type="radio" name="go-cancel-mode" checked={mode === 'whole'} disabled={submitting}
              onChange={() => setMode('whole')} />
            <span>{t.guideOperatorCancelWholeTour}</span>
          </label>
          {mode === 'days' ? (
            <fieldset className="guide-operator-cancel-days" disabled={submitting}>
              <legend>{t.guideOperatorCancelPickDays}</legend>
              {days.map((day) => (
                <label key={day.id} className="guide-operator-choice">
                  <input
                    type="checkbox"
                    checked={selected.includes(day.id)}
                    onChange={(event) => setSelected(event.target.checked
                      ? [...selected, day.id]
                      : selected.filter((id) => id !== day.id))}
                  />
                  <span>{[showDate(day.date), day.title].filter(Boolean).join(' · ')}</span>
                </label>
              ))}
            </fieldset>
          ) : null}
        </>
      )}
      <label className="form-label" htmlFor="go-cancel-reason">{t.guideOperatorCancelReason}</label>
      <textarea
        id="go-cancel-reason"
        className="form-textarea"
        maxLength={REASON_LIMIT}
        value={reason}
        disabled={submitting}
        onChange={(event) => setReason(event.target.value)}
      />
      {error ? <p className="guideshop-section-error" role="alert">{error}</p> : null}
      <button
        type="button"
        className="btn btn-danger btn-block"
        disabled={submitting || !ready}
        data-testid="go-cancel-submit"
        onClick={() => void submit()}
      >
        {submitting
          ? t.guideOperatorSubmitting
          : whole
            ? t.guideOperatorCancelWholeSubmit
            : t.guideOperatorCancelDaysSubmit(dayIds.length)}
      </button>
      <button type="button" className="btn btn-secondary btn-block" disabled={submitting}
        onClick={() => setOpen(false)}>
        {t.guideOperatorCancelKeep}
      </button>
    </div>
  );
}
