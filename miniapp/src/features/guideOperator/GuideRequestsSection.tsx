import { useCallback, useEffect, useId, useRef, useState } from 'react';
import { guideOsClient } from '@/api/createClient';
import { ApiError } from '@/api/httpClient';
import type { GuideRequest, GuideRequestResponseKind } from '@/api/types';
import { Chip } from '@/components/ui/Chip';
import { OverlaySheet } from '@/components/ui/OverlaySheet';
import { useToast } from '@/components/ui/Toast';
import { t } from '@/i18n/strings';
import {
  actionFailure,
  averagePerDay,
  canRespond,
  canWithdraw,
  cityNames,
  formatDate,
  formatDates,
  formatDeadline,
  ownPrice,
  requestStatus,
  roleName,
  usd,
  type PriceMode,
} from './guideRequestFormat';

const COMMENT_LIMIT = 500;

type Action =
  | { type: 'respond'; kind: GuideRequestResponseKind; totalUsd: number; comment: string | null }
  | { type: 'withdraw' };

const dates = (request: GuideRequest) => formatDates(request.days.map((day) => day.date));

function isUnavailable(error: unknown): boolean {
  return error instanceof ApiError && error.code === 'integration_unavailable';
}

/**
 * Guide Exchange: requests from connected companies. The server decides whether the
 * feature exists: while it answers integration_unavailable nothing is rendered.
 */
