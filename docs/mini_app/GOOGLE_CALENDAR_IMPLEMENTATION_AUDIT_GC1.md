# GC1 — целевой аудит Google Calendar import

Дата: 2026-10-29. Только чтение кода и документация; интеграция не реализована.
[Контракт и одобренные R1–R7](GOOGLE_CALENDAR_ROADMAP.md) — продуктовая основа.
Ниже «проверено» означает проверено чтением исходников, не запуском tests/live.
Разделы A–G сохраняют GC1 audit/design proposal. Реализованный GC2 storage contract
и его evidence записаны отдельно в конце; conversion/OAuth остаются предложениями.

## A. Проверенная карта реализации

Пути относительно корня Guide OS; имена символов приведены для точечного перехода.

| Область | Файл / символ | Проверенное поведение |
|---|---|---|
| Форма | `miniapp/src/features/calendar/components/CalendarOverlays.tsx`: `TourFormFields`, `CalendarOverlays` | Общие поля тура и видимые status/payment; income input использует `parseInt(...) || 0`, отображает `form.income || ''` |
| Form lifecycle | `miniapp/src/features/calendar/CalendarContext.tsx`: `defaultTourForm`, `CalendarProvider`, `openTourForm` | Defaults 0/reserved/unpaid; prefill, client conflict preview, in-flight guard, create/update и multi-location после multi-day save |
| Typed contract | `miniapp/src/api/types.ts`: `TourFormValues`; `miniapp/src/api/client.ts`: `GuideOsClient`, `WriteOptions` | income — число; отдельного unknown/import candidate нет; acknowledgement через `ackDateWarning` |
| HTTP/mock | `miniapp/src/api/httpClient.ts`: `createHttpClient`, `createTour`; `miniapp/src/api/createClient.ts`: `createGuideOsClient`; `miniapp/src/api/mock/store.ts`: `mockClient` | Обычный POST tours; новый Idempotency-Key для каждого create call; HTTP/mock выбирается конфигурацией |
| Навигация | `miniapp/src/app/AppShell.tsx`: `AppShell`; `miniapp/src/features/settings/SettingsOverlay.tsx`: `SettingsOverlay` | Settings overlay из header; четыре существующие вкладки; Google settings/connection flow отсутствуют в этих точках |
| Session | `web_api/routes/session.py`: `_auth_or_error`; `web_api/auth.py`: `resolve_user_id_from_request`, `resolve_session_user_id` | Server bearer session → user_id + allowlist; dev auth только отдельным флагом; owner не берётся из form |
| Create transport | `web_api/routes/entries.py`: `register_entries_routes`, вложенные `create_tour_handler`, `_idempotent` | Parse → conflict → ack/block → service → response; idempotency lookup/store отделены от создания |
| DTO | `web_api/dto.py`: `tour_draft_from_body`, `parse_income_value`, `validate_date_range`, `conflict_to_error` | Даты/статусы/оплата валидируются; отсутствующий income заменяется 0; null/bool/отрицательное/overflow отвергаются |
| Create domain | `services/tour_service.py`: `TourEntryDraft`, `check_entry_conflicts`, `create_tour_entry` | Draft defaults 0/reserved/unpaid; title обязателен; порядок дат/пара времени проверяются; conflict проверяется отдельно, не внутри create |
| Multi-day | тот же файл: `save_tour`, `collapse_rows_to_entries`, `_merge_group_rows`, `get_entry` | Bot может создать несколько intervals с общим UUID group; Mini App create — одна строка полного span с UUID group; read сворачивает группу |
| SQL create | `database/queries.py`: `create_tour`, `get_tour_by_id`, `get_tours_by_group_id` | Insert сам открывает write transaction; reads owner-scoped; группа не является отдельной родительской таблицей |
| Delete domain | `services/tour_service.py`: `delete_tour` | Owner lookup, operator guard; затем group delete либо single row delete |
| Delete SQL | `database/queries.py`: `delete_tour_by_id`, `delete_tours_by_group_id` | Owner-scoped hard delete в собственном `run_write_with_retry`; Google tombstones отсутствуют в этих путях |
| Delete bot | `handlers/tour_edits.py`: `confirm_delete_tour`; `handlers/tour_cards.py`: `confirm_delete_multiple_day_entry` | Оба вызывают общий `delete_tour` с Telegram owner |
| Delete API | `web_api/routes/entries.py`: вложенный `delete_entry_handler` | Session owner → get_entry → delete_tour; тот же общий service seam |
| SQLite | `database/db.py`: `get_connection`, `run_write_with_retry`, `_init_db_schema`, `init_db` | FK on, busy timeout; BEGIN IMMEDIATE и bounded retry; WAL в init; CREATE IF NOT EXISTS/PRAGMA/ALTER migration conventions |
| Scope convention | `database/db.py`: таблица `daily_tips` в `_init_db_schema` | UNIQUE(user_id, tip_date), FK user, CHECK для typed/ranged money; пример owner-scoped constraints |
| Config | `services/miniapp_api_settings.py`: `MiniAppApiSettings`, `_normalized_app_env`; `services/guide_shop_settings.py`: `_read_flag` | Typed settings/flag validation и environment distinction; Google flag/settings пока не добавлены |
| HTTP boundary | `services/guide_shop_client.py`: `HTTPGuideShopClient`, `_get_session`, `_read_bounded_response`, `close` | aiohttp client timeout, bounded read, lifecycle; переиспользовать pattern, не GuideShop scopes/credentials |
| Crypto | `requirements.txt`; `services/guide_shop_auth.py`: `GuideShopJWTAccessTokenProvider` | cryptography уже dependency; Ed25519 signing — не encryption OAuth credentials |
| Worker lifecycle | `services/guide_operator_notification_worker.py`: `GuideOperatorNotificationWorker`, `run_cycle`, `run_forever`, `request_stop`, start/stop helpers; `bot.py`: start/stop wrappers | Cycle lock, injectable clock/sleep, stop event и isolated errors; pattern для будущего GC10, без запуска второго poller |

