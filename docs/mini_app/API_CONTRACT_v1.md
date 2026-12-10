# Guide OS Mini App — API Contract v1

## Release/navigation update — 2026-10-29

Daily tips endpoints below are deployed to production. Reminder WebApp URLs add `reminder_entry` (positive SQLite row ID as a string) and `reminder_date` (ISO calendar date); these are frontend navigation hints, not auth claims. The client uses the existing session-authenticated `GET /app/v1/entries/{id}`; canonical multi-day IDs come from its response. Missing/foreign/deleted records remain inaccessible; invalid targets are ignored. Successful/not-found navigation consumes only those two query fields, preserving other query/hash data. No new endpoint or trusted body identity was introduced. See [handoff](../REMINDER_MINIAPP_LINK.md).

> Сводка обновлена 2026-10-29 по записанным release evidence: [реализация и окружения](../CURRENT_STATE.md). Исторические PASS относятся к своим датам; эта docs-правка не является новым live-аудитом.

> Version: **v1**
> Base path: `/app/v1`
> Status: **implemented (MA5–MA6)** — routes + initData session auth; dev stub gated by flag
> Last updated: 2026-08-29

## Implementation notes (MA5–MA6)

- Entrypoint: `guide_os_miniapp_api.py`
- Feature flag: `MINI_APP_API_ENABLED=false` by default
- **MA6 auth:** `POST /app/v1/session` with `init_data` → `session_token` (HMAC-SHA256 + `auth_date`)
- Dev auth (tests only): `MINI_APP_API_DEV_AUTH=true` + `dev_user_id`
- Sessions: `miniapp_sessions` table; `Authorization: Bearer <session_token>`
- Optional staging allowlist: `MINI_APP_API_ALLOWLIST`
- Frontend: mock mode by default locally; HTTP client implemented since MA7

## 1. Scope

This contract maps the MA3 React mock client (`miniapp/src/api/client.ts`, `miniapp/src/api/types.ts`) to the implemented Guide OS Web API. All business rules execute in **shared Python services**; routes validate auth, DTOs, idempotency, and map service results to this envelope.

**Out of scope:** official GuideShop mutations, CSV export, multi-currency. Personal places CRUD was subsequently implemented by GSMA; see [GSMA contract](GUIDESHOP_MINIAPP_CONTRACT_GSMA0.md). The original calendar contract below is not a complete inventory of later GuideShop/Guide Operator routes; current route schemas and types live in `web_api/` and `miniapp/src/api/types.ts`.

## 2. Transport

| Rule | Value |
|------|--------|
| Protocol | HTTPS only in production/staging |
| Encoding | JSON, UTF-8 |
| Calendar dates | `YYYY-MM-DD` (business timezone `Asia/Tashkent`) |
| Calendar times | `HH:MM` (24h, local Tashkent) |
| Money | integer USD minor units not used; **integer daily rate in USD** (`income_usd`) matching current bot |
| Public IDs | opaque strings at API boundary (never raw SQLite `INTEGER` ids) |
| Timestamps | ISO 8601 UTC where required (`created_at`, `updated_at`) |

### 2.1 Success envelope

```json
{
  "data": {},
  "meta": {
    "request_id": "req_opaque_string"
  }
}
```

### 2.2 Error envelope

```json
{
  "error": {
    "code": "time_conflict",
    "message": "Время тура пересекается с существующей записью.",
    "details": {}
  },
  "meta": {
    "request_id": "req_opaque_string"
  }
}
```

`message` — safe Russian user-facing text. `details` — machine-readable, form-safe fields only (no stack traces, internal ids, tokens).

### 2.3 Standard error codes

| Code | HTTP | When |
|------|------|------|
| `auth_required` | 401 | No session / expired session |
| `auth_invalid` | 401 | Bad initData signature, stale `auth_date`, wrong bot env |
| `forbidden` | 403 | Authenticated but not allowlisted (staging) or cross-user access |
| `not_found` | 404 | Entry/profile not found for current user |
| `validation_error` | 400 | DTO/schema violation |
| `date_warning` | 409 | Same date, non-overlapping times — save allowed after ack |
| `time_conflict` | 409 | Blocking overlap (time, full-day, day off) |
| `day_off_conflict` | 409 | Day off blocks date |
| `idempotency_replay` | 409 | Same `Idempotency-Key` replay with different body |
| `internal_error` | 500 | Unhandled failure (generic Russian message) |

### 2.4 Conflict response `details` (409)

**`date_warning`**

```json
{
  "conflict_kind": "date_warning",
  "date": "2026-08-28",
  "existing_entry": { /* CalendarEntry */ },
  "ack_field": "ack_date_warning"
}
```

Client retries write with `ack_date_warning: true` in body.

**`time_conflict` / `day_off_conflict`**

```json
{
  "conflict_kind": "time_conflict",
  "date": "2026-08-28",
  "existing_entry": { /* CalendarEntry */ },
  "reason_code": "time_overlap"
}
```

No save until user changes time or date.

## 3. Authentication and session

### 3.1 Bootstrap (no implementation in Step 1)

1. Telegram WebView provides `Telegram.WebApp.initData` (raw query string).
2. Mini App sends **raw** initData to `POST /app/v1/session` (not `initDataUnsafe`).
3. Server validates HMAC with environment bot token, checks `auth_date` freshness window.
4. Server derives `telegram_user_id` only from verified payload.
5. Server resolves Guide OS `user_id` via existing user registration (`register_user`).
6. Server issues short-lived session (HttpOnly cookie **or** bearer token — fixed at implementation; contract accepts either via `Authorization: Bearer` or session cookie).
7. Staging: after auth, enforce allowlist; fail closed if not allowed.

### 3.2 Session endpoints

#### `POST /app/v1/session`

Request:

```json
{
  "init_data": "query_id=...&user=...&auth_date=...&hash=..."
}
```

Response `data`:

```json
{
  "session_expires_at": "2026-08-29T12:00:00Z",
  "user": {
    "telegram_id": "3847291056",
    "display_name": "Алишер Каримов"
  }
}
```

#### `DELETE /app/v1/session`

Response `data`: `{}`

### 3.3 Request auth

All endpoints below require valid session. Missing/invalid → `auth_required` / `auth_invalid`. **Never** accept `user_id` from client body/query for authorization.

## 4. Idempotency (writes)

Mutating endpoints accept header:

```http
Idempotency-Key: <opaque-client-generated-uuid>
```

| Rule | Behavior |
|------|----------|
| Scope | Per user + endpoint + key |
| TTL | ≥ 24h (implementation detail) |
| Same key + same body | Return original success response |
| Same key + different body | `idempotency_replay` 409 |
| Applies to | `POST /tours`, `POST /day-offs`, `POST /tours/{id}/copy`, `PATCH` writes, `DELETE` |

## 5. Shared enums

```text
entry_type:     tour | day_off
status:         reserved | confirmed
payment_status: paid | unpaid
source:         guide_os_bot | mini_app
reports_period: month | year | all   (query helper; server uses from/to)
filter_status:  all | reserved | confirmed
filter_payment: all | paid | unpaid
```

## 6. Core schemas