export function GuideRequestsSection({ refreshKey }: { refreshKey: string }) {
  const titleId = useId();
  const { showToast } = useToast();
  const [requests, setRequests] = useState<GuideRequest[]>([]);
  const [view, setView] = useState<'loading' | 'ready' | 'error' | 'hidden'>('loading');
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [sheetError, setSheetError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const inFlight = useRef(false);
  /** Bumped on every open and action so a slow detail read cannot overwrite newer data. */
  const generation = useRef(0);
  /** One id per request, reused while the guide retries the very same action. */
  const decisions = useRef(new Map<string, { action: string; id: string }>());

  const load = useCallback(async (): Promise<GuideRequest[] | null> => {
    try {
      const rows = await guideOsClient.listGuideRequests();
      setRequests(rows);
      setView('ready');
      return rows;
    } catch (error) {
      setView(isUnavailable(error) ? 'hidden' : 'error');
      return null;
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load, refreshKey]);

  const replace = (fresh: GuideRequest) =>
    setRequests((rows) =>
      rows.map((row) => (row.recipientId === fresh.recipientId ? fresh : row)),
    );

  /** Reloads the list; if the request is gone, closes it and keeps the reason visible. */
  const refreshAfter = async (recipientId: string, message: string) => {
    const rows = await load();
    if (rows?.some((row) => row.recipientId === recipientId)) {
      setSheetError(message);
    } else {
      setSelectedId(null);
      setNotice(message);
    }
  };

  const open = async (recipientId: string) => {
    const current = ++generation.current;
    setSelectedId(recipientId);
    setSheetError(null);
    setNotice(null);
    try {
      const fresh = await guideOsClient.getGuideRequest(recipientId);
      if (current === generation.current) replace(fresh);
    } catch (error) {
      if (current !== generation.current) return;
      const failure = actionFailure(error);
      if (failure.refresh) await refreshAfter(recipientId, failure.message);
      else setSheetError(t.guideRequestErrorRefresh);
    }
  };

  const act = async (recipientId: string, action: Action): Promise<boolean> => {
    if (inFlight.current) return false;
    inFlight.current = true;
    generation.current += 1;
    setBusy(true);
    setSheetError(null);
    const signature = JSON.stringify(action);
    let decision = decisions.current.get(recipientId);
    if (decision?.action !== signature) {
      decision = { action: signature, id: crypto.randomUUID() };
      decisions.current.set(recipientId, decision);
    }
    try {
      const { replayed: _replayed, ...fresh } =
        action.type === 'respond'
          ? await guideOsClient.respondToGuideRequest(recipientId, {
              decisionEventId: decision.id,
              kind: action.kind,
              totalUsd: action.totalUsd,
              comment: action.comment,
            })
          : await guideOsClient.withdrawGuideRequestResponse(recipientId, {
              decisionEventId: decision.id,
            });
      decisions.current.delete(recipientId);
      replace(fresh);
      showToast(
        action.type === 'respond' ? t.guideRequestSentToast : t.guideRequestWithdrawnToast,
      );
      return true;
    } catch (error) {
      if (error instanceof ApiError && error.code === 'idempotency_conflict') {
        decisions.current.delete(recipientId);
      }
      const failure = actionFailure(error);
      if (failure.refresh) await refreshAfter(recipientId, failure.message);
      else setSheetError(failure.message);
      return false;
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  };

  if (view === 'loading' || view === 'hidden') return null;
  const selected = requests.find((row) => row.recipientId === selectedId);

  return (
    <section
      className="guide-operator-requests"
      aria-labelledby={titleId}
      data-testid="go-requests-section"
    >
      <h3 id={titleId} className="guide-operator-section-title">
        {t.guideRequestsTitle}
      </h3>
      {notice ? (
        <p role="alert" className="go-request-notice" data-testid="go-requests-notice">
          {notice}
        </p>
      ) : null}
      {view === 'error' ? (
        <div data-testid="go-requests-error">
          <p role="alert">{t.guideRequestsLoadError}</p>
          <button type="button" className="btn btn-secondary" onClick={() => void load()}>
            {t.retry}
          </button>
        </div>
      ) : requests.length === 0 ? (
        <p className="text-muted" data-testid="go-requests-empty">
          {t.guideRequestsEmpty}
        </p>
      ) : (
        <ul className="go-request-list">
          {requests.map((request) => (
            <li key={request.recipientId}>
              <RequestCard request={request} onOpen={() => void open(request.recipientId)} />
            </li>
          ))}
        </ul>
      )}
      {view === 'ready' && selected ? (
        <RequestSheet
          key={selected.recipientId}
          request={selected}
          busy={busy}
          error={sheetError}
          onClose={() => setSelectedId(null)}
          onAction={(action) => act(selected.recipientId, action)}
        />
      ) : null}
    </section>
  );
}

function StatusLine({ request }: { request: GuideRequest }) {
  const status = requestStatus(request);
  return (
    <span className="go-request-status-block">
      <span
        className={`go-request-status is-${status.tone}`}
        data-testid={`go-request-status-${request.recipientId}`}
      >
        {status.title}
      </span>
      {status.note ? <span className="text-muted">{status.note}</span> : null}
    </span>
  );
}

function RequestCard({ request, onOpen }: { request: GuideRequest; onOpen: () => void }) {
  return (
    <button
      type="button"
      className="card card-pad-sm go-request-card"
      data-testid={`go-request-${request.recipientId}`}
      onClick={onOpen}
    >
      <strong className="guide-operator-wrap">{request.companyName}</strong>
      <span className="guide-operator-wrap">{dates(request)}</span>
      <span className="text-muted guide-operator-wrap">{cityNames(request)}</span>
      <span className="text-muted guide-operator-wrap">{roleName(request)}</span>
      <span className="go-request-pay">
        <strong>{usd(request.totalUsd)}</strong>
        <span className="text-muted">
          {averagePerDay(request.totalUsd, request.dayCount)} {t.guideRequestPerDay}
        </span>
      </span>
      <span className="text-muted">
        {t.guideRequestDeadlineShort} {formatDeadline(request.responseDeadline)}
      </span>
      <StatusLine request={request} />
    </button>
  );
}

function Row({ label, value }: { label: string; value: string }) {
  return (
    <div className="detail-row">
      <span className="detail-label">{label}</span>
      <span className="detail-value guide-operator-wrap">{value}</span>
    </div>
  );
}

function MyResponse({ request }: { request: GuideRequest }) {
  const { kind, totalUsd, comment, state } = request.myResponse;
  if (state !== 'active' || totalUsd === null) return null;
  return (
    <div className="card card-pad-sm go-request-mine" data-testid="go-request-my-response">
      <span className="text-muted">
        {kind === 'counter' ? t.guideRequestMyCounter : t.guideRequestMyAccept}
      </span>
      <strong>
        {usd(totalUsd)} · {averagePerDay(totalUsd, request.dayCount)} {t.guideRequestPerDay}
      </strong>
      {comment ? <span className="guide-operator-wrap">{comment}</span> : null}
    </div>
  );
}

function RequestSheet({
  request,
  busy,
  error,
  onClose,
  onAction,
}: {
  request: GuideRequest;
  busy: boolean;
  error: string | null;
  onClose: () => void;
  onAction: (action: Action) => Promise<boolean>;
}) {
  const [responding, setResponding] = useState(false);
  const [kind, setKind] = useState<GuideRequestResponseKind>('accept_rate');
  const [mode, setMode] = useState<PriceMode>('total');
  const [price, setPrice] = useState('');
  const [comment, setComment] = useState('');
  const choiceName = useId();

  const own = ownPrice(price, mode, request);
  const total = kind === 'accept_rate' ? request.totalUsd : own.total;
  const showForm = responding && canRespond(request);
  const errorLine = error ? (
    <p role="alert" className="go-request-notice" data-testid="go-request-error">
      {error}
    </p>
  ) : null;

  const send = async () => {
    if (total === null) return;
    const sent = await onAction({
      type: 'respond',
      kind,
      totalUsd: total,
      comment: comment.trim() || null,
    });
    if (sent) setResponding(false);
  };

  let footer = null;
  if (showForm) {
    footer = (
      <button
        type="button"
        className="btn btn-primary btn-block"
        disabled={busy || total === null}
        data-testid="go-request-send"
        onClick={() => void send()}
      >
        {busy ? t.guideRequestSending : t.guideRequestSend}
      </button>
    );
  } else if (canRespond(request)) {
    footer = (
      <button
        type="button"
        className="btn btn-primary btn-block"
        data-testid="go-request-respond"
        onClick={() => setResponding(true)}
      >
        {t.guideRequestRespond}
      </button>
    );
  } else if (canWithdraw(request)) {
    footer = (
      <button
        type="button"
        className="btn btn-secondary btn-block"
        disabled={busy}
        data-testid="go-request-withdraw"
        onClick={() => void onAction({ type: 'withdraw' })}
      >
        {t.guideRequestWithdraw}
      </button>
    );
  }

  return (
    <OverlaySheet
      title={showForm ? t.guideRequestRespondTitle : t.guideRequestSheetTitle}
      onClose={onClose}
      footer={footer}
    >
      {showForm ? (
        <div className="go-request-form" data-testid="go-request-form">
          <button
            type="button"
            className="go-calendar-access-back"
            onClick={() => setResponding(false)}
          >
            {t.guideRequestBack}
          </button>
          <p className="guide-operator-wrap">
            <strong>{request.companyName}</strong> · {dates(request)}
          </p>
          <fieldset className="go-request-choice" disabled={busy}>
            <legend>{t.guideRequestChoiceLegend}</legend>
            <label>
              <input
                type="radio"
                name={choiceName}
                checked={kind === 'accept_rate'}
                onChange={() => setKind('accept_rate')}
              />
              <span>
                {t.guideRequestChoiceAccept}: {usd(request.totalUsd)}
              </span>
            </label>
            <label>
              <input
                type="radio"
                name={choiceName}
                checked={kind === 'counter'}
                onChange={() => setKind('counter')}
              />
              <span>{t.guideRequestChoiceCounter}</span>
            </label>
          </fieldset>
          {kind === 'counter' ? (
            <>
              <div className="chip-row">
                <Chip
                  label={t.guideRequestModeTotal}
                  active={mode === 'total'}
                  onClick={() => {
                    setMode('total');
                    setPrice('');
                  }}
                />
                <Chip
                  label={t.guideRequestModePerDay}
                  active={mode === 'perDay'}
                  onClick={() => {
                    setMode('perDay');
                    setPrice('');
                  }}
                />
              </div>
              <label className="go-request-field">
                <span>
                  {mode === 'total'
                    ? t.guideRequestPriceTotalLabel
                    : t.guideRequestPricePerDayLabel}
                </span>
                <input
                  type="text"
                  inputMode="numeric"
                  value={price}
                  disabled={busy}
                  data-testid="go-request-price"
                  onChange={(event) => setPrice(event.target.value)}
                />
              </label>
              {own.error ? (
                <p role="alert" data-testid="go-request-price-error">
                  {own.error}
                </p>
              ) : null}
            </>
          ) : null}
          {total !== null ? (
            <p className="go-request-result" data-testid="go-request-result">
              {t.guideRequestResultTotal}: <strong>{usd(total)}</strong> (
              {averagePerDay(total, request.dayCount)} {t.guideRequestPerDay})
            </p>
          ) : null}
          <label className="go-request-field">
            <span>{t.guideRequestComment}</span>
            <textarea
              rows={3}
              maxLength={COMMENT_LIMIT}
              value={comment}
              disabled={busy}
              data-testid="go-request-comment"
              onChange={(event) => setComment(event.target.value)}
            />
          </label>
          {errorLine}
        </div>
      ) : (
        <div data-testid="go-request-detail">
          {errorLine}
          <StatusLine request={request} />
          <MyResponse request={request} />
          <Row label={t.guideRequestFieldCompany} value={request.companyName} />
          <Row label={t.guideRequestFieldDates} value={dates(request)} />
          <Row label={t.guideRequestFieldCities} value={cityNames(request)} />
          <Row label={t.guideRequestFieldRole} value={roleName(request)} />
          <Row label={t.guideRequestFieldTotal} value={usd(request.totalUsd)} />
          <Row
            label={t.guideRequestFieldAverage}
            value={averagePerDay(request.totalUsd, request.dayCount)}
          />
          <Row
            label={t.guideRequestFieldDeadline}
            value={formatDeadline(request.responseDeadline)}
          />
          {request.language ? (
            <Row label={t.guideRequestFieldLanguage} value={request.language} />
          ) : null}
          {request.groupSize !== null ? (
            <Row label={t.guideRequestFieldGroupSize} value={String(request.groupSize)} />
          ) : null}
          <h4 className="go-request-subtitle">{t.guideRequestPayByDay}</h4>
          <ul className="go-request-days" data-testid="go-request-days">
            {request.days.map((day) => (
              <li key={day.date}>
                <span>{formatDate(day.date)}</span>
                <span>{usd(day.amountUsd)}</span>
              </li>
            ))}
          </ul>
          {request.description ? (
            <>
              <h4 className="go-request-subtitle">{t.guideRequestFieldDescription}</h4>
              <p className="guide-operator-wrap">{request.description}</p>
            </>
          ) : null}
        </div>
      )}
    </OverlaySheet>
  );
}