Целевой поиск encryption/Fernet/AESGCM в `services/`, `database/`, `utils/` не нашёл
готового token-at-rest facility. Это ограниченный вывод по проверенным каталогам,
не доказательство отсутствия внешнего secret manager. Secrets/env values не читались.

## B. Совместимость и реальные пробелы

1. **Reusable:** shared service/DTO validation, date/time conflicts, group read/update,
   session auth, existing create result и settings overlay. Не добавлять candidates
   в `tours`: тогда принятый R1 выполняется без изменения occupancy/reports/reminders.
2. **Required addition:** отдельный candidate DTO/draft с nullable unknown income и
   явным вводом ставки. Нельзя передать unknown через обычную форму: она уже заменяет
   пустое поле нулём. В import review сохранить строку ввода/признак явного значения;
   backend требует наличие income и валидирует число до обычного DTO. Не менять default
   обычного personal-tour endpoint. Total price не копировать в daily rate.
3. **Required fields:** title непустой в service, startDate обязателен, endDate по
   умолчанию startDate; company/location/note optional strings. useTime требует пару
   корректных часов. Ночной interval нельзя передать как endTime ≤ startTime;
   multi-day span хранит одну пару часов, не произвольный непрерывный timezone interval.
   Preview должен требовать исправления неподдерживаемого mapping, не менять tour rules.
4. **Conflicts:** API явно вызывает `check_entry_conflicts` перед create; domain create
   сам этого не делает. Date warning с ack допустим, overlap/day_off блокируют Mini App;
   bot использует отдельный warning flow. Import обязан повторить существующую policy
   на сервере, а client preview остаётся подсказкой. Не объявлять current check+insert
   атомарными: reads и insert используют разные connections.
5. **Identity:** Mini App group — UUID даже для single-day. Canonical entry ID берётся
   из отсортированной группы, не является устойчивой external identity. Source link
   должен хранить owner + group UUID; legacy ungrouped entry требует отдельного fallback.
   Google provenance хранить отдельно, обычный tour сохраняет личные permissions.
