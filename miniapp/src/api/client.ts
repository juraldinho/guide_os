import type {
  AvailabilityPreview,
  AvailabilityPreviewParams,
  CalendarEntry,
  DailyTip,
  CommissionReportsSummary,
  CommissionReportsSummaryParams,
  DayOffFormValues,
  GuideProfile,
  GuideProfilePatch,
  ListPersonalCommissionsOptions,
  ListPersonalPlacesOptions,
  ListOfficialVisitsOptions,
  ListOfficialHistoryOptions,
  MiniAppAnalyticsEventName,
  OfficialCompaniesResult,
  OfficialCompany,
  OfficialHistoryResult,
  OfficialPointsSummary,
  OfficialVisit,
  OfficialVisitsResult,
  GuideOperatorAssignment,
  GuideOperatorAssignmentDetail,
  GuideOperatorAssignmentLists,
  GuideOperatorCancelDaysInput,
  GuideOperatorCancelDaysResult,
  GuideOperatorDecisionInput,
  GuideOperatorDecisionResult,
  GuideOperatorCriticalDecisionInput,
  GuideOperatorCriticalDecisionResult,
  GuideOperatorVersionAcknowledgeInput,
  GuideOperatorVersionAcknowledgeResult,
  GuideOperatorCalendarAccess,
  GuideOperatorCalendarAccessUpdateInput,
  GuideOperatorCalendarAccessUpdateResult,
  GuideOperatorConnection,
  GuideOperatorConnectionDecisionInput,
  GuideOperatorConnectionDecisionResult,
  GuideRequest,
  GuideRequestActionResult,
  GuideRequestRespondInput,
  GuideRequestWithdrawInput,
  PersonalCommission,
  PersonalCommissionInput,
  PersonalPlace,
  PersonalPlaceInput,
  ReportsSummary,
  ReportsSummaryParams,
  TourFormValues,
} from './types';

export interface WriteOptions {
  ackDateWarning?: boolean;
}

/** Optional AbortSignal for official GuideShop reads (timeouts/cancellation). */
export interface GuideShopReadOptions {
  signal?: AbortSignal;
}

export interface GuideOsClient {
  trackAnalyticsEvent(name: MiniAppAnalyticsEventName): Promise<void>;
  listEntries(): Promise<CalendarEntry[]>;
  getEntry(id: string): Promise<CalendarEntry | null>;
  createTour(form: TourFormValues, options?: WriteOptions): Promise<CalendarEntry>;
  updateTour(id: string, form: TourFormValues, options?: WriteOptions): Promise<CalendarEntry>;
  createDayOff(form: DayOffFormValues, options?: WriteOptions): Promise<CalendarEntry>;
  deleteEntry(id: string): Promise<void>;
  updateDayLocations(id: string, locations: Record<string, string>): Promise<CalendarEntry>;
  getProfile(): Promise<GuideProfile>;
  updateProfile(patch: GuideProfilePatch): Promise<GuideProfile>;
  getDailyTip(date: string): Promise<DailyTip>;
  listDailyTips(from: string, to: string): Promise<DailyTip[]>;
  setDailyTip(date: string, amount: number): Promise<DailyTip>;
  getReportsSummary(params: ReportsSummaryParams): Promise<ReportsSummary>;
  getCommissionReportsSummary(
    params: CommissionReportsSummaryParams,
  ): Promise<CommissionReportsSummary>;
  previewAvailability(params: AvailabilityPreviewParams): Promise<AvailabilityPreview>;
  listPersonalPlaces(options?: ListPersonalPlacesOptions): Promise<PersonalPlace[]>;
  getPersonalPlace(id: string): Promise<PersonalPlace | null>;
  createPersonalPlace(input: PersonalPlaceInput): Promise<PersonalPlace>;
  updatePersonalPlace(id: string, input: PersonalPlaceInput): Promise<PersonalPlace>;
  deactivatePersonalPlace(id: string): Promise<void>;
  listPersonalCommissions(
    placeId: string,
    options?: ListPersonalCommissionsOptions,
  ): Promise<PersonalCommission[]>;
  getPersonalCommission(id: string): Promise<PersonalCommission | null>;
  createPersonalCommission(
    placeId: string,
    input: PersonalCommissionInput,
  ): Promise<PersonalCommission>;
  updatePersonalCommission(
    id: string,
    input: PersonalCommissionInput,
  ): Promise<PersonalCommission>;
  deactivatePersonalCommission(id: string): Promise<void>;
  listOfficialCompanies(options?: GuideShopReadOptions): Promise<OfficialCompaniesResult>;
  getOfficialCompany(id: string, options?: GuideShopReadOptions): Promise<OfficialCompany | null>;
  listOfficialVisits(options?: ListOfficialVisitsOptions): Promise<OfficialVisitsResult>;
  getOfficialVisit(id: string, options?: GuideShopReadOptions): Promise<OfficialVisit | null>;
  getOfficialPointsSummary(options?: GuideShopReadOptions): Promise<OfficialPointsSummary>;
  listOfficialHistory(options?: ListOfficialHistoryOptions): Promise<OfficialHistoryResult>;
  listPendingGuideOperatorAssignments(): Promise<GuideOperatorAssignment[]>;
  listGuideOperatorAssignmentLists(): Promise<GuideOperatorAssignmentLists>;
  getGuideOperatorAssignment(
    id: string,
  ): Promise<GuideOperatorAssignmentDetail | null>;
  acceptGuideOperatorAssignment(
    id: string,
    input: GuideOperatorDecisionInput,
  ): Promise<GuideOperatorDecisionResult>;
  declineGuideOperatorAssignment(
    id: string,
    input: GuideOperatorDecisionInput,
  ): Promise<GuideOperatorDecisionResult>;
  cancelGuideOperatorDays(
    id: string,
    input: GuideOperatorCancelDaysInput,
  ): Promise<GuideOperatorCancelDaysResult>;
  acknowledgeGuideOperatorVersion(
    id: string,
    input: GuideOperatorVersionAcknowledgeInput,
  ): Promise<GuideOperatorVersionAcknowledgeResult>;
  confirmGuideOperatorCriticalVersion(
    id: string,
    input: GuideOperatorCriticalDecisionInput,
  ): Promise<GuideOperatorCriticalDecisionResult>;
  rejectGuideOperatorCriticalVersion(
    id: string,
    input: GuideOperatorCriticalDecisionInput,
  ): Promise<GuideOperatorCriticalDecisionResult>;
  listGuideOperatorConnections(): Promise<GuideOperatorConnection[]>;
  confirmGuideOperatorConnection(
    id: string,
    input: GuideOperatorConnectionDecisionInput,
  ): Promise<GuideOperatorConnectionDecisionResult>;
  declineGuideOperatorConnection(
    id: string,
    input: GuideOperatorConnectionDecisionInput,
  ): Promise<GuideOperatorConnectionDecisionResult>;
  getGuideOperatorCalendarAccess(): Promise<GuideOperatorCalendarAccess>;
  updateGuideOperatorCalendarAccess(
    connectionId: string,
    input: GuideOperatorCalendarAccessUpdateInput,
  ): Promise<GuideOperatorCalendarAccessUpdateResult>;
  listGuideRequests(): Promise<GuideRequest[]>;
  getGuideRequest(recipientId: string): Promise<GuideRequest>;
  respondToGuideRequest(
    recipientId: string,
    input: GuideRequestRespondInput,
  ): Promise<GuideRequestActionResult>;
  withdrawGuideRequestResponse(
    recipientId: string,
    input: GuideRequestWithdrawInput,
  ): Promise<GuideRequestActionResult>;
}
