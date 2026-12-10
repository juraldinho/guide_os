import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { guideOsClient } from '@/api/createClient';
import { __resetMockStore } from '@/api/mock/store';
import { ApiError } from '@/api/httpClient';
import { ToastProvider } from '@/components/ui/Toast';
import { CalendarProvider } from '@/features/calendar/CalendarContext';
import { GuideOperatorPage } from '@/features/guideOperator/GuideOperatorPage';
import { CalendarAccessSection } from '@/features/guideOperator/CalendarAccessSection';
import { t } from '@/i18n/strings';

const CONFIRMED = 'gocon_confirmed_01';
const switchId = (month: string) => `go-calendar-access-switch-${CONFIRMED}-${month}`;

function renderPage() {
  return render(
    <ToastProvider>
      <CalendarProvider>
        <GuideOperatorPage />
      </CalendarProvider>
    </ToastProvider>,
  );
}

async function readyList() {
  renderPage();
  await waitFor(() => {
    expect(screen.getByTestId(`go-calendar-access-${CONFIRMED}`)).toBeTruthy();
  });
}

/** Opens the company's own screen, where the access is managed. */
async function readySection() {
  await readyList();
  fireEvent.click(screen.getByTestId(`go-calendar-access-${CONFIRMED}`));
}

const companyScreen = () => screen.getByTestId(`go-calendar-access-company-${CONFIRMED}`);
const allButton = () =>
  screen.getByTestId(`go-calendar-access-all-${CONFIRMED}`) as HTMLButtonElement;

