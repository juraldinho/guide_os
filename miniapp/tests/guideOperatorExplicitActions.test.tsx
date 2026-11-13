import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { guideOsClient } from '@/api/createClient';
import { __resetMockStore } from '@/api/mock/store';
import { ApiError } from '@/api/httpClient';
import { ToastProvider } from '@/components/ui/Toast';
import { CalendarProvider } from '@/features/calendar/CalendarContext';
import { GuideOperatorPage } from '@/features/guideOperator/GuideOperatorPage';
import { t } from '@/i18n/strings';

const BASE_ID = 'goasg_samarkand_01';
const DAY_1 = '10000000-0000-4000-8000-000000000001';
const DAY_2 = '10000000-0000-4000-8000-000000000002';

function renderPage() {
  return render(
    <ToastProvider>
      <CalendarProvider>
        <GuideOperatorPage />
      </CalendarProvider>
    </ToastProvider>,
  );
}

function explicitPackage(remuneration: unknown) {
  return {
    schema_version: 'assignment.working_package.v2',
    company_id: '30000000-0000-4000-8000-000000000009',
    source_tour_revision: 1,
    tour: { id: '20000000-0000-4000-8000-000000000001', reference: 'R', title: 'Явный тур',
      start_date: '2026-09-15', end_date: '2026-09-16', timezone: 'Asia/Tashkent',
      city_or_route: 'Хива', language: 'ru', tourist_count: 10, customer_or_agency: null },
    assignment: { id: BASE_ID, guide_os_id: '30000000-0000-4000-8000-000000000001', role: 'accompanying_guide',
      start_date: '2026-09-15', end_date: '2026-09-16', recipient_instructions: 'Инструкции' },
    days: [
      { tour_day_id: DAY_1, date: '2026-09-15', title: 'День 1', city_or_route: 'Хива', instructions: 'А', events: [] },
      { tour_day_id: DAY_2, date: '2026-09-16', title: 'День 2', city_or_route: 'Хива', instructions: 'Б', events: [] },
    ],
    drivers: [], contacts: [], group_summary: null, working_conditions: null, remuneration,
  };
}

const money = {
  schema_version: 'assignment.remuneration.v1', currency: 'USD', scale: 0, default_daily_usd: 50,
  days: [
    { tour_day_id: DAY_1, amount_usd: 50, source: 'default' },
    { tour_day_id: DAY_2, amount_usd: null, source: 'manual' },
  ],
};

async function mockDetail(
  status: string,
  opts: { remuneration?: unknown; unread?: boolean; severity?: string; pendingCritical?: boolean } = {},
) {
  const base = await guideOsClient.getGuideOperatorAssignment(BASE_ID);
  const pkg = explicitPackage(opts.remuneration === undefined ? money : opts.remuneration);
  const detail = {
    ...structuredClone(base!),
    assignment: { ...base!.assignment, status, projectionTourId: null, activeVersionNumber: 1,
      pendingCriticalVersionNumber: opts.pendingCritical ? 2 : null },
    workingPackage: pkg,
    conflictDates: [],
    pendingCriticalVersion: opts.pendingCritical
      ? { versionNumber: 2, severity: 'critical', publishedAt: base!.activeVersion.publishedAt,
          changeSummary: [], workingPackage: pkg, conflictDates: [], sourceEventId: null }
      : null,
    activeVersion: { ...base!.activeVersion, versionNumber: 1, severity: opts.severity ?? 'initial',
      unread: opts.unread ?? false },
    versions: [{ versionNumber: 1, severity: opts.severity ?? 'initial', publishedAt: base!.activeVersion.publishedAt,
      changeSummary: [], workingPackage: pkg, sourceEventId: null }],
  };
  vi.spyOn(guideOsClient, 'getGuideOperatorAssignment').mockResolvedValue(detail as never);
  return detail;
}

async function open() {
  window.history.replaceState(null, '', `/?go_assignment=${BASE_ID}`);
  renderPage();
  expect(await screen.findByText(t.guideOperatorDetailTitle)).toBeInTheDocument();
  await waitFor(() => expect(screen.queryByText(t.guideOperatorDetailLoading)).not.toBeInTheDocument());
}