### 6.1 `CalendarEntry` (response)

Maps mock `CalendarEntry`; field names **camelCase in JSON** to match frontend types.

```json
{
  "id": "ent_abc123",
  "type": "tour",
  "title": "Обзорный Самарканд",
  "startDate": "2026-08-28",
  "endDate": "2026-08-28",
  "startTime": "09:00",
  "endTime": "14:00",
  "status": "reserved",
  "payment": "unpaid",
  "income": 100,
  "company": "Silk Road Travel",
  "location": "Самарканд",
  "note": "Группа 8 человек",
  "source": "Guide OS bot",
  "dayLocations": {
    "2026-08-22": "Ташкент",
    "2026-08-23": "Самарканд"
  },
  "groupId": "grp_uuid",
  "createdAt": "2026-08-28T10:00:00Z",
  "updatedAt": "2026-08-28T10:00:00Z"
}
```

| Field | Type | Notes |
|-------|------|-------|
| `id` | string | Public entry id |
| `type` | enum | `tour` \| `day_off` |
| `title` | string | Tour display name (**DB gap** — see §12) |
| `startDate`, `endDate` | string | ISO date |
| `startTime`, `endTime` | string \| null | Both null = full-day |
| `status` | enum | Tours only |
| `payment` | enum | Tours only |
| `income` | integer | Daily rate USD; `0` for day off |
| `company` | string? | |
| `location` | string? | Default location (`city` in DB) |
| `note` | string? | |
| `source` | string | `guide_os_bot` \| `mini_app` |
| `dayLocations` | object? | `date → location` overrides (**DB gap**) |
| `groupId` | string? | Multi-day group (`tour_group_id`) |

Day off: `title` may be `"Выходной"`; `status`/`payment` omitted or null.

### 6.2 `TourWriteBody` (create / full update)

Maps mock `TourFormValues`. Server derives `startTime`/`endTime` from `useTime`.

```json
{
  "title": "Обзорный Самарканд",
  "startDate": "2026-08-28",
  "endDate": "2026-08-28",
  "useTime": true,
  "startTime": "09:00",
  "endTime": "14:00",
  "company": "Silk Road Travel",
  "location": "Самарканд",
  "income": 100,
  "status": "reserved",
  "payment": "unpaid",
  "note": "",
  "ack_date_warning": false
}
```

Validation:

- `title` required, non-empty trim
- `endDate` ≥ `startDate`
- if `useTime`: `startTime` < `endTime`, both required
- if not `useTime`: times stored as null (full-day)
- `income` ≥ 0

### 6.3 `DayOffWriteBody`

```json
{
  "startDate": "2026-08-10",
  "endDate": "2026-08-10",
  "ack_date_warning": false
}
```

### 6.4 `DayLocationsPatch`

```json
{
  "locations": {
    "2026-08-22": "Ташкент",
    "2026-08-23": "Самарканд"
  }
}
```

Keys must be dates within the entry's group span.

### 6.5 `GuideProfile`

```json
{
  "name": "Алишер Каримов",
  "telegramId": "3847291056",
  "types": [
    { "type": "local", "label": "Локальный гид", "geo": ["Самарканд"] }
  ],
  "notifications": { "enabled": true, "time": "08:00" }
}
```

`types` — **read-only in v1** until schema exists (§12).

### 6.6 `ProfilePatch`

```json
{
  "name": "Алишер Каримов",
  "notifications": { "enabled": true, "time": "08:00" }
}
```

### 6.7 `ReportsSummary`

Matches MA3 `calcSummary` output (five metrics).

```json
{
  "tourCount": 4,
  "workDays": 12,
  "income": 490,
  "paidTours": 1,
  "unpaidTours": 3,
  "period": {
    "from": "2026-08-01",
    "to": "2026-08-28"
  }
}
```

Rules:

- Exclude `day_off` from tour counts and income
- `workDays` = **unique** dates with ≥1 matching tour day in range (not sum of per-tour days)
- `income` = Σ (`daily income` × overlapping days in range) per matching tour
- `paidTours` / `unpaidTours` = count of **tour records/groups** with any overlap in range (per MA3: one row per DB tour row / mock entry — document Step 2 alignment for multi-day groups)

### 6.8 `AvailabilityPreviewRequest`

```json
{
  "from": "2026-09-01",
  "to": "2026-09-30",
  "format": "text"
}
```

`format`: `text` (default) | `structured`

### 6.9 `AvailabilityPreviewResponse`

```json
{
  "heading": "Свободные даты в сентябре:",
  "text": "Свободные даты в сентябре: 1–3 сентября, 5 сентября и 7–10 сентября.",
  "freeDates": ["2026-09-01", "2026-09-02"],
  "ranges": [{ "start": "2026-09-01", "end": "2026-09-03" }]
}
```

Only **fully free** dates (no tour, reserved, confirmed, day off, timed partial). Partial-day gaps excluded from export text (D-029).

## 7. Time and conflict semantics

| Case | Rule |
|------|------|
| Full-day | `startTime` and `endTime` both null |
| Timed | both non-null, same calendar day in MVP |
| Invalid | exactly one time null → `validation_error` |
| Legacy bot tour | null times → full-day |
| Day off | always full-day; blocks entire date |
| Same date, non-overlapping times | `date_warning` 409; save after `ack_date_warning` |
| Overlapping times | `time_conflict` 409 |
| Full-day vs anything on date | `time_conflict` 409 |
| Day off on date | `day_off_conflict` 409 |

Overlap test (timed): `new_start < existing_end AND existing_start < new_end`. Touching boundaries (09–12 and 12–15) **do not** overlap.

**Logic lives in service layer** (`tour_service` extension), not handlers or routes.

## 8. User scoping (fail closed)

- Every query/mutation filters by session `user_id`.
- Public id lookup must include `user_id` constraint.
- Cross-user id → `not_found` (not `forbidden` leakage).
- GuideShop cross-user resolution pattern applies where relevant.

## 9. Endpoints

### 9.1 Calendar entries — `listEntries()`

#### `GET /app/v1/entries`

Query:

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| `from` | date | yes | Range start |
| `to` | date | yes | Range end inclusive |

Response `data`:

```json
{
  "entries": [ /* CalendarEntry[] */ ]
}
```

Includes tours and day offs overlapping range. Multi-day groups returned as one logical entry per group row strategy — **Step 2 must align**: prefer one `CalendarEntry` per `tour_group_id` with span min/max dates, or per-day rows with shared `groupId` (mock uses single row per group when created via Mini App; bot may have per-day rows).

**Recommendation for v1:** collapse by `groupId` in read mapper when rows share group + common fields.

### 9.2 Single entry — `getEntry(id)`

#### `GET /app/v1/entries/{entry_id}`

Response `data`: `CalendarEntry`

### 9.3 Create tour — `createTour(form)`

#### `POST /app/v1/tours`

Body: `TourWriteBody`  
Headers: `Idempotency-Key`  
Response `data`: `CalendarEntry`

On multi-day (`startDate` ≠ `endDate`), response includes full span; client may open day-location refinement flow.

### 9.4 Update tour — `updateTour(id, form)`

