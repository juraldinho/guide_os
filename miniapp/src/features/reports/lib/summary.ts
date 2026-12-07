import type { CalendarEntry } from '@/api/types';
import { daysInRange } from '@/features/calendar/lib/dates';
import { isGuideOperatorManaged } from '@/features/calendar/lib/dayStatus';
import type { DateRange, ReportsFilters, ReportsSummary } from './types';

export function calcSummary(
  entries: CalendarEntry[],
  range: DateRange,
  filters: ReportsFilters,
): ReportsSummary {
  const { from, to } = range;
  let tourCount = 0;
  let income = 0;
  let operatorAgreedIncome = 0;
  let operatorUnspecifiedDays = 0;
  const countedOperatorDays = new Set<string>();
  let paidTours = 0;
  let unpaidTours = 0;
  const workDaysSet = new Set<string>();

  entries.forEach((e) => {
    if (e.type === 'day_off') return;
    if (filters.status !== 'all' && e.status !== filters.status) return;
    const operatorManaged = isGuideOperatorManaged(e);
    // Guide Operator has no paid/unpaid fee state — exclude from payment filters.
    if (filters.payment !== 'all') {
      if (operatorManaged || e.payment !== filters.payment) return;
    }
    if (filters.company && !(e.company || '').includes(filters.company)) return;
    if (filters.location && !(e.location || '').includes(filters.location)) return;

    const overlap = daysInRange(e.startDate, e.endDate).filter((d) => d >= from && d <= to);
    if (!overlap.length) return;

    tourCount += 1;
    overlap.forEach((d) => workDaysSet.add(d));
    if (operatorManaged) {
      const money = e.guideOperatorAgreedRemuneration;
      const key = `${e.guideOperatorAssignmentId}:${e.startDate}`;
      if (money && !countedOperatorDays.has(key)) {
        countedOperatorDays.add(key);
        if (money.amountUsd === null) operatorUnspecifiedDays += 1;
        else operatorAgreedIncome += money.amountUsd;
      }
    } else {
      income += (e.income || 0) * overlap.length;
      if (e.payment === 'paid') paidTours += 1;
      else unpaidTours += 1;
    }
  });

  return {
    tourCount,
    workDays: workDaysSet.size,
    income: income + operatorAgreedIncome,
    personalIncome: income,
    operatorAgreedIncome,
    operatorUnspecifiedDays,
    incomeComplete: operatorUnspecifiedDays === 0,
    paidTours,
    unpaidTours,
  };
}
