# Stage 5B — agreed Guide Operator remuneration in calendar and income

Status: integrated and tested locally on `integration/stage5b-staging`; not deployed, not pushed, not staged.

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

## Integration (local)
- Ancestry: `e95ad1c` -> `0d56998` (explicit-day notifications) -> `da6dd51` (Mini App accept/decline/ACK/critical
  and offered-remuneration display) + merge of `819c5b2` (Stage 5B). The merge had no textual conflicts.
  `GuideOperatorPage.tsx` response actions are untouched by 5B.
- Terminology (Mini App): «Договорённый доход», «Договорённый доход + чаевые», «В том числе согласовано с оператором: $X»,
  calendar «Согласовано: $N», NULL «Сумма не указана». Agreed amounts are never called paid or received; tips are
  shown separately and are the only amount described as already received. API field names are unchanged.
- Period filtering: only working days inside the requested `from..to` contribute; adjacent periods add up exactly to the
  wider period (tested across month/year edges).
- Filters: status/company/location apply to the calendar row, so operator money follows visible rows; paid/unpaid
  filters exclude operator days (no operator payment state). This is existing semantics, not new.
- Versions: a critical version that removes a day changes nothing until confirmed; rejection keeps all old days and amounts.
- Calendar API: `GET /app/v1/entries/{id}` carries `guideOperatorAgreedRemuneration`; other guides get 404; personal/legacy
  entries keep their shape.
- Staging verification (not done): accept with 100/100/50 -> 250; zero day; NULL day (`+` on totals); critical confirm and
  removal of a day; cancellation; paid personal tour and tips unchanged; second guide isolation; Telegram notification deep link.