6. **Dedup gap:** `_idempotent` делает lookup, create и store отдельно; frontend генерирует
   новый key при новом вызове. Это не durable source dedup и не защита от гонки Google
   confirmation. Обычный endpoint не исправлять попутно.
7. **Deletion gap:** общая точка есть, но текущий SQL hard delete не оставляет Google
   tombstone. Hook должен работать для bot и Mini App и при удалении всей группы.
8. **Infrastructure gaps:** новые Google schema/queries, encrypted credential boundary,
   OAuth connection generation, candidate API/mock/UI и worker wiring понадобятся позже.
   Наличие cryptography позволяет рассмотреть encryption без новой dependency, но
   algorithm/key rotation и provisioning ещё не спроектированы и не реализованы.

## C. Предложение по транзакциям и dedup (не реализовано)

- Выполнить conversion в одном `run_write_with_retry` / BEGIN IMMEDIATE. Внутри:
  owner-scoped candidate + connection generation/revision check; source link/ignore
  check; при linked результате вернуть прежний group, при tombstone запретить обычный
  confirm; проверить explicit rate/DTO/conflicts на том же connection; вставить обычный
  tour/group и durable source link; отметить candidate converted. Любая ошибка — rollback.
- Нельзя оборачивать нынешний `create_tour_entry` внешней транзакцией: `create_tour`
  открывает другую connection. В GC7 нужен узкий connection-aware primitive в существующем
  SQL layer и service orchestration с повторным использованием normalization/validation.
  Аналогично conflict read должен видеть тот же transaction snapshot. Не копировать
  rules в Google HTTP handler и не создавать параллельный INSERT с иной семантикой.
- Уникальность source occurrence в БД защищает даже разные request keys. Одинаковый
  confirm возвращает прежний результат; иной body/revision требует review, не второй tour.
  Пер-item транзакции batch позволяют утверждённый partial success и проверяют конфликты
  с уже успешно созданными элементами.
- Удаление: внутри SQL delete transaction записать linked-tour-deleted для owner/group
  прежде удаления. Suppression record не каскадировать вместе с tour/draft/credentials.
  Использовать обе SQL deletion функции, а service оставить общей policy boundary.
  Возможен DB trigger вместо query hook, но выбор и tests — отдельная GC7 подзадача;
  GC2 должен подготовить link schema, а не менять существующие delete rules.
- Disconnect: одна transaction инвалидирует generation, удаляет credentials и draft/source
  content, сохраняет только минимальные identities/status/link/group metadata без event
  descriptions. Старый load/confirm проверяет generation перед commit. По owner decision
  GC3c (2026-11-05) обычный disconnect local-only, без best-effort remote revoke;
  пользователь отзывает разрешения отдельно в Google Account. Новый OAuth допускается
  только без блокирующего fence; существующие fences не очищаются и не обходятся.
  Remote revoke не доступен из пользовательского API до реализации recovery.
  Явное удаление integration data удаляет retained source metadata, но не GC3b2r fences; после этого
  прежнюю dedup гарантию восстановить невозможно — UI должен объяснить последствия.
  Explicit reimport использует отдельное подтверждённое действие, не обычный sync.

### Ограничение Google, влияющее именно на storage

