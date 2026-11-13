// @ts-nocheck — test harness not in app tsconfig.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { INITIAL_ENTRIES } from '@/api/mock/data';
import { __resetMockStore } from '@/api/mock/store';
import { ToastProvider } from '@/components/ui/Toast';
import { CalendarProvider, useCalendar } from '@/features/calendar/CalendarContext';
import { DayDetail } from '@/features/calendar/components/DayDetail';
import { guideOsClient } from '@/api/createClient';
import { ReportsPage } from '@/features/reports/ReportsPage';
import { calcSummary } from '@/features/reports/lib/summary';
import { t } from '@/i18n/strings';

const FILTERS = { status: 'all', payment: 'all', company: '', location: '' };
const RANGE = { from: '2026-11-01', to: '2026-11-30' };

function opEntry(id: string, assignment: string, date: string, amountUsd: number | null) {
  return {
    id, type: 'tour', title: 'GO', startDate: date, endDate: date, status: 'confirmed',
    payment: null, income: null, company: 'Op', source: 'Guide Operator',
    guideOperatorAssignmentId: assignment, guideOperatorVersion: 1,
    guideOperatorAgreedRemuneration: { amountUsd, source: 'manual', version: 1 },
  };
}

describe('agreed Guide Operator remuneration in summary', () => {
  it('sums known amounts once, keeps zero distinct from null and flags incomplete', () => {
    const entries = [
      opEntry('a1', 'A', '2026-11-10', 100),
      opEntry('a1dup', 'A', '2026-11-10', 100),
      opEntry('a2', 'A', '2026-11-12', 0),
      opEntry('b1', 'B', '2026-11-10', 70),
      opEntry('b2', 'B', '2026-11-12', null),
    ];
    const s = calcSummary(entries, RANGE, FILTERS);
    expect(s.operatorAgreedIncome).toBe(170);
    expect(s.operatorUnspecifiedDays).toBe(1);
    expect(s.incomeComplete).toBe(false);
    expect(s.income).toBe(170);
    expect(s.paidTours + s.unpaidTours).toBe(0);
  });

  it('excludes operator amounts under paid/unpaid filters and keeps legacy mock totals', () => {
    const paid = calcSummary([opEntry('a1', 'A', '2026-11-10', 100)], RANGE, { ...FILTERS, payment: 'paid' });
    expect(paid.operatorAgreedIncome).toBe(0);
    const legacy = calcSummary(INITIAL_ENTRIES, { from: '2026-09-01', to: '2026-09-30' }, FILTERS);
    expect(legacy.income).toBe(0);
    expect(legacy.incomeComplete).toBe(true);
  });
});

function Probe() {
  const { openDayDetail, calendarScreen } = useCalendar();
  return (
    <div>
      <button type="button" onClick={() => openDayDetail('2026-09-15')}>open-day</button>
      {calendarScreen === 'day' ? <DayDetail /> : null}
    </div>
  );
}

describe('agreed remuneration in day detail', () => {
  beforeEach(() => { __resetMockStore(); vi.restoreAllMocks(); });
  afterEach(() => cleanup());

  async function open(amountUsd: number | null) {
    const { __testEntries } = await import('@/api/mock/store');
    const entry = __testEntries().find((row) => row.id === 'go_t_accepted_01');
    entry.guideOperatorAgreedRemuneration = { amountUsd, source: 'manual', version: 1 };
    render(<ToastProvider><CalendarProvider><Probe /></CalendarProvider></ToastProvider>);
    await waitFor(() => screen.getByRole('button', { name: 'open-day' }));
    fireEvent.click(screen.getByRole('button', { name: 'open-day' }));
    return waitFor(() => screen.getByTestId('go-agreed-go_t_accepted_01'));
  }

  it('shows an agreed amount without implying payment', async () => {
    const node = await open(100);
    expect(node.textContent).toBe(`${t.guideOperatorAgreedLabel}: $100`);
    expect(screen.queryByText(/оплач|получен/i)).toBeNull();
  });

  it('shows explicit zero and distinguishes unspecified amount', async () => {
    expect((await open(0)).textContent).toBe(`${t.guideOperatorAgreedLabel}: $0`);
    cleanup();
    expect((await open(null)).textContent).toBe(t.guideOperatorAgreedUnspecified);
  });
});

describe('income report terminology', () => {
  afterEach(() => cleanup());

  it('labels agreed income, shows the operator share and never calls it received', async () => {
    vi.spyOn(guideOsClient, 'getReportsSummary').mockResolvedValue({
      tourCount: 2, workDays: 3, income: 250, personalIncome: 0, operatorAgreedIncome: 250,
      operatorUnspecifiedDays: 1, incomeComplete: false, paidTours: 0, unpaidTours: 0,
      tips: 20, totalEarnings: 270, period: { from: '2026-11-01', to: '2026-11-30' },
    });
    render(<ToastProvider><CalendarProvider><ReportsPage /></CalendarProvider></ToastProvider>);
    await waitFor(() => screen.getByTestId('operator-agreed-income'));
    expect(screen.getByText('Договорённый доход')).toBeTruthy();
    expect(screen.getByText('Договорённый доход + чаевые')).toBeTruthy();
    expect(screen.getByText('В том числе согласовано с оператором: $250')).toBeTruthy();
    expect(screen.getByText('Сумма не указана за дней: 1')).toBeTruthy();
    expect(screen.getByText('$250+')).toBeTruthy();
    expect(screen.queryByText(/не получено автоматически/)).toBeNull();
  });
});
