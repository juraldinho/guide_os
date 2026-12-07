import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { guideOsClient } from '@/api/createClient';
import { __resetMockStore } from '@/api/mock/store';
import { ApiError } from '@/api/httpClient';
import type { GuideOperatorAssignmentDetail } from '@/api/types';
import { ToastProvider } from '@/components/ui/Toast';
import { CalendarProvider } from '@/features/calendar/CalendarContext';
import { CancellationHistory, GuideCancellation, cancelledBannerText } from '@/features/guideOperator/GuideCancellation';
import { GuideOperatorPage } from '@/features/guideOperator/GuideOperatorPage';
import { t } from '@/i18n/strings';

const DAY_1 = '10000000-0000-4000-8000-000000000001';
const DAY_2 = '10000000-0000-4000-8000-000000000002';

const detail = {
  workingPackage: {
    schema_version: 'assignment.working_package.v2',
    days: [
      { tour_day_id: DAY_1, date: '2026-09-15', title: 'День 1' },
      { tour_day_id: DAY_2, date: '2026-09-16', title: 'День 2' },
    ],
  },
  pendingCriticalVersion: null,
} as unknown as GuideOperatorAssignmentDetail;

const submitButton = () => screen.getByTestId('go-cancel-submit') as HTMLButtonElement;
const type = (value: string) =>
  fireEvent.change(screen.getByLabelText(t.guideOperatorCancelReason), { target: { value } });

beforeEach(() => __resetMockStore());
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('guide cancellation', () => {
  it('needs a day and a word, shows the server message and retries with the same id', async () => {
    const onSubmit = vi.fn()
      .mockRejectedValueOnce(new ApiError('validation_error', 'Некоторые выбранные дни уже отменены.', 400))
      .mockResolvedValue(undefined);
    render(<GuideCancellation detail={detail} submitting={false} onSubmit={onSubmit} />);
    fireEvent.click(screen.getByTestId('go-cancel-open'));
    expect(submitButton().disabled).toBe(true);
    fireEvent.click(screen.getByRole('checkbox', { name: /15\.09\.2026/ }));
    type(' 12 ');
    expect(submitButton().disabled).toBe(true);
    type(' Заболел ');
    fireEvent.click(submitButton());
    await screen.findByText('Некоторые выбранные дни уже отменены.');
    fireEvent.click(submitButton());
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(2));
    expect(onSubmit.mock.calls[0][0]).toMatchObject({ whole: false, dayIds: [DAY_1], reason: 'Заболел' });
    expect(onSubmit.mock.calls[1][0].decisionEventId).toBe(onSubmit.mock.calls[0][0].decisionEventId);
  });

  it('offers only the whole tour while a change is waiting', () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    render(
      <GuideCancellation
        detail={{ ...detail, pendingCriticalVersion: {} as never }}
        submitting={false}
        onSubmit={onSubmit}
      />,
    );
    fireEvent.click(screen.getByTestId('go-cancel-open'));
    expect(screen.queryByRole('checkbox')).toBeNull();
    type('Семья');
    fireEvent.click(submitButton());
    expect(onSubmit.mock.calls[0][0]).toMatchObject({ whole: true, dayIds: [] });
  });

  it('says who cancelled and keeps the reason', () => {
    const own = { actor: 'guide' as const, reason: 'Заболел', whole: true, cancelledAt: '2026-09-14T10:00:00Z',
      days: [{ tourDayId: DAY_1, date: '2026-09-15' }] };
    expect(cancelledBannerText({ ...detail, cancellations: [own] })).toBe(t.guideOperatorCancelledByYouBanner);
    expect(cancelledBannerText(detail)).toBe(t.guideOperatorCancelledBanner);
    render(<CancellationHistory items={[own]} />);
    expect(screen.getByText('Вы: весь тур')).toBeTruthy();
    expect(screen.getByText('Причина: Заболел')).toBeTruthy();
  });

  it('sends the cancellation from the assignment card', async () => {
    const original = guideOsClient.getGuideOperatorAssignment.bind(guideOsClient);
    vi.spyOn(guideOsClient, 'getGuideOperatorAssignment').mockImplementation(async (id) => {
      const row = await original(id);
      return row && row.assignment.status === 'accepted' ? { ...row, cancellationEnabled: true } : row;
    });
    const send = vi.spyOn(guideOsClient, 'cancelGuideOperatorDays')
      .mockResolvedValue({ assignmentId: 'a', status: 'cancelled', whole: true, replayed: false });
    render(
      <ToastProvider>
        <CalendarProvider>
          <GuideOperatorPage />
        </CalendarProvider>
      </ToastProvider>,
    );
    fireEvent.click(await screen.findByRole('button', { name: new RegExp(t.guideOperatorUpcomingTitle) }));
    fireEvent.click(await screen.findByText(/Хива — обновлённая программа/));
    fireEvent.click(await screen.findByTestId('go-cancel-open'));
    type('Болею');
    fireEvent.click(submitButton());
    await screen.findByText(t.guideOperatorCancelledToast);
    expect(send).toHaveBeenCalledTimes(1);
  });
});