Event `id` уникален в пределах календаря; recurring occurrences имеют разные `id`,
но общий `iCalUID`. `recurringEventId + originalStartTime` идентифицирует occurrence
даже после переноса; cancelled response может быть неполным. Поэтому предложение:
хранить event ID для lookup и recurrence identity для устойчивой dedup, не использовать
текущую дату или iCalUID как единственный ключ. Проверено по официальному
[Google Events reference](https://developers.google.com/workspace/calendar/api/v3/reference/events),
поля `id`, `iCalUID`, `originalStartTime`, `status` (2026-10-29).
OAuth и sync protocol в GC1 не проектировались.

## D. Минимальный GC2: storage foundation (предложение)

**Файлы — четыре:** `database/db.py`, новый `database/google_calendar_queries.py`,
новый `tests/test_google_calendar_storage.py`, этот audit для recording evidence.
Отдельный query module допустим как непосредственно запрошенное integration storage
расширение существующего database layer; не переносить текущий SQL. Если GC2 выбирает
`database/queries.py` вместо нового модуля, использовать его как замену, не пятый SQL слой.
Ни handlers, ни routes, ни frontend/config/dependencies в GC2 не меняются.

| Предлагаемая сущность | Минимальный контракт |
|---|---|
| Connection | Owner user_id FK, durable Google account key (не email как identity), status, generation, timestamps; UNIQUE(owner, account). Reconnect обновляет generation, не создаёт новую source namespace |
| Credentials | Отдельная child row owner/connection, только ciphertext + key version/expiry; никакого plaintext fallback; GC2 tests используют synthetic bytes, OAuth/encryption adapter в GC3 |
| Selected calendar | Owner/account/calendar key, selected, timezone; UNIQUE(owner, account, calendar); checkpoint nullable, детали GC10 позже |
| Source identity/link | Owner/account/calendar/occurrence key, event ID, recurrence identity, disposition, linked group UUID или legacy row reference, confirmation fingerprint/revision; UNIQUE namespace+occurrence, дополнительный unique event alias; нет description/title/note payload |
| Candidate content | Owner/source identity reference, source snapshot/revision, edited draft, nullable daily rate и explicit-value state; отдельно от retained link, удаляется при disconnect |

Occurrence key: non-recurring — event ID; recurring — series ID + typed canonical
originalStartTime (date отличается от dateTime). Хранить alias event ID и проверять
несогласованность identities fail closed, не merge по title/time. Owner должен входить
во все queries и composite parent-child constraints; один только FK по integer id
не обеспечивает isolation. Для group link нет подходящего UNIQUE group parent в
существующих tours: не добавлять неправильный FK на неуникальный tour_group_id.
Проверять owner/group при linking и сохранять link после удаления; constraint/state
должны разрешать deleted-tour marker без dangling row FK.

Migration: additive CREATE IF NOT EXISTS/indexes внутри `_init_db_schema` под текущим
`init_db`; CHECK states/nullable-money, composite uniqueness/FKs; не rebuild tours,
не backfill Google data из личных туров. Не хранить event content в tombstone JSON.
Query helpers поддерживают переданный connection для будущего atomic conversion;
не выполнять hidden commits в таких helpers. Пока не создавать реальных tours.

**GC2 acceptance tests (будущие):** repeated init на старой и новой synthetic schema,
сохранность прежних tours, rollback injected failure; owner-isolated CRUD и запрет
cross-owner child references; uniqueness одинакового occurrence/event alias, разные
owners/accounts/calendars разрешены; moved recurring identity; unknown ≠ explicit 0;
link logical group survives draft purge; disconnect purge без descriptions в retained
rows; old generation update rejected; reconnect preserves suppression; explicit
integration-data deletion очищает retained records. Все тесты на temp DB.

## E. Технические вопросы и границы GC2

- Product blockers для GC2 отсутствуют: семь решений утверждены. Для GC2 до кода
  выбрать canonical originalStartTime serialization, composite FK layout и deletion
  invariants; это implementation decisions, не новая owner product approval.
- Устойчивый account key должен приходить из проверенного backend identity flow GC3;
  GC2 использует opaque synthetic account key и не выбирает OAuth scopes самостоятельно.
- Encryption/key provisioning/rotation — реальный gate GC3 перед сохранением любых
  credentials. GC2 может определить ciphertext storage без создания encryptor;
  наличие поля ciphertext само по себе не подтверждает security readiness.
- Connection-aware tour insertion/conflict reads и deletion hook — реальные GC7 gaps,
  не повод рефакторить tours в GC2. Атомарность concurrency требует отдельных tests.
- Exact 12-month endpoint и rolling-window refresh — детали GC5/GC10; не блокируют
  storage, timestamps/source identities должны сохранять исходные значения.

## F. Компактная будущая test matrix

| Сценарий | Gate / ожидаемый результат | Существующая опора |
|---|---|---|
| Money/defaults | GC2/6/7: missing/null/blank не становится 0; explicit 0 принят; visible reserved/unpaid; total не daily | `tests/test_miniapp_security.py`: `test_invalid_income_values_rejected`, `test_huge_income_rejected`; `miniapp/tests/httpClient.test.ts` |
| Multi-day | GC7: один group/span, daily rate × дни, group read/delete и locations сохранены | `tests/test_tour_service.py`: `test_delete_multi_date_group`; `tests/test_miniapp_api.py`: `test_create_list_get_update_delete_tour` |
| Conflicts | GC7/8: existing warn/ack/block, batch self-conflicts без bypass | `tests/test_tour_service.py`: `test_check_entry_conflicts_timed_non_overlap_warns`, `test_check_entry_conflicts_timed_overlap_blocks`, `test_check_entry_conflicts_day_off_blocks`; `miniapp/tests/conflicts.test.ts` |
| Duplicate confirmation | GC7/8: retry/new key/concurrent single+batch создают один group/link, crash rollback | `tests/test_miniapp_api.py`: `test_idempotency_replay_and_conflict` — baseline, не proof source dedup |
| Delete/reimport | GC7/9: bot/API group/single delete → retained tombstone; ignored/moved/reconnect/full reload не возвращают; explicit reimport отдельно | `tests/test_tour_service.py`: `test_delete_multi_date_group` + новые integration tests |
| Disconnect | GC2/3/10: credentials/content удалены, tours/минимальные links сохранены; stale job отказ; reconnect dedup | Новые storage/provider fake-clock tests |
| User isolation | Все GC: чужие connection/calendar/candidate/link, batch и delete fail closed | `tests/test_miniapp_security.py`: `test_idempotency_rows_are_user_scoped_in_database`; `tests/test_miniapp_telegram_auth.py` |
| Disabled/outage | GC3/10/11: default off, никаких Google calls/jobs; core calendar/reports/tips/reminders неизменны | `tests/test_bot_miniapp_runtime.py`, `tests/test_notifications_and_migrations.py`, `miniapp/tests/dailyTipsReports.test.tsx` + новые flag tests |
| UI/mock parity | GC4/6/8: HTTP/mock одинаковые sanitized DTO, unknown rate и per-item results | `miniapp/tests/settingsProfile.test.tsx`, `miniapp/tests/httpClient.test.ts` |

`tests/conftest.py::test_database` подменяет DATABASE_PATH на temp DB и вызывает init_db.
На GC2 использовать `.venv/bin/python -m pytest -q tests/test_google_calendar_storage.py`;
это будущая команда, файл и tests ещё не созданы. Full suites/build — поздний GC11 gate.

## G. Деление поздних этапов и release evidence

Предварительный split, каждый task ≤5 изменённых файлов с собственными targeted tests:
GC3a crypto/settings + tests, GC3b OAuth state/exchange + tests, GC3c connection/calendar
API + tests; GC4a types/client/http/mock + client tests, GC4b settings flow + UI tests;
GC5a normalization/storage loading + tests, GC5b API/manual refresh + tests;
GC6a import draft review + tests, GC6b shared form adaptation + tests;
GC7a connection-aware create/conflicts + regression tests, GC7b atomic conversion +
tests, GC7c deletion/tombstone hooks + tests, GC7d API/client/UI wiring + tests (дробить
дальше при >5); GC8a batch service/API, GC8b UI; GC9a revision/reimport service,
GC9b diff UI; GC10a recovery/cursor, GC10b scheduler lifecycle. Не совмещать этот split
с реализацией заранее; точный file list фиксируется перед каждым task.

Документальные источники окружений: [STAGING_SMOKE_MA9.md](STAGING_SMOKE_MA9.md),
[PRODUCTION_GATE_MA9.md](PRODUCTION_GATE_MA9.md) — исторические checklist, не новый
PASS; [DAILY_TIPS_IMPLEMENTATION.md](../DAILY_TIPS_IMPLEMENTATION.md) — recorded release
history. Они подтверждают требование раздельных bot/DB/URLs/keys/volumes и sanitized
smoke. Актуальная последовательность владельца для Google: isolated staging accounts
и environment → automated checks → owner functional validation → owner-run commit/push
(если отдельно не переопределено) → verified revision production deploy → production
smoke. Записать revision/artifact mapping, environment, checks, owner result, migration
и rollback evidence; не переносить исторические results на Google. Известный standalone
Mini App CI import defect остаётся вне этой задачи.

## Проверки GC1 и точка остановки

Проверены исходные пути/символы, отличия current/proposed и согласованность R1–R7;
`git diff --check` выполнен. Application tests/build не запускались; secrets/DB contents
не читались, live services не вызывались. Google reference читался публично только
для occurrence identity. GC2 подготовлен к отдельному запуску; код, migrations,
Git mutations, изменения окружений и deploy в GC1 не выполняются.


## GC2 — реализованный storage-контракт (2026-10-29)

Изменены только `database/db.py`, новый `database/google_calendar_queries.py`, новый
`tests/test_google_calendar_storage.py`, этот audit и roadmap. Остальные локальные
изменения сохранены. GC2 — local implementation/temp-DB tests, не live migration.

### Actual schema

`database/db.py::_init_google_calendar_schema` вызывается из существующего
`_init_db_schema` под `init_db` write lock. Таблицы additive/idempotent, tours не меняются.

- `google_calendar_connections`: PRIMARY KEY(user_id, account_key), FK users;
  connected/disconnected, positive generation, created_at/updated_at. account_key —
  opaque backend identity, не email; verified identity provider — будущий GC3.
- `google_calendar_credentials`: composite owner/account FK с cascade, opaque непустой
  BLOB ciphertext и key_version. Нет plaintext token fields. Storage проверяет тип
  envelope, но не может доказать, что bytes зашифрованы; adapter/key readiness — GC3.
- `google_calendar_calendars`: composite owner/account/calendar key, composite FK,
  selected 0/1, timezone, nullable checkpoint. Sync/checkpoint advancement не реализованы.
- `google_calendar_sources`: composite namespace + occurrence key PRIMARY KEY,
  UNIQUE namespace/event_id; recurrence typed identity, disposition, source_revision,
  confirmation_fingerprint, confirmation_revision и tour_group_id. Никаких title,
  description, note или raw JSON payload. Confirmation revision не перезаписывается
  обновлением source_revision. CHECK согласует recurrence и linked/deleted link states.
- `google_calendar_candidates`: composite owner/source FK, generation/source revision,
  отдельные JSON source_snapshot и draft_content, daily_rate и rate_explicit. CHECK:
  unknown = NULL/0; explicit = integer 0…9223372036854775807/1 (текущий SQLite money bound).
- `google_calendar_generations`: transient AUTOINCREMENT allocator; после выдачи строка
  удаляется, sqlite_sequence хранит лишь анонимный counter. Повторное создание account
  после полного data deletion не переиспользует старую committed generation (ABA guard),
  при этом никакие account identifiers/suppression records после deletion не остаются.

Composite FKs включают user_id на каждом parent-child переходе; integer-ID-only ссылок
нет. FK на неуникальный tours.tour_group_id не создаётся. Source links не ссылаются FK
на tour row и поэтому сохраняются при последующем hard delete тура.

### Actual query surface и транзакции

Все функции — `database/google_calendar_queries.py`; принимают caller connection и
owner (кроме чистого `occurrence_identity`, не выполняющего lookup/write). Не открывают
connections, не commit/rollback. Mutations требуют `conn.in_transaction`; применять
через `run_write_with_retry` с BEGIN IMMEDIATE либо явный caller write transaction.

| Функции | Контракт |
|---|---|
| `create_connection`, `get_connection_state` | Создание уникального owner/account, выдача generation; owner lookup |
| `reconnect` | Expected-generation guard, новая generation, purge старых credentials/content/checkpoint, suppression/links сохраняются |
| `store_credentials`, `get_credentials` | Write active-generation gated; чтение ciphertext только server-side storage, без frontend route |
| `upsert_calendar`, `list_calendars` | Явный boolean selection и timezone; source identity не удаляется при deselection |
| `occurrence_identity` | Non-recurring JSON tuple event ID; recurring tuple series + typed originalStartTime; date strict ISO, aware dateTime canonical UTC microseconds; current start и iCalUID не используются |
| `upsert_source`, `get_source` | Event alias/occurrence collision fail closed; ordinary upsert меняет только source_revision, не disposition/link/confirmation evidence |
| `store_candidate`, `get_candidate` | Active generation + текущая source revision + candidate-only disposition; JSON objects, strict explicit-rate consistency; no tours write |
| `suppress_source` | Только ignored/source_removed/tour_deleted; нельзя сбросить linked source в candidate/ignored; content удаляется |
| `link_tour_group` | Проверяет существующий personal owner tour/group, исключает day_off/operator; stores group+fingerprint+revision, удаляет candidate; identical link replay harmless, conflicting link rejected |
| `disconnect` | В одной caller transaction: invalidate generation, purge credentials/candidates, clear checkpoint/selection; сохраняет source identities/links/suppression и tours |
| `delete_integration_data` | Expected-generation guard; удаляет owner/account connection и cascade все integration records; tours и другие namespaces сохраняются |

Legacy ungrouped rows сознательно не поддерживаются link helper: он принимает только
существующий owner group UUID, не raw row fallback. Будущие imported tours получают group
в GC7. Existing tour deletion paths не изменены: link survives deletion, но автоматическая
смена disposition на tour_deleted ожидает GC7 hook. Reimport, tour conversion и atomic
conflict/insert не реализованы. Suppression marker и link helper — только storage primitives.
При resync загрузчик должен отдельно сохранять пользовательские overrides: GC2 принимает
явный complete draft write, не реализует merge source changes с правками.

### Проверки и ограничения

Targeted: `.venv/bin/python -m pytest -q tests/test_google_calendar_storage.py` —
**35 passed**. Fresh/repeated init, synthetic pre-GC2 users/tours preservation, owner
queries и raw-SQL cross-owner FK rejection, namespaces/alias collision, canonical moved
recurrence, unknown/explicit zero/invalid rates, ciphertext boundary, caller rollback,
all stale mutation guards, atomic disconnect rollback, reconnect suppression, multi-row
logical group links, nonpersonal/ungrouped rejection, link survival, confirmation revision
и scoped data deletion/ABA покрыты. Использованы только temp DB/synthetic bytes.

Full backend: `.venv/bin/python -m pytest -q` — **1926 passed, 1 skipped,
1454 warnings in 73.32s**, exit 0. Новых или baseline failures в этом локальном прогоне
нет; это не закрывает ранее записанный CI import defect в другом окружении.
Первый sandboxed full run: **466 failed, 1460 passed, 1 skipped, 1454 warnings in 78.98s**;
все 466 failed cases содержали loopback socket `PermissionError: Operation not permitted`.
Итоговый full run повторён только для устранения подтверждённого sandbox restriction,
с разрешёнными local test sockets; код между этими full runs не менялся.
`git diff --check` — PASS; local documentation links и AST contract audit (owner/conn,
отсутствие connect/commit/rollback в query module) — PASS.
Никаких Google calls, OAuth, encryption adapter, flags, routes, frontend, workers/runtime,
новых dependencies, live DB migrations, staging/production checks или Git mutations.
GC2 storage готов для отдельного GC3; GC3 начинается с encryption/settings gate и
не наследует утверждение encryption readiness из наличия ciphertext поля.