#### `PATCH /app/v1/entries/{entry_id}`

Body: `TourWriteBody` (partial allowed for PATCH semantics in implementation; mock sends full form)  
Headers: `Idempotency-Key`  
Response `data`: `CalendarEntry`

Group updates apply to whole `tour_group_id` where applicable (company, status, payment, income, note, times default).

### 9.5 Create day off — `createDayOff(form)`

#### `POST /app/v1/day-offs`

Body: `DayOffWriteBody`  
Headers: `Idempotency-Key`  
Response `data`: `CalendarEntry`

### 9.6 Delete — `deleteEntry(id)`

#### `DELETE /app/v1/entries/{entry_id}`

Headers: `Idempotency-Key`  
Response `data`: `{}`

Deletes entire multi-day group when entry belongs to group.

### 9.7 Copy tour (Mini App flow; not in `GuideOsClient` interface)

#### `POST /app/v1/entries/{entry_id}/copy`

Body:

```json
{
  "startDate": "2026-09-01",
  "endDate": "2026-09-01",
  "ack_date_warning": false
}
```

Headers: `Idempotency-Key`  
Response `data`: `CalendarEntry` (new entry)

Equivalent to mock `copyTour` → `createTour` with prefilled fields.

### 9.8 Day locations — `updateDayLocations(id, locations)`

#### `PATCH /app/v1/entries/{entry_id}/day-locations`

Body: `DayLocationsPatch`  
Headers: `Idempotency-Key`  
Response `data`: `CalendarEntry`

### 9.9 Profile — `getProfile()` / `updateProfile(patch)`

#### `GET /app/v1/profile`

Response `data`: `GuideProfile`

#### `PATCH /app/v1/profile`

Body: `ProfilePatch`  
Headers: `Idempotency-Key`  
Response `data`: `GuideProfile`

Maps to `get_user_profile`, `update_user_display_name`, `get_user_notification_settings`, `set_notifications_enabled`, `set_notification_time`.

### 9.10 Reports summary (MA3 client-side today)

#### `GET /app/v1/reports/summary`

Query:

| Param | Type | Description |
|-------|------|-------------|
| `from` | date | Period start |
| `to` | date | Period end |
| `status` | enum | `all` \| `reserved` \| `confirmed` |
| `payment` | enum | `all` \| `paid` \| `unpaid` |
| `company` | string? | Substring filter (optional v1) |
| `location` | string? | Substring filter (optional v1) |

Response `data`: `ReportsSummary`

Client maps `reportsPeriod` month/year/all to `from`/`to` locally. A selected year always uses January 1 through December 31 so planned future tours within that year are included.

### 9.11 Availability preview (MA3 client-side today)

#### `POST /app/v1/availability/preview`

Body: `AvailabilityPreviewRequest`  
Response `data`: `AvailabilityPreviewResponse`

Server uses shared formatter (port from `miniapp/src/features/reports/lib/availability.ts` to Python service in Step 2) so bot and Mini App do not diverge.

## 10. `GuideOsClient` → HTTP mapping

| Mock method | HTTP |
|-------------|------|
| `listEntries()` | `GET /app/v1/entries?from=&to=` (client picks range from UI context) |
| `getEntry(id)` | `GET /app/v1/entries/{id}` |
| `createTour(form)` | `POST /app/v1/tours` |
| `updateTour(id, form)` | `PATCH /app/v1/entries/{id}` |
| `createDayOff(form)` | `POST /app/v1/day-offs` |
| `deleteEntry(id)` | `DELETE /app/v1/entries/{id}` |
| `updateDayLocations(id, locs)` | `PATCH /app/v1/entries/{id}/day-locations` |
| `getProfile()` | `GET /app/v1/profile` |
| `updateProfile(patch)` | `PATCH /app/v1/profile` |
| *(Reports UI)* | `GET /app/v1/reports/summary` |
| *(Free-dates UI)* | `POST /app/v1/availability/preview` |
| *(Copy tour UI)* | `POST /app/v1/entries/{id}/copy` |

Future `GuideOsClient` extension (MA7): add `getReportsSummary`, `previewAvailability`, `copyEntry` without breaking existing methods.

## 11. Bot parity notes (non-API)

Telegram bot keeps date-level conflict **warnings** with user confirm. Mini App uses time-level blocking. Both must call the same write service; bot handler may map `date_warning` to Telegram confirm UX without exposing HTTP.

## 12. Explicit schema gaps (not in current DB)

Current `tours` table (`database/db.py`): `id`, `user_id`, `company`, `city`, `start_date`, `end_date`, `status`, `income`, `payment_status`, `note`, `entry_type`, `tour_group_id`, `created_at`.

**Not present today — required for Mini App parity:**

| Field / table | Purpose |
|---------------|---------|
| `title` (or agreed mapping) | Tour display name in Mini App |
| `start_time`, `end_time` | Timed tours |
| `source` | `guide_os_bot` vs `mini_app` |
| `day_locations` storage | Per-day location overrides (JSON column or child table) |
| `guide_types` / geography | Profile `types[]` (read-only mock today) |

**Naming mapping:** API `location` ↔ DB `city`.

Step 2 migrations must be additive, backup-tested, default null for legacy rows.

## 13. Versioning

- Breaking changes → `/app/v2`
- v1 additive fields allowed in JSON responses
- Clients ignore unknown fields

## 14. References

- `miniapp/GUIDE_OS_miniapp_INTEGRATION_FOUNDATION.md`
- `docs/mini_app/DECISIONS.md` (D-007, D-009, D-029)
- `miniapp/src/api/types.ts`
- `miniapp/src/features/reports/lib/summary.ts`
- `miniapp/src/features/reports/lib/availability.ts`

## Subsequent contract extensions

Daily tips now use the implemented day-scoped API and additive report fields documented below. One amount per authenticated user/date, independent of tours; production release 2026-10-27. See `../TIPS_ROADMAP.md`.

GuideShop personal-place/commission and official read-only composition endpoints were subsequently implemented through GSMA0–GSMA10. See `GUIDESHOP_MINIAPP_ROADMAP.md` and `GUIDESHOP_SUBMODULES_CONTRACT_GSMA7.md`; the original calendar schemas above retain their scope.


## Daily tips — owner-activated Mini App-first extension (2026-10-22)

All routes require the existing bearer Mini App session and return the standard
`data` / safe `error` envelope. Owner identity is resolved only from that session.

| Method / route | Input | `data` |
|---|---|---|
| GET `/app/v1/daily-tips/{date}` | strict ISO calendar date | `{ "date": "2026-10-22", "amount": 20 }`; absent amount is 0 |
| GET `/app/v1/daily-tips?from=…&to=…` | inclusive ordered ISO bounds | `{ "tips": [{ "date": "2026-10-22", "amount": 20 }] }` |
| PUT `/app/v1/daily-tips/{date}` | exactly `{ "amount": 20 }` | saved `{date, amount}` |

