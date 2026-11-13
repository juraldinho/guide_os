# Stage 5B — agreed Guide Operator remuneration in calendar and income

Status: implemented and tested locally on a dedicated branch; not deployed, not staged.

## Ownership and meaning
- Guide Operator owns agreed amounts (USD, whole dollars, `NULL` = unspecified, `0` = agreed zero).
- Guide OS owns payment status, tips and personal tours. Acceptance, version ACK,
  version updates, cancellation and replay never write payment/tip/personal data.
- Guide OS currently has **no payment state for operator days**; the UI says "Согласовано",
  never "оплачено". Guide payment commands (planned 5B-payment) are not implemented.

## Calculation
- One read model: `list_effective_remuneration()` (active effective rows joined to the
  version that is effective, accepted assignment, session user). `attach_agreed_remuneration()`
  decorates explicit-day calendar entries; legacy range projections stay untouched.
- Reports count each (assignment, working day) once; two roles on one date are summed
  independently (allowed only for the same guide/company/operator tour — otherwise acceptance
  is blocked by the existing calendar-conflict rule, which was not changed).
- Critical changes: effective amount changes only after the guide confirms the version.
- Cancellation: effective rows become `cancelled`; the calendar projection is released and
  the amount leaves current totals. History (`..._days`, `..._versions`) stays auditable.
  No refund/debt is inferred. If cancelled-after-payment amounts must stay in "received"
  reports, that needs a product decision together with 5B-payment.

## Limitations
- Telegram `/stats` and `services/income_service.py` still exclude operator money (bot stats deferred).
- Mini App payment actions and paid/unpaid split for operator days: not implemented.
- Staging verification, PostgreSQL and a real two-service E2E with money enabled: not run.
