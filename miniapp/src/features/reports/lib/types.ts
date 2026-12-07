export type ReportsPeriod = 'month' | 'year' | 'all';
export type AvailOpenFrom = 'calendar' | 'reports';
export type ThemeMode = 'telegram' | 'light' | 'dark';
export type FilterStatus = 'all' | 'reserved' | 'confirmed';
export type FilterPayment = 'all' | 'paid' | 'unpaid';

export interface DateRange {
  from: string;
  to: string;
}

export interface ReportsSummary {
  tourCount: number;
  workDays: number;
  income: number;
  personalIncome?: number;
  operatorAgreedIncome?: number;
  operatorUnspecifiedDays?: number;
  incomeComplete?: boolean;
  paidTours: number;
  unpaidTours: number;
}

export interface ReportsFilters {
  status: FilterStatus;
  payment: FilterPayment;
  company: string;
  location: string;
}

export interface ReportsState {
  period: ReportsPeriod;
  month: number;
  year: number;
}

export interface AvailabilityState {
  openFrom: AvailOpenFrom;
  useCustom: boolean;
  customFrom: string;
  customTo: string;
}

export interface CalendarAvailContext {
  calendarScreen: 'feed' | 'day';
  selectedDate: string;
  viewMonth: number;
  viewYear: number;
}