Dates are Asia/Tashkent calendar dates, passed verbatim without UTC conversion.
Allowed dates: `0001-01-01` through `9999-12-31`. Reads select stored rows only;
large valid ranges do not expand into daily arrays. Duplicate/missing/unknown range
query parameters fail validation. Amount is integer USD in `0…1_000_000_000`;
bools, fractional JSON numbers, strings, negatives and overflow are rejected.
This bound keeps even all possible dates' tips inside JavaScript safe integer.
Positive PUT replaces the day's total, zero removes it. PUT is naturally idempotent;
no separate Idempotency-Key is required. Extra body keys (including `user_id`) fail.
Invalid input returns HTTP 400 `validation_error`; missing/expired/revoked auth uses
the existing auth error envelope. No DELETE or client-supplied owner identifier.

`GET /app/v1/reports/summary` adds `tips` and `totalEarnings` while `income` retains
its existing tour-income meaning. `totalEarnings = income + tips`. Tour-specific
status/payment/company/location filters never filter tips; tips use the requested
date period. Guide Operator entries without fee still contribute no tour income.
Mini App all-time income requests use the full valid calendar range, including
past/future tips-only dates. Availability and GuideShop commissions remain separate.

Telegram bot UX/statistics are deferred; no deployment is implied by this extension.

## Google Calendar — GC3c: MVP disconnect policy

Owner-approved product contract, 2026-11-05. This decision supersedes the earlier
requirement to attempt remote revocation on ordinary disconnect. It does not declare
GC3c implemented or authorize deployment; HTTP route details remain in GC3c scope.

- The user action «Отключить» removes local credentials and drafts, stops further
  synchronization and preserves created tours. Generation/attempt invalidation and
  stale-write guards remain required; retained deduplication links are preserved.
- Reconnection uses a new OAuth flow and is permitted only if the account is not
  blocked by an existing fence. A new OAuth flow must not bypass a fence.
- The user revokes Google permissions separately in Google Account. This action
  does not itself clear a local fence or prove settlement of an earlier remote request.
- Remote revoke is unavailable through the user-facing API until recovery is
  implemented. Do not expose `revoke=True` or invoke provider revoke automatically
  as part of ordinary disconnect. Existing low-level revocation coordination is retained.
- All existing fences and publication barriers remain in force, without cleanup,
  force-clear or bypass. Disconnect and reconnect must not reset them.

Roadmap and recovery boundary: `GOOGLE_CALENDAR_ROADMAP.md`, GC3b2r and GC3c.

## Google Calendar — GC5 manual candidate loading (local implementation, 2026-11-06)

`POST /app/v1/google-calendar/accounts/{account}/load` requires a real, live bearer
Mini App session and the existing default-off Google integration flag. The account
selector is owner-scoped; identity is taken exclusively from the session. Input is
exactly `{ "generation": 123 }`, a positive integer obtained from connections or
calendar listing. No owner, calendar list, window, endpoint or revoke overrides.
Only currently explicitly selected calendars of that owned connection are scanned.
An empty selection or more than 100 selected calendars fails validation before IO.
No Mini App load button or candidate preview is added by this backend scope.

Owner approved P2 on 2026-11-06: the business window is `[00:00 today, 00:00 the
same date twelve calendar months later)` in `Asia/Tashkent`. February 29 clamps
to February 28 in the following year. This is not 365 days. Include occurrences
with `start < windowEnd && end > windowStart`; ignore creation timestamps. Ongoing
occurrences retain their full start/end, including past dates. All-day dates stay
calendar dates, with Google exclusive end converted to an inclusive editable end.
Timed intervals are converted to Asia/Tashkent, retaining source temporal objects.
Overnight/multi-day timed intervals and sub-minute precision carry
`requiresManualCorrection=true`; GC5 never confirms them or creates tours.
Offset-free times require an explicit IANA zone; ambiguous/nonexistent local times,
invalid intervals and unexpected unexpanded series fail the calendar scan closed.
Supported RFC3339 points use seconds and at most six fractional digits; leap seconds
and higher precision are rejected rather than silently changing temporal identity.

Google GET uses a fixed, encoded calendar events path, `singleEvents=true`,
`showDeleted=true`, `timeZone=Asia/Tashkent`, and a two-day query margin on both
sides to cover floating all-day dates in other calendar zones. Exact local filtering
still uses the unpadded window. No `created`/`updatedMin` filtering or sync tokens.
Limits: 250 items/page, 100 pages/calendar, 64 KiB/response and existing provider
request timeouts. Empty pages with a next token continue; repeated tokens, malformed
pages, conflicting duplicates or limits fail the whole calendar, not a partial page.

HTTP 200 uses the normal `data` envelope, for example:

```json
{
  "status": "partial",
  "generation": 124,
  "window": {
    "from": "2026-11-06T00:00:00+05:00",
    "toExclusive": "2027-11-06T00:00:00+05:00",
    "timezone": "Asia/Tashkent"
  },
  "calendars": [
    {"calendarId": "opaque-calendar-a", "status": "loaded", "candidates": 3, "suppressed": 1, "removed": 1, "skipped": 2},
    {"calendarId": "opaque-calendar-b", "status": "failed", "error": "provider_unavailable"}
  ]
}
```

Top-level status is `loaded`, `partial` or `failed`. Each complete calendar commits
atomically; a failure on another calendar does not undo earlier successful calendars.
`candidates` counts candidate upserts, not newly created identities; `removed` counts
explicit cancellation markers processed, possibly affecting several known children.
`suppressed` counts ignored/linked/tombstoned occurrences not made into candidates;
`skipped` counts ordinary events outside the exact window. Identical duplicate
occurrences within a scan count once. Per-calendar safe errors are
`provider_unavailable`, `reauthorization_required`, `provider_invalid`. No event
content or credentials are returned. Preflight auth/config/readiness, stale lifecycle,
fence and storage failures retain existing safe HTTP errors (400/401/403/409/503;
preflight transient provider failures can return 502).

A new load and every explicit successful selection save advance connection generation
without purging credentials, drafts, rates or source links. Calendar listing also
advances it if a previously selected calendar disappears. Existing candidates adopt
the new generation without changing their content. Old generations cannot publish,
including select-none/select-again ABA, reconnect/disconnect, a newer load, refreshed
credentials or a new grant fence/publication barrier. Read the latest generation
again before another explicit write. Each publication rechecks the selected set and
credential/publication snapshot in the same SQLite write transaction. Provider IO
holds no SQLite write lock. A lifecycle/fence race aborts with the existing safe 409,
not a successful partial-publication claim.

Recurring identity is the GC2 calendar namespace plus series/original-start identity;
moved actual dates do not change it. Reload updates the source revision/snapshot,
while preserving the entire previous draft and explicit/unknown rate for GC6 review.
New candidates have unknown rate, reserved/unpaid defaults. Ignore, source-removed,
linked and tour-deleted dispositions never reset automatically. Explicit cancelled
instances use original-start identity; minimal id-only markers resolve known aliases.
Explicit parent cancellation suppresses known unconfirmed children and records a
barrier for future children. Linked tours remain unchanged; their retained source
revision receives a `cancelled:` marker while logical link/confirmation evidence stays.