describe('Guide Operator calendar access UI (GC-2B)', () => {
  beforeEach(() => {
    __resetMockStore();
    vi.restoreAllMocks();
  });

  afterEach(() => {
    cleanup();
  });

  it('shows a row only for confirmed connections with the plain explanation', async () => {
    await readyList();
    const section = screen.getByTestId('go-calendar-access-section');
    expect(within(section).getByText(t.guideOperatorCalendarAccessTitle)).toBeTruthy();
    const intro = screen.getByTestId('go-calendar-access-intro').textContent ?? '';
    expect(intro).toBe(t.guideOperatorCalendarAccessIntro);
    expect(intro).toContain('только');
    expect(intro).toContain('без туров, мест, клиентов и денег');
    expect(intro.toLowerCase()).not.toContain('свобод');
    // Khiva Partners is the only confirmed mock connection; invited, expired,
    // declined and disconnected ones get no block.
    expect(within(section).getAllByTestId(/^go-calendar-access-gocon_/)).toHaveLength(1);
    expect(within(section).getByText('Khiva Partners')).toBeTruthy();
    expect(within(section).queryByText('Silk Road Operator')).toBeNull();
    expect(within(section).getByText(t.guideOperatorCalendarAccessSummaryNone)).toBeTruthy();
    expect(within(section).queryByRole('switch')).toBeNull();
  });

  it('opens a company, goes back and shows what is open in the list', async () => {
    await readySection();
    fireEvent.click(screen.getByTestId(switchId('2026-09')));
    await waitFor(() => {
      expect((screen.getByTestId(switchId('2026-09')) as HTMLButtonElement).disabled).toBe(false);
    });
    fireEvent.click(screen.getByText(t.guideOperatorCalendarAccessBack));
    expect(screen.queryByRole('switch')).toBeNull();
    expect(screen.getByTestId(`go-calendar-access-${CONFIRMED}`).textContent).toContain(
      `${t.guideOperatorCalendarAccessSummaryMonths} 1`,
    );
  });

  it('opens the whole calendar with one button and closes everything again', async () => {
    const update = vi.spyOn(guideOsClient, 'updateGuideOperatorCalendarAccess');
    await readySection();
    fireEvent.click(screen.getByTestId(switchId('2026-09')));
    await waitFor(() => expect(allButton().disabled).toBe(false));

    fireEvent.click(allButton());
    await waitFor(() => expect(allButton().disabled).toBe(false));
    expect(update).toHaveBeenLastCalledWith(CONFIRMED, { fullAccess: true });
    expect(allButton().textContent).toBe(t.guideOperatorCalendarAccessCloseAll);
    expect(within(companyScreen()).getByText(t.guideOperatorCalendarAccessAllOpened)).toBeTruthy();
    expect(screen.queryByRole('switch')).toBeNull();
    fireEvent.click(screen.getByText(t.guideOperatorCalendarAccessBack));
    expect(screen.getByText(t.guideOperatorCalendarAccessSummaryAll)).toBeTruthy();

    fireEvent.click(screen.getByTestId(`go-calendar-access-${CONFIRMED}`));
    fireEvent.click(allButton());
    await waitFor(() => expect(allButton().disabled).toBe(false));
    expect(update).toHaveBeenLastCalledWith(CONFIRMED, { fullAccess: false });
    expect(allButton().textContent).toBe(t.guideOperatorCalendarAccessOpenAll);
    const switches = screen.getAllByRole('switch');
    expect(switches).toHaveLength(12);
    expect(switches.every((el) => el.getAttribute('aria-checked') === 'false')).toBe(true);
  });

  it('does not claim the calendar is open when opening it fails', async () => {
    vi.spyOn(guideOsClient, 'updateGuideOperatorCalendarAccess').mockRejectedValue(
      new TypeError('network'),
    );
    await readySection();
    fireEvent.click(allButton());
    await waitFor(() => {
      expect(screen.getByTestId(`go-calendar-access-error-${CONFIRMED}`)).toBeTruthy();
    });
    expect(allButton().textContent).toBe(t.guideOperatorCalendarAccessOpenAll);
    expect(screen.getAllByRole('switch')).toHaveLength(12);
  });

  it('lists twelve months from the server current month, all off by default', async () => {
    await readySection();
    const block = companyScreen();
    const switches = within(block).getAllByRole('switch');
    expect(switches).toHaveLength(12);
    expect(switches.every((el) => el.getAttribute('aria-checked') === 'false')).toBe(true);
    expect(within(block).getByText('Август 2026')).toBeTruthy();
    expect(within(block).getByText('Июль 2027')).toBeTruthy();
    expect(within(block).queryByText('Июль 2026')).toBeNull();
  });

  it('gives each toggle an accessible name of month and company', async () => {
    await readySection();
    expect(screen.getByRole('switch', { name: 'Сентябрь 2026 — Khiva Partners' })).toBeTruthy();
  });

  it('grants and revokes immediately with the exact months', async () => {
    const update = vi.spyOn(guideOsClient, 'updateGuideOperatorCalendarAccess');
    await readySection();
    fireEvent.click(screen.getByTestId(switchId('2026-09')));
    await waitFor(() => {
      expect(screen.getByTestId(switchId('2026-09')).getAttribute('aria-checked')).toBe('true');
    });
    expect(update).toHaveBeenLastCalledWith(CONFIRMED, {
      grantMonths: ['2026-09'],
      revokeMonths: [],
    });
    await waitFor(() => {
      expect((screen.getByTestId(switchId('2026-09')) as HTMLButtonElement).disabled).toBe(false);
    });
    fireEvent.click(screen.getByTestId(switchId('2026-09')));
    await waitFor(() => {
      expect(screen.getByTestId(switchId('2026-09')).getAttribute('aria-checked')).toBe('false');
    });
    expect(update).toHaveBeenLastCalledWith(CONFIRMED, {
      grantMonths: [],
      revokeMonths: ['2026-09'],
    });
    expect(update).toHaveBeenCalledTimes(2);
  });

  it('keeps granted months after a reload of the section', async () => {
    await guideOsClient.updateGuideOperatorCalendarAccess(CONFIRMED, {
      grantMonths: ['2026-10'],
      revokeMonths: [],
    });
    await readySection();
    expect(screen.getByTestId(switchId('2026-10')).getAttribute('aria-checked')).toBe('true');
    expect(screen.getByTestId(switchId('2026-09')).getAttribute('aria-checked')).toBe('false');
  });

  it('updates optimistically, disables while in flight and does not double submit', async () => {
    let resolve!: (value: {
      connectionId: string;
      grantedMonths: string[];
      fullAccess: boolean;
    }) => void;
    const update = vi
      .spyOn(guideOsClient, 'updateGuideOperatorCalendarAccess')
      .mockImplementation(
        () =>
          new Promise((r) => {
            resolve = r;
          }),
      );
    await readySection();
    const toggle = screen.getByTestId(switchId('2026-09')) as HTMLButtonElement;
    fireEvent.click(toggle);
    expect(toggle.getAttribute('aria-checked')).toBe('true');
    expect(toggle.disabled).toBe(true);
    fireEvent.click(toggle);
    fireEvent.click(screen.getByTestId(switchId('2026-10')));
    expect(update).toHaveBeenCalledTimes(1);
    resolve({ connectionId: CONFIRMED, grantedMonths: ['2026-09'], fullAccess: false });
    await waitFor(() => {
      expect((screen.getByTestId(switchId('2026-10')) as HTMLButtonElement).disabled).toBe(false);
    });
    expect(screen.getByTestId(switchId('2026-09')).getAttribute('aria-checked')).toBe('true');
  });

  it('rolls back with a Russian message when the request fails', async () => {
    vi.spyOn(guideOsClient, 'updateGuideOperatorCalendarAccess').mockRejectedValue(
      new TypeError('network'),
    );
    await readySection();
    fireEvent.click(screen.getByTestId(switchId('2026-09')));
    await waitFor(() => {
      expect(screen.getByTestId(`go-calendar-access-error-${CONFIRMED}`)).toBeTruthy();
    });
    expect(screen.getByTestId(switchId('2026-09')).getAttribute('aria-checked')).toBe('false');
    expect(screen.getByTestId(`go-calendar-access-error-${CONFIRMED}`).textContent).toBe(
      t.guideOperatorCalendarAccessUpdateError,
    );
    expect((screen.getByTestId(switchId('2026-09')) as HTMLButtonElement).disabled).toBe(false);
  });

  it('shows the server validation message on rollback', async () => {
    vi.spyOn(guideOsClient, 'updateGuideOperatorCalendarAccess').mockRejectedValue(
      new ApiError('validation_error', 'Нельзя открыть прошедший месяц.', 400),
    );
    await readySection();
    fireEvent.click(screen.getByTestId(switchId('2026-09')));
    await waitFor(() => {
      expect(screen.getByTestId(`go-calendar-access-error-${CONFIRMED}`).textContent).toBe(
        'Нельзя открыть прошедший месяц.',
      );
    });
    expect(screen.getByTestId(switchId('2026-09')).getAttribute('aria-checked')).toBe('false');
  });

  it('shows an empty hint and no block without confirmed connections', async () => {
    vi.spyOn(guideOsClient, 'getGuideOperatorCalendarAccess').mockResolvedValue({
      connections: [],
      currentMonth: '2026-08',
      maxMonths: 12,
    });
    render(<CalendarAccessSection refreshKey="" />);
    await waitFor(() => {
      expect(screen.getByTestId('go-calendar-access-empty')).toBeTruthy();
    });
    expect(screen.queryByRole('switch')).toBeNull();
    expect(screen.queryByTestId('go-calendar-access-intro')).toBeNull();
  });

  it('shows an error with retry when loading fails', async () => {
    const get = vi
      .spyOn(guideOsClient, 'getGuideOperatorCalendarAccess')
      .mockRejectedValueOnce(new Error('boom'));
    render(<CalendarAccessSection refreshKey="" />);
    await waitFor(() => {
      expect(screen.getByTestId('go-calendar-access-error')).toBeTruthy();
    });
    expect(screen.queryByRole('switch')).toBeNull();
    fireEvent.click(screen.getByText(t.guideOperatorCalendarAccessRetry));
    await waitFor(() => {
      expect(screen.getByTestId(`go-calendar-access-${CONFIRMED}`)).toBeTruthy();
    });
    expect(get).toHaveBeenCalledTimes(2);
  });
});