describe('explicit-day assignment response actions', () => {
  beforeEach(() => {
    __resetMockStore();
    vi.restoreAllMocks();
    vi.spyOn(guideOsClient, 'listGuideOperatorConnections').mockResolvedValue([]);
  });
  afterEach(() => {
    cleanup();
    window.history.replaceState(null, '', '/');
  });

  it('offers accept and decline for an offered explicit-day assignment and shows remuneration', async () => {
    await mockDetail('offered');
    await open();
    expect(screen.getByRole('button', { name: t.guideOperatorAccept })).toBeEnabled();
    expect(screen.getByRole('button', { name: t.guideOperatorDecline })).toBeEnabled();
    const perDay = screen.getAllByTestId('go-day-remuneration').map((node) => node.textContent);
    expect(perDay).toEqual([
      expect.stringContaining('50'),
      expect.stringContaining(t.guideOperatorRemunerationUnknown),
    ]);
    expect(screen.getByText(t.guideOperatorFieldRemuneration)).toBeInTheDocument();
    expect(screen.getByText(/Итого по указанным дням: 50/)).toBeInTheDocument();
    expect(screen.getByText(/Сумма не указана для дней: 1/)).toBeInTheDocument();
  });

  it('states agreement with displayed conditions, including remuneration, before accepting', async () => {
    await mockDetail('offered');
    await open();
    fireEvent.click(screen.getByRole('button', { name: t.guideOperatorAccept }));
    expect(screen.getByTestId('go-accept-conditions')).toHaveTextContent(t.guideOperatorConfirmAcceptConditionsMoney);
  });

  it('uses the conditions-only agreement text when no remuneration is offered, and shows no amounts', async () => {
    await mockDetail('offered', { remuneration: null });
    await open();
    expect(screen.queryByTestId('go-day-remuneration')).toBeNull();
    expect(screen.queryByText(t.guideOperatorFieldRemuneration)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: t.guideOperatorAccept }));
    expect(screen.getByTestId('go-accept-conditions')).toHaveTextContent(t.guideOperatorConfirmAcceptConditions);
  });

  it('does not display malformed remuneration', async () => {
    await mockDetail('offered', { remuneration: { schema_version: 'assignment.remuneration.v1', currency: 'EUR', days: [] } });
    await open();
    expect(screen.queryByTestId('go-day-remuneration')).toBeNull();
  });

  it('accepts once even when the confirmation button is clicked twice', async () => {
    await mockDetail('offered');
    const acceptSpy = vi.spyOn(guideOsClient, 'acceptGuideOperatorAssignment').mockImplementation(async () => {
      await new Promise((resolve) => setTimeout(resolve, 30));
      return { assignmentId: BASE_ID, status: 'accepted', decision: 'accept', decisionEventId: 'evt',
        projectionTourId: null, replayed: false } as never;
    });
    await open();
    fireEvent.click(screen.getByRole('button', { name: t.guideOperatorAccept }));
    fireEvent.click(screen.getByRole('button', { name: t.guideOperatorConfirmYesAccept }));
    fireEvent.click(screen.getByRole('button', { name: t.guideOperatorSubmitting }));
    await waitFor(() => expect(acceptSpy).toHaveBeenCalledTimes(1));
  });

  it('declines through the existing decline call', async () => {
    await mockDetail('offered');
    const declineSpy = vi.spyOn(guideOsClient, 'declineGuideOperatorAssignment').mockResolvedValue({
      assignmentId: BASE_ID, status: 'declined', decision: 'decline', decisionEventId: 'evt',
      projectionTourId: null, replayed: false } as never);
    await open();
    fireEvent.click(screen.getByRole('button', { name: t.guideOperatorDecline }));
    fireEvent.click(screen.getByRole('button', { name: t.guideOperatorConfirmYesDecline }));
    await waitFor(() => expect(declineSpy).toHaveBeenCalledTimes(1));
  });

  it('keeps the dialog usable and shows an error when accept fails', async () => {
    await mockDetail('offered');
    vi.spyOn(guideOsClient, 'acceptGuideOperatorAssignment').mockRejectedValue(
      new ApiError('calendar_conflict', 'conflict', 409),
    );
    await open();
    fireEvent.click(screen.getByRole('button', { name: t.guideOperatorAccept }));
    fireEvent.click(screen.getByRole('button', { name: t.guideOperatorConfirmYesAccept }));
    expect(await screen.findByRole('alert')).toBeInTheDocument();
  });

  it.each(['accepted', 'declined', 'withdrawn', 'cancelled', 'expired'])(
    'shows no offer actions for %s explicit-day assignments',
    async (status) => {
      await mockDetail(status);
      await open();
      expect(screen.queryByRole('button', { name: t.guideOperatorAccept })).toBeNull();
      expect(screen.queryByRole('button', { name: t.guideOperatorDecline })).toBeNull();
    },
  );

  it('offers acknowledgement only for an unread ordinary version of an accepted explicit assignment', async () => {
    await mockDetail('accepted', { unread: true, severity: 'ordinary' });
    await open();
    expect(screen.getByTestId('go-acknowledge')).toBeInTheDocument();
    cleanup();
    vi.restoreAllMocks();
    vi.spyOn(guideOsClient, 'listGuideOperatorConnections').mockResolvedValue([]);
    await mockDetail('accepted', { unread: false, severity: 'ordinary' });
    await open();
    expect(screen.queryByTestId('go-acknowledge')).toBeNull();
  });

  it('offers critical-version decisions for an accepted explicit assignment with a pending critical version', async () => {
    await mockDetail('accepted', { pendingCritical: true });
    await open();
    expect(screen.getByTestId('go-confirm-critical')).toBeInTheDocument();
    expect(screen.getByTestId('go-reject-critical')).toBeInTheDocument();
    expect(screen.queryByTestId('go-acknowledge')).toBeNull();
  });
});