Absence from any page, completed window or selection is never deletion evidence.
A failed/incomplete calendar applies neither candidates nor cancellation markers.
Google cancellation markers can disappear; GC5 only processes markers actually
returned, with no claim of full historical deletion coverage. No sync checkpoint,
background worker, recovery, preview/editing API, tour conversion or Google writes.
Local disconnect and existing grant fences are unchanged. Live/staging validation,
including real provider recurrence/deletion behavior and WebView OAuth, remains gated.

Primary provider references checked on 2026-11-06:
[events.list](https://developers.google.com/workspace/calendar/api/v3/reference/events/list),
[event resource](https://developers.google.com/workspace/calendar/api/v3/reference/events),
[recurring events](https://developers.google.com/workspace/calendar/api/guides/recurringevents).

Local verification recorded on 2026-11-06: Google targeted suite 382 passed; full
backend 2323 passed, 1 skipped; frontend 417 passed and build PASS; whitespace/layer
checks PASS. Tests use fake Google transports and temp databases. These results do
not authorize activation or establish live provider/release readiness.

## Google Calendar — GC6 drafts, review and ignore (local implementation, 2026-11-07)

GC6 adds the Mini App **manual-load button** using the existing GC5 POST load route.
It uses saved selection/generation, never unsaved checkboxes or a client window.
The P2 window is unchanged. Loaded/empty/partial/failed results are distinct; no
candidate is silently converted. At the GC6 boundary no enabled create/confirm action
was exposed; the separate GC7 confirmation flow is documented below.

All candidate routes require the same real bearer Mini App session, owned account,
default-off integration flag and effective credential/fence/publication readiness.
`{id}` is an opaque positive decimal source-row selector, not a Google event ID or
proof of ownership. Queries always include session owner and account. Reads are
point-in-time snapshots; every mutation rechecks readiness, generation and version
inside its SQLite write transaction. Client ownership fields are never accepted.

| Method / suffix under `/app/v1/google-calendar/accounts/{account}` | Input | Result |
|---|---|---|
| GET `/candidates` | required `generation`, optional `after` cursor | `{generation,candidates,nextCursor}`; 50 items/page |
| GET `/candidates/{id}` | required `generation` | sanitized draft detail |
| PUT `/candidates/{id}` | exactly `{generation,version,draft,dailyRate,reviewSource,intervalReviewed}` | saved detail with a fresh version |
| POST `/candidates/{id}/ignore` | exactly `{generation,version}` | `{ignored:true,generation}` |

No other query keys or repeated query values; mutations accept no query parameters.
Generation is a positive JSON integer for mutations. IDs/cursors are canonical
positive decimal strings (initial `after=0` is accepted). Stale/missing/foreign
candidate or version returns safe HTTP 409 `candidate_stale`; callers refresh before
retrying. Existing auth/config/fence/reauthorization errors remain in force.
Validation returns 400 and leaves the prior saved draft untouched. Ignore replay
with an obsolete version can return 409; list refresh confirms its hidden state.

Summary fields: `id`, `generation`, opaque `version`, `state` (`candidate` or
`source_removed`), `sourceLabel`, `title`, `startDate`, `endDate`, `dailyRate`,
`estimatedTotal`, `sourceChanged` (boolean or null), `requiresCorrection`.
Lists omit notes and the raw provider snapshot. Detail additionally returns `draft`,
`source` (current normalized editable fields), and `sourceInterval` (only original
start/end date/dateTime/timeZone strings). No credentials, creator/attendees, raw
source identity, owner ID or arbitrary provider fields. Text is rendered as text,
never source HTML. Cancelled-source detail has null draft/source/interval and is
read-only; users may ignore its retained minimal notice.

`draft` is exactly `{title,city,notes,startDate,endDate,startTime,endTime,status,
paymentStatus}`. Title is nonempty, max 1024 chars; city max 4096; notes max 32768.
Dates are strict valid ISO calendar dates, inclusive and ordered. There is no
"today" clamp: complete ongoing/multi-day dates remain editable. Times are either
both null or valid HH:mm with end strictly after start, using the existing tour
interval validation boundary. For multi-day drafts this is a daily time pair,
not a continuous Google interval. Status is reserved/confirmed; paymentStatus is
unpaid/paid; fresh candidates visibly default to reserved/unpaid. These are draft
fields and never change working days, availability or financial reports.

`dailyRate` is **null or a canonical decimal string**, from `"0"` through
`"9223372036854775807"`. Null means unknown; `"0"` is an explicitly entered zero.
Strings avoid JavaScript precision loss for the existing SQLite integer range.
Empty strings, numbers/bools, signs, leading zeros and fractions fail validation.
No automatic division of total price. Unknown can be saved as a draft; GC7 will
separately require an explicit valid rate before conversion. `estimatedTotal` is a
server-calculated decimal string for valid, corrected saved dates/rate, otherwise
null. It is rate times all inclusive days, including past days, and is not income.
Unsaved form changes do not display a fabricated live financial total.

GC5 now retains `draftSourceRevision` and optional `intervalReviewedRevision` inside
existing candidate snapshot JSON (no schema migration). Reload updates the source
snapshot/revision while preserving the complete prior draft, explicit/unknown rate
and review metadata. `sourceChanged=true` means a different current source revision;
null means an older candidate has no review baseline. Saving edits alone does not
acknowledge a source change. `reviewSource=true` explicitly records the current
source revision as viewed, without applying source fields to the draft.

Unsupported Google interval/precision requires correction and explicit
`intervalReviewed=true` before saving the corrected draft. This never bypasses
invalid dates, missing title, malformed clock values or overnight time pairs.
Review is bound to the exact source revision; a new unsupported source revision
requires review again. Original temporal values remain available for comparison.
Ignore uses existing durable suppression and removes draft content, not tours;
repeated loads do not restore it. Source cancellation removes private draft content
and is shown as a retained minimal notice, without changing imported tours.

UI discards pending candidate results when its account/generation/lifecycle context
changes or unmounts. Stale/auth/recovery errors hide editing and block load until
explicit status refresh. Invalid input retains the local form for correction.
Local disconnect still purges credentials/drafts, preserves links/tours, and cannot
clear a fence. GC6 itself adds no recovery, sync worker, Google write or conversion.
Staging/device/live OAuth/provider/proxy-log validation remains open.

Local GC6 verification (2026-11-07, current working tree): Google backend targeted
419 passed; full backend 2360 passed, 1 skipped; frontend 431 passed; TypeScript/Vite
build and whitespace/layer checks PASS. Browser inspection used a synthetic local
mock flow and verified manual load, full dates/defaults, explicit zero, persistent
edits after source change, and ignore surviving reload. The first Reports timing
failure passed isolated and in final full frontend runs without unrelated changes.
No real provider/device/OAuth validation, activation or release readiness is implied.

## Google Calendar — GC7 single-candidate confirmation (local implementation, 2026-11-07)

`POST /app/v1/google-calendar/accounts/{account}/candidates/{id}/confirm`
requires the real bearer Mini App session and default-off integration flag. Body has
exactly `generation` (positive integer), `version` (the saved candidate's 64-character
lowercase hex version), `requestId` (canonical lowercase UUIDv4) and `conflictToken`
(null initially, or a returned 64-character lowercase hex token). Owner identity,
replacement draft fields, rates, dates and group IDs are never accepted in this body.
Edit/save the draft first, then explicitly review and confirm its saved version.

The first successful confirmation atomically validates effective credential readiness,
generation, grant fence/publication barrier, exact draft/source review, explicit daily
rate and existing tour validation; reads the authoritative calendar; creates the normal
personal tour/group; retains the source link and minimal request/result receipt; and
removes the candidate. Unknown rate is rejected; explicit zero is valid. Multi-day
dates and daily-rate meaning reuse the existing `create_tour_entry` path, with a narrow
caller-connection option. No parallel tour INSERT or Google write is introduced.

HTTP 200 data outcomes:
- `created`: `entryId` and `groupId` identify the normal Guide OS entry/group.
- `blocked`: `date` and Russian `reason` follow the existing Mini App day-off/time-overlap
  blocking rules. Edit the dates/time; the draft remains available.
- `conflict`: same-date non-overlapping time warning, with `date` and `conflictToken`.
  Explicit acknowledgement resubmits the request with that token.
- `review_required`: an acknowledged authoritative calendar snapshot changed or the
  warning disappeared. Review again; no tour was created.

The conflict token binds the exact candidate version/generation and current calendar
rows in its range, including identities, dates, times and metadata. Creation and
conflict checks share the write transaction. A changed snapshot cannot reuse an old
acknowledgement. Bot date-level warnings are unchanged; GC7 uses the current Mini App
conflict rules, not a new blanket warning-only or block-all policy.

Successful requests bind `requestId` owner-wide to account, candidate and exact body.
An identical retry returns the original minimal `created` result, including after
tour deletion or disconnect; this read-only replay still requires current HTTP session
authorization and the feature flag, but does not require active Google credentials.
Conflicting key reuse returns HTTP 409 `candidate_stale`. A new key for an already
linked/deleted occurrence also returns 409; concurrent submits cannot create another
tour. Conflict/blocked/review-required outcomes have no creation receipt. Replay does
not recreate a deleted tour or claim it currently exists. Explicit integration-data
erasure retains its documented loss of deduplication evidence; ordinary disconnect does not.

Retained `confirmation_fingerprint` stores a versioned GC7 receipt with the request key,
request hash and minimal result, not draft/source descriptions or credentials.
Both existing personal-tour deletion query paths mark linked sources `tour_deleted`
in the same transaction as deletion, without connection-readiness requirements.
Tombstones, links and receipts survive reload and ordinary disconnect/reconnect;
source changes never overwrite the confirmed tour. Failures roll back creation,
linking, receipt and candidate removal together. Stale, ignored, removed or unreviewed
candidates cannot create a tour.

The Russian UI keeps draft saving separate from creation, disables creation for
unsaved/invalid/unreviewed content or unknown rate, and shows full dates, daily rate,
estimated total and visible status/payment before confirmation. Retry after an ambiguous
network/5xx failure preserves the exact request body/key while the review stays mounted.
After success, «Открыть обновлённый календарь» reloads the app to fetch the normal
calendar; it does not automatically switch months. Backend entry/calendar reads use
normal Guide OS semantics. Synthetic Google mocks verify confirmation responses but
do not persist imported entries into the separate mock calendar store across page reload.

Verification on the current local working tree: targeted backend 194 passed; full
backend 2378 passed, 1 skipped; frontend 437 passed. Build/whitespace results are
recorded in the roadmap. Browser inspection verified the synthetic flow through the
review screen; browser control became unavailable before the final success click.
Success, warning acknowledgement and network retry are covered by frontend tests.
Isolated staging, real provider/OAuth, bot/Mini App parity, device/WebView and proxy-log
checks remain open. GC8 batch, recovery, workers, activation and deployment are excluded.

## Google Calendar — GC8 explicit batch confirmation (local implementation, 2026-11-07)

`POST /app/v1/google-calendar/accounts/{account}/candidates/confirm-batch`
uses the same real bearer session, session-derived owner and default-off flag as GC7.
No query parameters or client owner identity. Body is exactly:

```json
{"items":[{"id":"123","confirmation":{"generation":3,"version":"<saved 64-char lowercase hex>","requestId":"<canonical UUIDv4>","conflictToken":null}}]}
```

The batch contains **1–20** items; the existing 65,536-byte JSON body limit also applies.
Each ID is a canonical positive decimal string. Before processing **any** item,
the service checks all item/confirmation shapes using GC7's shared request validator,
size, duplicate candidate IDs and duplicate request keys. Any structural violation
returns HTTP 400 for the entire request with no confirmation writes. Eligibility is
checked separately per item, rather than being silently filtered out server-side.

HTTP 200 returns `{"items":[{"id":"123","requestId":"...","result":{...}}]}`
in submitted order. Each `result` is either an unchanged GC7 outcome (`created`,
`conflict`, `blocked`, `review_required`) or a sanitized status-only outcome:

| Status | Meaning / next step |
|---|---|
| `stale` | Missing, foreign, obsolete, linked/deleted under a new key, or conflicting key reuse; fresh review is required. No private source details are returned. |
| `invalid` | Draft validation failed, including unknown daily rate. Edit/save and review again. Explicit zero remains valid. |
| `recovery_required` | Readiness/fence/publication barrier prevents creation; no recovery functionality is added. |
| `reauthorization_required` | Credential authorization is no longer usable. |
| `unavailable` | Known connection/storage/crypto guard prevents the operation. Retry the exact request if still applicable. |
| `unknown` | Unexpected execution or response boundary; **neither success nor failure is asserted**. Retry the identical key/body to resolve through GC7. |

There is no outer batch transaction or alternative creation path. The service invokes
GC7 `confirm_candidate` sequentially; each owns its transaction. Calendar conflicts
therefore include prior committed batch items. A later failure cannot undo a success.
Every item rechecks GC7 readiness, generation, exact saved/source revision and conflict
snapshot. Disconnect/reconnect or source changes prevent obsolete remaining items
from creating tours; identical successful receipts still replay read-only under GC7.
A transport interruption does not cancel or roll back already started server work.
The HTTP batch runs off the event loop, allowing disconnect and other requests between
item transactions. Concurrent single/batch and batch/batch rely on GC7's source-unique
transactional link and retained deletion suppression, with no implicit replacement.

The Mini App offers explicit checkboxes, a maximum of 20 selections, and no select-all
or automatic import. Unknown rates, unsupported intervals, removed sources and
unreviewed source changes are visibly ineligible. Editing requires leaving batch
review; only saved detail versions enter review. Each selected item shows dates/daily
times, daily rate, estimated total, status/payment and eligibility/result. Source/field
errors and changed conflicts require a fresh saved-draft review. Warnings require an
explicit acknowledgement **for that item** and a separate submit; GC7 binds its token
to the exact candidate and authoritative conflict snapshot.

Exact item bodies/keys and minimal displayed review fields (no notes, provider snapshots
or credentials) are retained in tab-scoped `sessionStorage`, including before dispatch.
After response loss, malformed response or remount, unknown items keep their original
requests. Retry submits only pending/unknown/unavailable items, preserving created
results. It never substitutes a fresh key merely because a response was lost. The user
cannot dismiss unknown outcomes through the results-close action before resolving
them. Definite stale/invalid/blocked outcomes require returning to edit/review; warning
acknowledgement changes only that item's token after explicit review. A changed
account does not inherit another account's pending batch; server session ownership is
always authoritative. Closing the browser tab or clearing session storage loses the
local retry envelope; backend source deduplication still prevents a replacement tour.

Success exposes the existing updated-calendar reload action. Synthetic Google mocks
continue to use a separate calendar store: mock success is not evidence of actual
calendar persistence, financial parity, OAuth or live provider readiness. GC9, recovery,
workers, Google writes, environment activation and deployment remain excluded.

GC8 verification completed 2026-11-08 on the shared working tree:
- Candidate/backend tests: 76 passed; the broader five-file Google targeted run:
  233 passed before the final four candidate regression cases were added.
- Full backend: 2490 passed, 1 skipped (isolated databases/fake provider transports;
  local loopback permission was needed for HTTP test servers).
- Google frontend tests: 60 passed. Full frontend with
  `npm --prefix miniapp test -- --maxWorkers=1 --minWorkers=1`: 448 passed.
- Default parallel frontend runs: 447 passed, 1 failed in existing
  `reports.test.tsx` / `keeps tour summary and share action when commission load fails`
  (assertion reads tour summary before it finishes loading). The report file passes
  separately; no report code/test was changed as part of GC8.
- `npm --prefix miniapp run build` and `git diff --check`: passed.
- Browser: rendered local synthetic two-draft review and both per-item success states
  verified. No live provider, staging or device validation was performed.

## Google Calendar — GC9d2b1 linked-source discovery HTTP (local)

`GET /app/v1/google-calendar/accounts/{account}/sources?generation=3&pageSize=20`
requires a durable Mini App bearer session, current Mini App allowlist and enabled
Google Calendar integration. The server takes the owner from the authenticated
session. `{account}` is the existing opaque account selector. The route rejects
request bodies and unknown or repeated query keys.

| Query parameter | Contract |
|---|---|
| `generation` | Required current generation. Canonical positive ASCII decimal integer, at most `9223372036854775807`. |
| `pageSize` | Optional canonical ASCII decimal integer from 1 to 50. Defaults to 20. |
| `cursor` | Optional opaque string of 1–2048 characters. Omit on the first page. URL-encode `nextCursor` as received and keep the same account, generation and page size. |

HTTP 200 uses the standard `{data,meta}` envelope. `data` contains exactly the
integer `generation`, an `items` array and `nextCursor` (string or null). An empty
list has `items: []` and `nextCursor: null`. Each item contains exactly:

| Field | Type and meaning |
|---|---|
| `id` | Opaque string selector accepted by the existing source review route. |
| `title` | Readable local tour title, then company or «Тур» if needed. |
| `state` | `changed`, `unchanged`, `source_removed`, `baseline_unknown` or `source_unavailable`. |
| `baselineKnown` | Boolean indicating whether a comparison baseline is available. |
| `hasDifferences` | `true` for changed and `false` for unchanged. Null for removed, unknown baseline or missing current evidence. |
| `sourceRemoved` | Boolean indicating upstream removal. The linked local tour is retained. |

Each page reads current eligible links. During traversal, upcoming links can
disappear, later links can appear and summaries can change. Resume until
`nextCursor` is null. Restart at the first page after recovering from invalid
cursor or lifecycle errors. The listing makes no provider requests, updates no
tour or baseline and exposes only the declared summaries. Review and apply
revalidate evidence independently.

Errors use the standard `{error:{code,message,details},meta}` envelope with empty
`details`. Responses carry `Cache-Control: no-store` and `Referrer-Policy: no-referrer`.

| HTTP / code | Meaning |
|---|---|
| 400 `validation_error` | Invalid body or query shape, invalid generation/page-size syntax or bounds, or empty/oversize cursor. |
| 401 `auth_required` | Missing, invalid or revoked session. Dev identity alone is insufficient. |
| 403 `forbidden` | Current allowlist denies access. |
| 409 `candidate_stale` | Stale generation or unavailable, foreign or disconnected account, or an in-bounds cursor rejected by the service as malformed, tampered, foreign or stale. |
| 409 `recovery_required` | Existing recovery or grant publication/fence guard. |
| 409 `reauthorization_required` | Existing unusable authorization guard. |
| 409 `connection_unavailable` | Existing typed connection, storage or crypto guard. |
| 502 `provider_unavailable` | Shared Google route mapping for transient provider exceptions. Discovery itself performs no provider IO. |
| 503 `integration_disabled` | Integration flag is off. |
| 500 `internal_error` | Unexpected or SQLite failure. Fixed message without internal details. |

## Google Calendar — GC9c authenticated review/apply HTTP (local, 2026-11-19)

Both routes require the existing real bearer Mini App session, current allowlist and
integration flag. Owner comes only from session; no owner body/query parameter is
accepted. `{account}` is an existing opaque account selector and `{source}` the
owner/account-scoped canonical positive decimal source selector. Neither proves
ownership. Responses use the existing `{data,meta}` or `{error:{code,message,details},meta}`
envelopes, `Cache-Control: no-store` and `Referrer-Policy: no-referrer`.

- GET `/app/v1/google-calendar/accounts/{account}/sources/{source}/review?generation=3`
  accepts exactly one generation query. No extra/repeated query keys. Returns the GC9a
  sanitized model and opaque `version`, without provider IO or tour mutation.
- POST `/app/v1/google-calendar/accounts/{account}/sources/{source}/apply` accepts no
  query parameters and exactly the following JSON object (synthetic placeholders):

```json
{"generation":3,"version":"<64 lowercase hex characters>","commandKey":"ca270ab4-c5f9-4c2f-a2c4-a78c63e27f97","groups":["title","schedule"],"conflictToken":null}
```

`Content-Type: application/json`, maximum body 65,536 bytes. Duplicate JSON keys,
unknown/ownership fields, malformed JSON, non-object bodies and invalid command
shapes/types fail validation. Positive JSON integer generation; canonical UUIDv4 key;
64-character lowercase hex review version and optional conflict token. Explicit groups
are a nonempty unique subset of `title`, `city`, `notes`, `schedule`. Schedule selects
all dates/times together. This is one source, not batch apply.

Successful apply/replay is HTTP 200:
`{"data":{"status":"applied","entryId":"123","groupId":"<logical group>"},"meta":{"request_id":"..."}}`.
All other application outcomes are HTTP errors, never success/empty fallbacks:

| HTTP / code | Meaning |
|---|---|
| 400 `validation_error` | Invalid transport/command shape, types, fields, JSON, body size or idempotency-header mismatch. |
| 413 `validation_error` | A request exceeds the runtime HTTP reader limit before the route-level size check. |
| 401 `auth_required` | Missing/invalid/revoked session; dev identity alone is insufficient. |
| 403 `forbidden` | Existing current Mini App allowlist denies access. |
| 503 `integration_disabled` | Existing integration flag is off. |
| 409 `candidate_stale` | Foreign/missing/stale source or local review, removed/suppressed/deleted/protected target, stale generation, or conflicting command-key reuse. Deliberately non-disclosing; these conditions are not distinguished. |
| 409 `review_required` | Actual GC9b1 outcome: unknown baseline, unsupported legacy multi-row target, noncanonical unselected local values or changed acknowledgement snapshot. No mutation. |
| 409 `conflict_ack_required` | Same-date warning. `error.details` contains the unchanged domain `{status:"conflict",date,conflictToken}`. Explicitly acknowledge and resubmit the command with that token. |
| 409 `calendar_conflict` | Domain blocking overlap/day-off. Details contain `{status:"blocked",date,reason}`. Edit/review rather than acknowledging away the block. |
| 422 `correction_required` | Unsupported source interval; details contain `{status:"correction_required"}`. No interval correction/recovery feature is added. |
| 409 `recovery_required` | Existing lifecycle/grant-fence/publication guard. |
| 409 `reauthorization_required` | Existing unusable/revoked authorization guard. |
| 409 `connection_unavailable` | Existing typed connection/storage/crypto/config guard. |
| 502 `provider_unavailable` | Existing transient-provider exception mapping; review/apply themselves request no provider IO. |
| 500 `internal_error` | Unexpected execution/SQLite failure, safe fixed message; no raw error/provider content. Outcome may be uncertain. |

The request body's `commandKey` and domain receipt are the replay authority.
`Idempotency-Key` is optional; if supplied it must occur once and exactly equal
`commandKey`. The generic HTTP idempotency cache is not invoked. Do not change body/key
merely because a response is lost. Identical replay returns original minimal data under
current session/allowlist/flag authorization; it does not overwrite newer state or
assert the tour still exists. Domain replay can succeed after deletion/disconnect.
Changed semantic input under the same successful key fails with 409 `candidate_stale`.
The handler never automatically retries an uncertain mutation.

Review exposes unknown baseline through `baselineKnown=false`, null baseline/diff;
removal through `sourceRemoved`/state and null current source; unsupported interval
through `currentSource.requiresManualCorrection`; and the existing local-tour list
reveals unsupported multi-row groups. These are readable review states, not permission
to apply. Do not treat `linkedTourEligible` alone as full apply eligibility.
Exact review evidence binds source, baseline, linkage, generation and local tour.
Financial/payment/status/tips and unselected fields remain under GC9b1 ownership;
partial baseline, conflict, explicit clear and no-op semantics are unchanged.

No credentials, internal account/event/occurrence IDs, raw provider snapshots or
another owner's state are added. Review includes only the existing sanitized source
fields and owner's local tour fields. HTTP/UI work does not expand legacy support.
UI, real OAuth/provider, isolated staging, device/WebView and live-validation gates
remain open; these local routes do not establish live readiness.

GC9c verification (2026-11-19): 40 new HTTP cases included in focused GC9c/GC9a/
GC9b1/GC7–GC8/API regression, **197 passed**, 85 aiohttp warnings (8.12s).
Tests use real in-process router/auth and one actual loopback TestClient/TestServer
flow, temp DB and synthetic provider transports. `git diff --check`: PASS.
Full backend not repeated for isolated route wiring; frontend tests/build not run
because frontend is unchanged. Historical parallel reports-test limitation remains.

### Stage 5B — agreed Guide Operator remuneration (local, not deployed)

- `GET /app/v1/entries` / `entries/{id}`: explicit-day Guide Operator rows with an
  active agreed day add `guideOperatorAgreedRemuneration {amountUsd, source, version}`.
  `amountUsd` is a whole-USD integer: `0` = explicitly agreed zero, `null` = not
  specified. It is the agreed amount, never a payment state (`payment` stays `null`).
- `GET /app/v1/reports/summary` keeps its fields and adds `personalIncome`,
  `operatorAgreedIncome`, `operatorUnspecifiedDays`, `incomeComplete`. `income` now
  includes `operatorAgreedIncome` (so `income = personalIncome + operatorAgreedIncome`,
  `totalEarnings = income + tips`). When `operatorUnspecifiedDays > 0`, `income` is a
  lower bound (`incomeComplete=false`). Paid/unpaid filters exclude operator rows.
- Source of truth: `services/guide_operator_effective_remuneration.py` reads only
  `guide_operator_remuneration_effective` (`state='active'`, accepted assignment,
  session user's `guide_os_id`). Pending/rejected critical packages, offers,
  cancelled or removed days are never counted; their history rows stay stored.

## Guide Operator — calendar access (GC-2B, local implementation, 2026-12-09)

The guide decides, per confirmed company connection, whether that company may
see which days are busy: month by month, or the whole calendar at once (Guide Operator reads it through the
integration endpoint `calendar-mask`, GC-2A). Nothing is open by default. Identity
comes only from the Mini App session; the client addresses a company by the
**connection id** that belongs to the session guide and never sends `guide_os_id`
or `company_id`. Both routes send `Cache-Control: no-store`. Grants are written only
by the GC-2A `set_calendar_grants` service (confirmed connection, valid `YYYY-MM`,
no past months, at most 24 months per call, idempotent).

`GET /app/v1/guide-operator/calendar-access` →
`{ "connections": [{ "connectionId", "companyName", "grantedMonths": ["2026-12"],
"fullAccess": false }], "currentMonth": "2026-12", "maxMonths": 12 }`. One entry per company: its current
confirmed connection (invited, declined, disconnected and superseded connections are
omitted). `currentMonth` is the Asia/Tashkent month; clients do not compute business time.

`PUT /app/v1/guide-operator/connections/{connectionId}/calendar-access` with exact
keys `{ "grantMonths": [...], "revokeMonths": [...] }` (either may be omitted, at
least one required, both lists of `YYYY-MM`), or `{ "fullAccess": true|false }`
alone → `{ "connectionId", "grantedMonths", "fullAccess" }`. `true` opens every month
from the current one onwards, including future months and entries added later; the
start does not move when the month changes. `false` closes everything, month grants
included. A month cannot be revoked while full access is open (400). Full access is
stored in `guide_operator_calendar_full_access`, bound to the connection like a month
grant; the `calendar-mask` response shape is unchanged.
Revocation takes effect on the company's next read. Errors use the standard envelope
with Russian messages: `validation_error` 400 (bad month, past month, overlap,
more than 24 months, extra keys such as `guide_os_id`/`companyId`); `not_found` 404,
identical for a foreign, unknown, unconfirmed or superseded connection.

Mini App: block «Доступ к календарю» under «Подключения к операторам» in the Guide
Operator tab. It lists the confirmed companies with a summary of what is open. A company
opens its own screen: one button «Открыть весь календарь» / «Закрыть доступ», and, while
full access is off, 12 months from `currentMonth`, each a `role="switch"` named
«Месяц Год — Компания», all off by default. A choice is applied immediately (optimistic
update, disabled while in flight, rollback with a Russian message on failure). The text
states that the company sees only busy days, never tours, places, clients or money, and
never that a day is free. Shown only where the Guide Operator tab already exists; no new
feature flag.
