# Guide OS — Google Calendar: продуктовый контракт и roadmap

> GC0/GC1 завершены; GC2 storage реализован локально 2026-10-29.
> GC3a settings/credential crypto реализованы локально 2026-10-29; GC3 в целом не завершён.
> GC3b1 durable state/PKCE реализован локально 2026-10-30. GC3b2 provider/finalization/refresh
> реализованы локально 2026-11-05. GC3b2r durable revocation coordination реализована
> локально 2026-11-05; recovery после dispatch остаётся fail-closed, без automatic force-clear.
> GC3c API и GC4 connection UI реализованы локально по переданным владельцем итогам
> 2026-11-06. GC5 manual-load API реализован локально; live OAuth/WebView/proxy-log gates открыты.
> GC6 preview/edit/ignore и manual-load UI реализованы локально 2026-11-07.
> GC7 single-candidate и GC8 batch conversion реализованы локально 2026-11-07; background
> runtime не реализован. Overall GC3 остаётся незавершённым; live gates не закрыты.
> Эта редакция заменяет историческую нумерацию GC0–GC13 и прежние рекомендации
> окна «90 дней назад / 365 вперёд». Исторические release evidence не изменяются.

## 1. Статус требований и границы

**Требования владельца (R):** первый релиз — только чтение Google Calendar → Guide OS,
выбор календарей пользователем, отдельные кандидаты с просмотром и редактированием,
создание обычного тура только после явного подтверждения. Начальная загрузка — от
сегодня в `Asia/Tashkent`, по умолчанию на 12 месяцев вперёд; учитывается дата
возникновения события, а не его создания. Google writes отсутствуют.

Обязательны durable owner-scoped source link, защита от повторного подтверждения,
явный review изменений источника, сохранение туров при удалении Google event и
отключении, session ownership, server-side tokens, default-off flag и независимость
core Guide OS от Google failures. Совпадения названия/даты/времени — только подсказки,
никогда не автоматическое объединение.

**Одобрено владельцем в GC1 (R1–R7):** отсутствие влияния candidates на core;
включение ongoing с полными редактируемыми датами; явная daily rate (включая явно
введённый 0), видимые reserved/unpaid; отсутствие автоматического возврата ignored
и deleted imported tours; очистка credentials/drafts при disconnect с сохранением
минимальных links/ignore/tombstones без descriptions до явного удаления integration
data; partial-success batch с результатом каждого события; checks каждые 30 минут
и manual refresh. R1 заменяет историческое правило pre-confirmation occupancy.
Остальные технические рекомендации ниже не становятся автоматически утверждёнными.

В первом import scope: OAuth read-only, выбор календарей, ручная загрузка,
preview/edit, single и batch confirmation, review source changes, background
incremental loading и закрытый staging pilot. AI-классификация, keyword filtering,
Telegram notifications, push webhooks — отложенные улучшения, не prerequisites.
Apple/iCloud/Exchange/CalDAV и отдельное native app вне scope.

## 2. Продуктовый контракт

### Окно и нормализация

R: календарь выбирается явно; невыбранные календари не загружаются. Сегодня
вычисляется на сервере в `Asia/Tashkent`. P2 (одобрено владельцем в GC5, 2026-11-06): окно — полуоткрытый интервал от 00:00
сегодня до 00:00 даты через 12 календарных месяцев (для 29 февраля — последний
день соответствующего месяца). Это календарные месяцы, не фиксированные 365 дней.

R2: включать occurrences, пересекающие окно (`start < windowEnd`, `end > windowStart`),
включая начавшиеся раньше и ещё идущие на его начало; завершившиеся к началу не
включать. Сохранять исходный полный интервал, не обрезать его молча до сегодня.
Перед подтверждением показать все создаваемые даты, включая прошлые: они могут
влиять на прошлые итоги. Владелец одобрил полные даты; пользователь может изменить их до подтверждения.

Recurring events обрабатываются как отдельные occurrences в окне; изменения
серии/перенесённые exceptions не должны создавать повторный occurrence. All-day
границы интерпретируются как календарные даты с исключающим концом; timed events
переводятся в бизнес-timezone с сохранением исходного timezone/интервала для review.
Точная provider identity и нормализация проверяются в GC1/GC5. Непредставимые в
текущей форме интервалы (например, ночной timed multi-day) требуют ручного исправления
или остаются неподтверждаемыми с объяснением; не расширять модель туров скрыто.

### Состояния и владение

Названия ниже — продуктовые состояния, не готовая схема БД/API.

| Состояние | Переход и поведение |
|---|---|
| Candidate | Загруженный source snapshot; отдельная заготовка, не tour/day_off |
| Edited draft | Локальные правки кандидата; source snapshot хранится отдельно |
| Ignored | Пользователь скрыл кандидата; R4: sync не возвращает его автоматически |
| Source removed | Источник явно удалён/cancelled; R4: неподтверждённый кандидат скрыт, подтверждение запрещено |
| Converted | Атомарно создан обычный tour и durable link; отдельный кандидат больше не дублирует его |
| Linked tour deleted | Личный тур удалён существующим способом; R4: tombstone связи препятствует повторному созданию при sync |

Source-change pending — отдельный признак новой source revision, а не автоматическая
смена состояния тура. Connection имеет состояния disconnected, connecting, connected,
reauthorization required и error; syncing — операционный признак. Ошибка загрузки
не означает удаление источника. Отсутствие в странице/окне или снятие выбора календаря
также не является доказательством удаления.

До conversion Google владеет source snapshot; пользователь владеет draft overrides.
Новая загрузка не затирает введённые правки: сохраняет новую revision и предлагает
review. После conversion Guide OS владеет **всеми** полями тура, включая название,
даты/время, компанию, маршрут, заметки, статус, оплату и ставку. Google не может
автоматически обновлять ни одно поле. Review показывает diff и позволяет явно
выбрать изменения, повторно валидируя актуальный tour; локальные финансовые данные
и правки не теряются. При конкурентной правке требуется повторный review.
Удаление Google event лишь помечает source link; подтверждённый tour сохраняется.

### Подтверждение, занятость и деньги

**R1 — одобренная замена старого occupancy rule:** ни candidate, ни edited draft,
ни ignored не влияют на occupancy, availability (включая Guide Operator), income,
statistics или reminders. Даже загрузка all-day события не блокирует дату.
После conversion действует только обычный tour, без второго источника занятости.

R: переиспользовать существующие создание, validation, conflict warnings и multi-day
behavior через общие services. Не вводить отдельные правила для личных туров.
[API contract](API_CONTRACT_v1.md), разделы 2.4, 6–9 и 11, описывает различие:
бот сохраняет date-level warning с подтверждением; Mini App использует date warning
с acknowledgement и блокирует time/day-off overlap. GC1 сверяет это с текущими
кодом/тестами; GC0 не меняет ни один из этих путей. Конфликт/ошибка оставляют draft
и не создают частичный tour/group или link.

R: неизвестный доход не превращается молча в 0; daily rate отличается от total price.
Текущая модель остаётся integer USD daily rate, итог — ставка × дни тура, с текущим
распределением по периодам. **R3:** draft хранит unknown отдельно от числа; conversion
требует явного ввода/подтверждения дневной ставки, включая сознательно выбранный 0.
Цена из текста Google не считается подтверждённой ставкой. Total price показывается
отдельно как справочная величина и требует ручного ввода daily rate; автоматического
деления/округления и новой финансовой модели нет. Preview показывает ставку, число
дней и расчётный итог. **R3:** `reserved` и `unpaid` предвыбраны, видимы и редактируемы
перед подтверждением, а не назначаются скрыто.

Single confirmation создаёт один логический tour/group. Batch — явный выбор элементов
и review каждого с теми же полями, ставкой и конфликтами. R6: результат по каждому
элементу, допускающий частичный успех; успешные не повторяются при retry, проблемные
остаются drafts. Нет blanket-подтверждения unknown income или обхода conflicts.

### Дедупликация и повторная загрузка

R: source identity связана с session owner, Google account, calendar и устойчивой
event/occurrence identity; названия и даты не являются ключом. Durable link указывает
на логический tour/group, не на случайную дневную строку multi-day. Reconnect той же
учётной записи не обнуляет идентичность. Разные аккаунты/владельцы изолированы.

Создание tour/group и запись link — одна атомарная операция с защитой uniqueness и
конкурентных подтверждений. Повторный click/retry, в том числе с новым request key,
возвращает существующий результат; конфликтующее повторное тело не создаёт второй
тур и требует review. Обычный request idempotency key не заменяет durable source link.

R4: ignored identity сохраняется при изменении source; вернуть в review можно явно.
После удаления импортированного тура link/tombstone остаётся: sync/reconnect/full reload
не создают новый tour или подтверждаемый дубль. Повторный import требует отдельного явного действия пользователя; UX проектируется
в GC9, автоматическое восстановление запрещено. Сходство с существующим личным
туром лишь показывается пользователю; автоматическая привязка/merge исключены.

### Отключение, безопасность, отказоустойчивость

R: disconnect немедленно останавливает дальнейшую синхронизацию и сохраняет все
подтверждённые туры. In-flight callbacks/jobs после отключения не должны записывать
данные от старого connection. R5: удалить локальные access/refresh credentials,
remote revoke при обычном disconnect не вызывается (owner decision GC3c, 2026-11-05,
заменяет прежнее требование best-effort provider revocation). Разрешения пользователь
отзывает отдельно в Google Account. Скрыть и удалить unconfirmed snapshots/draft content,
предупредив о потере правок до отключения; оставить минимальные owner-scoped
links/tombstones/ignored identities для dedup после reconnect. Минимальные records не содержат event descriptions и сохраняются до явного удаления
integration data. Явный reimport требует действия пользователя; sync его не запускает.

Session определяет owner всех connections/calendars/candidates/links/tours; body/query
identity не доверять. Cross-user reads, writes, confirmation, batch и disconnect
fail closed. OAuth state одноразовый, ограниченный по времени, связан с инициатором
и окружением; backend обменивает code. Google access/refresh tokens и client secrets
остаются server-side, защищены при хранении; никогда не попадают в frontend payloads,
URLs приложения, logs, документацию, fixtures с реальными данными или Git.

Отдельный flag `GOOGLE_CALENDAR_INTEGRATION_ENABLED=false` по умолчанию: отключает
Google flow и jobs, сохраняет обычные tours и работу Guide OS. Ошибки Google локальны
для интеграции; bounded retries, безопасный status и ручной retry не ломают core.
Действующие personal tours, day_off, daily tips, GuideShop, Guide Operator, income,
statistics, reminders и Telegram UX сохраняют правила. Новых Telegram сообщений нет.

## 3. Пересмотренная последовательность GC0–GC11

Каждая строка — одна логическая задача, не разрешение начать её автоматически.
До каждого изменения: ANALYZE → PLAN → CODE; назвать конкретные файлы и проверки.
Лимит — не более пяти файлов; если нужны дополнительные, заранее разбить этап на
подзадачи с теми же gates, а не расширять scope по ходу. Указанные проверки — будущие
acceptance gates, не результаты GC0. API DTO проектируются в соответствующем этапе
после аудита; текущий API contract GC0 не переписывает как будто endpoints существуют.

### GC0 — контракт (завершён)

- Scope: этот контракт, статусы требований и предложений и обновление карты проекта.
- Exclusions: код, аудит реализации GC1, окружения, commit/push/deploy.
- Prerequisites: запрос владельца, AGENTS.md, roadmap и релевантный API contract.
- Acceptance: lifecycle/ownership и решения явны, новая нумерация и release gates записаны.
- Verification: review против требований, согласованность двух docs, `git diff --check`.

### GC1 — целевой code audit

- Scope: найти точные auth/service/DB/form/conflict/multi-day seams и tests; описать
  минимальные изменения, source occurrence identity, unsupported time cases и DTO plan.
- Exclusions: implementation, migrations, OAuth setup и deploy.
- Prerequisites: GC0 и решения владельца R1–R7; результат: [GC1 audit](GOOGLE_CALENDAR_IMPLEMENTATION_AUDIT_GC1.md).
- Acceptance: карта конкретных точек расширения и task split ≤5 файлов, список решений
  перед GC2/GC5/GC7; расхождения API docs с кодом отмечены без попутного рефакторинга.
- Verification: targeted reads кода/тестов, evidence с путями; docs diff check.

### GC2 — storage (реализован локально 2026-10-29)

- Реализовано: additive Google tables, owner-scoped queries, composite FK/uniqueness,
  canonical occurrence identity, ciphertext-only credentials boundary, unknown/explicit-zero
  rate, logical group link, generation guards, atomic disconnect и integration-data deletion.
- Helpers требуют caller-owned write transaction; conversion и deletion hooks не добавлены.
  Encryption/key provisioning — GC3 gate, не подтверждённая готовность.
- Targeted storage: **35 passed**; full backend: **1926 passed, 1 skipped**.
  Первый sandboxed full run заблокирован loopback permissions; итоговый прогон
  с разрешёнными local sockets завершён без failures. Полные checks/ограничения см.
  [GC2 evidence в аудите](GOOGLE_CALENDAR_IMPLEMENTATION_AUDIT_GC1.md#gc2--реализованный-storage-контракт-2026-10-29).
- Ни live migration, ни staging/production validation, commit/push/deploy не выполнялись.

- Scope: owner-scoped connections, selected calendars, snapshots/drafts, revision,
  source links и tombstones; token storage boundary, atomic conversion contract.
- Exclusions: OAuth network, UI, реальная загрузка/создание tours.
- Prerequisites: GC1; решения R1/R4/R5 и retention policy для затронутой схемы.
- Acceptance: идемпотентная migration, uniqueness occurrence/reconnect и logical group
  linkage, старые tours неизменны. Если >5 файлов: GC2a schema, GC2b queries отдельно.
- Verification: isolated migration/ownership/uniqueness/rollback и multi-day link tests.

### GC3 — backend OAuth (в целом не завершён)

GC3 разбит на GC3a settings/crypto, GC3b1 durable state/PKCE, GC3b2 provider protocol,
GC3b2r durable revocation guard, GC3c connection/calendar API;
каждая подзадача ограничена пятью файлами и отдельными tests. GC3a не реализует routes.

- Scope: default-off settings, start/callback/status/disconnect, read-only consent,
  server-side code exchange, refresh/reconnect, calendar listing/selection API.
- Exclusions: frontend, event loading, Google writes и production setup.
- Prerequisites: GC2, отдельные staging OAuth client/redirects и secret provisioning,
  согласованные disconnect/retention правила; минимальные read-only scopes проверить.
- Acceptance: одноразовый session-bound state, безопасное хранение/очистка credentials,
  чужие IDs недоступны; никакие tokens не возвращаются клиенту.
- Verification: mocked provider tests: state replay/expiry/wrong owner, denied consent,
  refresh/revoke errors, disconnect races, redaction.

#### GC3a — settings и credential encryption foundation (реализован локально)

Файлы: `services/google_calendar_settings.py`, `services/google_calendar_crypto.py`,
`tests/test_google_calendar_security_foundation.py`, `.env.example`, этот roadmap.
GC2 schema/query contracts и действующие integrations не менялись.

**Settings contract.** `GoogleCalendarSettings.from_env(values=None)` загружает значения
только при явном вызове; injectable Mapping полностью заменяет environment, без fallback.
Imports не читают конфигурацию, не создают ключи и не обращаются к сети.

| Variable | Контракт |
|---|---|
| `GOOGLE_CALENDAR_INTEGRATION_ENABLED` | Default false; true/1/yes/on либо false/0/no/off, case-insensitive/trim; явно пустое/неизвестное значение отвергается |
| `APP_ENV` | При enabled обязателен: development/test/staging/production; неизвестный explicit environment отвергается даже при disabled |
| `GOOGLE_CALENDAR_CLIENT_ID` | При enabled непустая строка, без control characters и окружающих пробелов |
| `GOOGLE_CALENDAR_CLIENT_SECRET` | Те же требования; hidden repr, ошибки не содержат значения |
| `GOOGLE_CALENDAR_REDIRECT_URI` | При enabled обязателен; absolute HTTPS + hostname + callback path; без userinfo/query/fragment/percent escapes/backslash/control characters; корректный port если задан |
| `GOOGLE_CALENDAR_ENCRYPTION_ACTIVE_KEY_VERSION` | Одна active version, присутствующая в keyring; version `[A-Za-z0-9_-]{1,32}` |
| `GOOGLE_CALENDAR_ENCRYPTION_KEYRING` | JSON object version → canonical standard-base64 32-byte AES key; ≤8 keys, ≤8192 JSON chars; duplicate versions/invalid encoding/length отвергаются |

Disabled работает без Google values/keys. Явно предоставленные malformed values всё
равно fail closed; пустые placeholders допустимы только для необязательных disabled
полей. Keyring не имеет default/generated key или plaintext fallback. Прямое создание
settings также валидируется; immutable tuple keyring и secret fields скрыты в repr.

Local exception: **только development/test** допускают HTTP на точных localhost,
127.0.0.1 или [::1], с explicit port и callback path. Staging/production требуют HTTPS
и отвергают эти loopback hosts. Validation структурная, не DNS/provider verification.
Staging не выбирает production values как fallback: все значения поступают из одного
явного environment mapping; credentials/keys нужно provision раздельно.

`.env.example` содержит только закомментированные optional placeholders. Они намеренно
не добавляют active assignments и не включают интеграцию; это сохраняет существующий
строгий environment/docs guard без шестого файла. Production writer/runtime consumer
не подключены.

**Crypto API и envelope.** `CredentialContext(environment, owner_user_id, account_key)`
требует известный environment, positive integer owner ≤2^63−1 (не bool), непустой opaque
account key ≤1024 chars без controls/окружающих пробелов. Никакой identity из request
body не становится доверенной за счёт шифрования: session binding — будущий API gate.

`CredentialPayload` имеет ровно `access_token`, `refresh_token`, `expires_at`, `token_type`:
минимум один token; каждый token — 1…8192 printable ASCII chars без whitespace либо
NULL. `token_type` только Bearer. `expires_at` — NULL либо integer Unix seconds
0…253402300799, только при наличии access token; bool/float отвергаются. Это storage
payload validation, не OAuth expiry/refresh logic. Unknown/duplicate JSON fields,
неверный shape и некорректный payload после аутентифицированного decrypt отвергаются.

`GoogleCalendarCredentialCipher(settings)` требует enabled validated settings.
`encrypt(payload, context)` возвращает `EncryptedCredentials(ciphertext, key_version)`;
`decrypt(ciphertext, context, key_version=stored_row_version)` проверяет header/row/key
version и возвращает validated payload. В SQL следует передавать оба поля результата;
в decrypt обязательно передавать version из GC2 row, не доверять только envelope header.

Binary envelope v1: `b'GC' | 0x01 | uint8(version_length) | ASCII key_version |
12-byte secure random nonce | AES-GCM ciphertext + 16-byte tag`. Version length 1…32,
полный envelope ≤20000 bytes, JSON plaintext ≤18000 bytes. New encryption всегда
использует active key и новый nonce из `secrets.token_bytes(12)`; ключ — AES-256-GCM
из существующего cryptography. Неизвестные magic/envelope/key versions, malformed,
truncated, oversized envelopes и authentication failure дают только sanitized error.
Формат/AAD учитывает [официальный AESGCM contract](https://cryptography.io/en/latest/hazmat/primitives/aead/#cryptography.hazmat.primitives.ciphers.aead.AESGCM).

AAD: exact envelope header + canonical compact ASCII JSON tuple
`[purpose, 1, environment, owner_user_id, account_key, key_version]`, где purpose —
фиксированный `guide-os-google-credentials`. Typed JSON и header length исключают
неоднозначность разделителей; environment должен совпасть с cipher settings. Wrong
owner/account/environment/version, включая согласованную подмену header+row version
при одинаковом key material, не проходит authentication. Plaintext/ciphertext/keys не
логируются; context, payload, cipher и settings имеют redacted/secret-safe repr.

**Generation и replay.** Connection generation намеренно **не включена** в envelope/AAD:
это connection/job lifecycle, а не durable owner/account identity. GC2 active-generation
write guards, purge credentials при reconnect/disconnect и caller-owned transaction
остаются обязательными. Crypto само по себе не защищает от replay старого envelope
в том же контексте; future writer/rotation должен проверять generation и актуальность
row/revision под write lock. GC3a не создаёт production credential writer.

**Rotation contract (будущая операция).** Provision новую key version отдельно в нужном
environment → сохранить старую key в ring → переключить active version для новых writes →
перешифровать старые rows с проверкой generation и неизменности исходной row в guarded
transactions → проверить полноту migration/readability → лишь затем retire old key.
Configured older keys остаются read-only доступными decrypt; unknown/removed key fail
closed. Live rotation job и изменение существующих stored rows не выполнялись.

**Verification (2026-10-29).** Команда `.venv/bin/python -m pytest -q
 tests/test_google_calendar_security_foundation.py tests/test_google_calendar_storage.py
 tests/test_environment_documentation.py` — **120 passed in 1.52s**: 84 новых security
cases, 35 GC2 storage cases и 1 environment/docs guard. `git diff --check` — PASS.
Проверяются
settings/default off/invalid values/redirect/keyring, secret-safe repr/errors/logs,
nonce/round trip, context/version/material isolation, corrupt/unknown/oversized envelope,
authenticated-invalid payload, rotation и GC2 encrypted round trip/rollback/stale write.
Tests запрещают sockets/DNS и используют ephemeral keys/synthetic credentials/temp DB.
Full backend suite не повторяется: shared runtime/schema/query code не менялся.

Local crypto/storage verification **не является live secret provisioning**. OAuth,
runtime integration, staging и production не выполнялись; overall GC3 не complete.

#### GC3b1 — durable OAuth attempts / PKCE (реализован локально 2026-10-30)

Пять файлов: `database/db.py`, `database/google_calendar_queries.py`, новый
`services/google_calendar_oauth_state.py`, новый `tests/test_google_calendar_oauth_state.py`,
этот roadmap. GC3a credential/settings contracts и cipher не менялись; никаких provider
requests, authorization URLs/scopes, routes, runtime wiring или tours writes.

**Проверенные protocol sources (2026-10-30):**

- [Google web-server OAuth: state](https://developers.google.com/identity/protocols/oauth2/web-server#creatingclient):
  state возвращается в callback; клиент обязан защищать flow от CSRF. GC3b1 выбирает
  random state с durable server-side initiator binding вместо требования Telegram cookie
  в другом браузере. Это state foundation, не доказательство безопасности будущих routes.
- [Google PKCE parameters](https://developers.google.com/identity/protocols/oauth2/native-app#step1):
  verifier 43…128 unreserved ASCII; S256 — SHA-256 + base64url без padding.
  Эта ссылка используется для PKCE semantics, не для выбора desktop OAuth client flow.
- [RFC 7636 §§4.1–4.2 и Appendix B](https://www.rfc-editor.org/rfc/rfc7636):
  реализация использует 32 secure random octets → 43-char unpadded base64url verifier и
  только S256; стандартный Appendix B vector проверен тестом. State — отдельные 32 octets,
  не verifier. Provider/client-type compatibility позже проверяется в GC3b2.

**Durable schema.** Additive `google_calendar_oauth_epochs` хранит только owner user_id,
server environment и positive epoch; PK(owner, environment), FK users. Epoch выдаётся
существующим anonymous monotonic allocator GC2, не зависит от наличия Google account.

`google_calendar_oauth_attempts`: unique 32-byte SHA-256 state_digest (raw state не
хранится), owner/environment composite FK, 32-byte session_binding, guard_epoch,
фиксированный settings redirect_uri, SHA-256 client ID binding, integer created_at /
expires_at, status pending/consumed/invalidated, encrypted verifier/key_version и
consumed_at. CHECK ограничивает TTL ≤600 секунд и consistency статуса/секретов;
unique partial index допускает только одну pending attempt на owner/environment.
Нет account_key/email, raw bearer, authorization code, plaintext verifier или event data.

**Service API.** `GoogleCalendarOAuthStateService(settings, clock=...)` загружается
явно; clock возвращает integer UTC Unix seconds. Issue/consume/management/final guard
при disabled settings отвергаются sanitized error, без provider calls.

| Primitive | Реализованный контракт |
|---|---|
| `issue(owner, session_binding)` | Создаёт durable pending attempt и возвращает redacted `IssuedOAuthAttempt`: state, code_challenge, S256 и expires_at; verifier наружу не возвращается |
| `consume(state)` | Без callback owner/bearer параметров: canonical state → digest → persisted owner/session. Учитывает environment, current epoch, fixed redirect/client binding, pending status и clock boundary |
| `assert_current(conn, consumed)` | Guard для будущей finalization под caller-owned write transaction; проверяет consumed/current epoch/lifetime и тот же server config. Не создаёт connection и не выполняет provider I/O |
| `invalidate(owner, session_binding)` | Инвалидирует pending и consumed attempts только этого owner/session/environment, стирает verifier; чужую сессию не затрагивает |
| `cleanup(owner, limit=100)` | Удаляет expired rows только данного owner/environment; bound 1…100, expiry order; scheduler не добавлен |

Инициатор обязан получать owner из authenticated Mini App session. `session_binding` —
ровно 32 bytes **server-side session digest**, например decoded persisted token_hash;
не bearer token и не свободный frontend ID. GC3b1 не проверяет Mini App session table и
не добавляет logout hook: future authenticated start/revoke handlers должны передавать
проверенную binding и вызывать invalidation. Сервис нельзя выставлять как generic
endpoint, принимающий owner/session из JSON.

TTL = **600 секунд**. Consume допустим при `created_at ≤ now < expires_at`; ровно на
expiry и при clock раньше creation — отказ. Cleanup физически удаляет строки лишь при
явном вызове; автоматического удаления/job нет. До cleanup expired encrypted data
остаётся в БД, но consume запрещён. Epoch fence остаётся без account identifiers.

**External-browser callback boundary.** Будущий callback получает только opaque state
и provider response; state служит capability для single-use lookup persisted initiator.
Original Telegram bearer/cookie и callback-supplied user/account identity не нужны и
не доверяются. Возвращаемый `ConsumedOAuthAttempt` — только server-memory receipt с
owner/session binding и verifier, redacted repr; не frontend DTO и не serializable
client evidence. Raw state/authorization query/verifier/ciphertext не должны попадать
в HTTP access logs будущего callback — это отдельный wiring gate.

**Single-use policy.** Service consume выполняет claim и erase verifier внутри
`run_write_with_retry` / BEGIN IMMEDIATE; material возвращается только **после commit**.
Параллельные callbacks имеют ровно одного successful consumer. Replay/invalidated /
expired/unknown state fail closed. Claimed attempt остаётся consumed даже при failed
verifier authentication/unknown key; provider failure/denial/timeout после успешного
consume также никогда не переоткрывает attempt. Для retry пользователь явно начинает
новый flow. Database transaction failure до commit возвращает только sanitized error;
query primitives могут rollback как часть caller transaction и не выдают plaintext.

**Purpose-specific verifier envelope.** Используется тот же provisioned GC3a keyring,
но отдельный формат: `b'GP' | 0x01 | uint8(version_length) | ASCII key_version |
12-byte secure random nonce | AES-256-GCM ciphertext+tag`; общий bound 512 bytes.
Credential envelope `b'GC'` и `CredentialPayload` не используются и не принимаются.
AAD = header + canonical compact ASCII JSON tuple из purpose
`guide-os-google-oauth-pkce`, version 1, environment, owner, state digest, session binding,
epoch, redirect URI, client binding, creation/expiry и key version. Это защищает verifier
и immutable attempt context; никакой фиктивный Google account не создаётся.
Version header обязан совпасть с row key_version; active key используется для новых
attempts, configured older keys — для reads; removed/unknown key fail closed и claim
не восстанавливается. Repr/errors не содержат state/verifier/owner/session, logging не
добавлено. Crypto authentication не заменяет durable lifecycle checks.

**Lifecycle races — что уже связано и что ещё не связано.** Новый issue conservatively
supersedes **все** предыдущие pending/consumed attempts данного owner/environment,
в том числе из других sessions; это явная one-current-flow policy. Операции GC2
`disconnect`, `reconnect`, `delete_integration_data` теперь внутри своей caller transaction
инвалидируют pending/consumed attempts и меняют owner OAuth epoch. Это conservative
owner-wide fence по всем accounts/environments в данной DB: pending flow ещё не знает
verified account identity. Реальные staging/production DB должны оставаться раздельными.
Другой owner не затрагивается; tours и их deletion behavior не меняются.

Integration-data deletion удаляет прежние account records как в GC2; attempts/epochs
вообще не содержат account identifiers. Инвалидированные строки сохраняют только
minimal digest/context до expiry cleanup, verifier уже стёрт. Missing connection не
считается разрешением завершить старый flow; durable owner epoch/status блокируют его
и после удаления/recreation connection.

Провайдер может ответить **после consume** и после disconnect/new attempt. Поэтому
будущий orchestrator обязан: consume один раз → provider processing **вне write lock** →
проверить provider identity → в одной final write transaction вызвать `assert_current`
**до первого connection/credential write**, затем применить connection generation guard
и credential storage. Если собственный `reconnect` инвалидирует receipt, это нормально:
pre-write guard уже выполнен под тем же lock; повторно использовать receipt нельзя.
GC3b1 реализует guard и GC2 invalidation primitives, но не finalization orchestrator;
без его обязательного guard нельзя заявлять end-to-end race protection.

Future session logout/revoke/cancel должен вызывать `invalidate(owner, binding)`;
start нового authorization flow должен использовать `issue`, не обходить epoch.
Future runtime cleanup обязан вызывать bounded `cleanup`; provider-error handling не
должен менять consumed обратно в pending. Ни один из этих HTTP/runtime consumers пока
не реализован. Query helpers используют caller-owned connection без commit/rollback /
independent connection; callback capability lookup — намеренное исключение из обычного
owner-argument lookup, owner извлекается из защищённой persisted attempt.

**Verification (2026-10-30):**

- `.venv/bin/python -m pytest -q tests/test_google_calendar_oauth_state.py tests/test_google_calendar_storage.py tests/test_google_calendar_security_foundation.py` — **181 passed in 2.87s** (62 OAuth-state, 35 GC2 storage, 84 GC3a security cases).
- Один итоговый `.venv/bin/python -m pytest -q` — **2072 passed, 1 skipped, 1454 warnings in 76.51s**, exit 0. Failures нет; это локальный результат, не закрытие исторического CI defect в другом окружении.
- Перед full run отдельная loopback probe получила sandbox `PermissionError` на bind 127.0.0.1. Для full run запрошено разрешение только на execution с локальными test sockets; заблокированный full suite не запускался и повторного full run не было.
- `git diff --check` — PASS. Статически проверено отсутствие connect/commit/rollback в query module, logging/network imports в новом service и существование local roadmap links.

Tests используют fake clock, temp DB, synthetic sessions и ephemeral keys; sockets/DNS
в новых tests запрещены. Никакого live provisioning, account access, staging/production
configuration, Git mutations или deploy. Overall GC3 остаётся incomplete.

#### GC3b2 — provider protocol / guarded finalization (локальная реализация 2026-11-05)

Изменены только пять файлов: новые `services/google_calendar_oauth_client.py`,
`services/google_calendar_connection_service.py`, `tests/test_google_calendar_oauth_provider.py`,
`tests/test_google_calendar_connection_service.py` и этот roadmap. GC2/GC3a/GC3b1
contracts/schema не менялись. Реализованы provider primitives, finalization и guarded
refresh. На этапе GC3b2 remote revocation была отложена; реализованный GC3b2r contract ниже
дополняет исходный local-only режим явной опцией revoke=True.

**Official protocol verification (2026-11-04/05).**

- [Google web-server flow](https://developers.google.com/identity/protocols/oauth2/web-server):
  web application client, fixed registered redirect, offline access, consent, granted
  scope validation, refresh и revoke. Google может не вернуть refresh token повторно;
  возвращённые grants проверяются. Remote revoke действует на project/account grant,
  включая scopes/tokens других clients того же project; эффект может быть отложен.
- [Google OAuth Flow reference](https://googleapis.dev/python/google-auth-oauthlib/latest/reference/google_auth_oauthlib.flow.html)
  поддерживает web client type и PKCE verifier; [Google OAuth client parameters](https://googleapis.dev/nodejs/google-auth-library/latest/interfaces/GenerateAuthUrlOpts.html)
  включают code_challenge / code_challenge_method. Используется GC3b1 S256; Google SDK
  не добавляется в dependencies, protocol реализован поверх установленного aiohttp.
- [Calendar scopes](https://developers.google.com/workspace/calendar/api/auth): выбраны
  `calendar.calendarlist.readonly` и `calendar.events.readonly` с полным Google scope
  prefix; calendar writes, broad calendar access и email scope не запрашиваются.
- [Google OAuth2 v2 UserInfo contract](https://www.googleapis.com/discovery/v1/apis/oauth2/v2/rest)
  и [userinfo.get fields](https://developers.google.com/resources/api-libraries/documentation/oauth2/v2/python/latest/oauth2_v2.userinfo.html):
  identity — opaque user `id`, полученный непосредственно по fixed HTTPS Google API с
  bearer access token из client-authenticated code exchange. Дополнительное разрешение
  [userinfo.profile](https://developers.google.com/identity/protocols/oauth2/scopes#oauth2).
  Запрашивается только response field `id`; profile/email extras игнорируются и не хранятся.
  Decoded ID tokens, OIDC claims и calendar IDs как identity не используются; OIDC flow
  и nonce не вводятся. Raw ID берётся только от Google endpoint, не из callback/body.

**Provider client.** `GoogleCalendarOAuthClient(settings, transport=None,
owns_transport=False, clock=None)` явно создан и не подключён к runtime. При отсутствии
transport lazily создаёт свой aiohttp ClientSession (trust_env=False); own session
закрывается через async context/close, borrowed transport остаётся caller-owned, кроме
явного owns_transport=True. Connection service заимствует provider, не закрывает его.

Fixed endpoints: accounts.google.com `/o/oauth2/v2/auth`; oauth2.googleapis.com `/token`
и `/revoke`; www.googleapis.com `/oauth2/v2/userinfo`. Callback/service не принимает
endpoint/redirect/scope overrides. Request timeout total 15 s, connect 5 s, read 10 s;
response ≤65536 bytes с проверкой заявленного length и фактического stream bound.
Credentials передаются POST form или Authorization header, никогда query string.
Credential-bearing requests не следуют redirects; 3xx отвергаются. Ни code exchange,
ни refresh/revoke автоматически не повторяются после ambiguous transport failure.

`authorization_url(issued)` использует fixed client/redirect/scopes, GC3b1 state и S256,
response_type=code, access_type=offline, prompt=consent, include_granted_scopes=false.
`ConnectionService.start(owner, trusted_session_digest)` вызывает GC3b1 issue и
возвращает redacted `AuthorizationStart(url, expires_at)`. URL/state — sensitive transient
output для будущего orchestrator; не логируются, не сохраняются и не входят в repr.

Token responses требуют HTTP 200, JSON object без duplicate fields, token_type=Bearer,
непустой printable access token, integer expires_in 1…604800 и полный required scope
set. Refresh token, если поле присутствует, должен быть непустой валидной строкой.
Unknown response fields (включая id_token) не интерпретируются. Поле scope обязательно
**и при refresh**: без durable grants evidence в GC3a payload нельзя молча предполагать
permissions при omitted scope; такой ответ fail closed с InsufficientGrants. Live
совместимость этого strict policy проверяется на staging до rollout; если Google
реально опускает scope, понадобится отдельное хранение grant evidence или поддержанный
способ проверки, а не permissive fallback.

Typed sanitized errors: `GoogleOAuthTransientError` (transport, 429/5xx),
`GoogleOAuthAuthorizationError` (invalid/denied authorization),
`GoogleOAuthInsufficientGrants`, `GoogleOAuthRevokedCredentials` (invalid refresh grant /
invalid access identity request), `GoogleOAuthProtocolError`. Raw response/error_description,
codes, verifier, tokens и HTTP library errors не входят в public results/errors/logs.
Token grant доступен только server-side orchestration для encryption. Provider result и identity
имеют redacted repr; public `ConnectionState` содержит только status/revocation outcome.

**Callback/finalization.** `callback(state, code=..., error=...)`:

1. GC3b1 consume commit выполняется ровно один раз до provider processing. Callback
   owner не принимает. access_denied возвращает denied без provider calls или connection.
2. Code exchange использует сохранённый verifier и configured redirect; затем UserInfo
   подтверждает account identity. Provider I/O выполняется без SQLite write lock.
3. Новый unattended connection требует refresh capability. Если exchange не вернул
   refresh token, допускается только существующий connected **same owner/account** с
   текущими credentials: старый token проверяется отдельным refresh + UserInfo вне lock.
   Omitted refresh token этого refresh сохраняет старый; rotated token принимается.
   Missing/disconnected/purged credentials и revoked token не делают connection ready.
4. GC3a шифрует prepared credentials по environment + persisted owner + verified account.
   В **одной** final BEGIN IMMEDIATE transaction первым вызывается GC3b1 assert_current;
   fallback credentials дополнительно требуют прежний generation/ciphertext/key-version
   snapshot. Затем GC2 create/reconnect, новый generation и store_credentials.
   Reconnect штатно инвалидирует receipt; assertion уже выполнен под тем же write lock.
5. Любая ошибка final write откатывает connection и credentials вместе. Provider failure
   не возвращает consumed attempt в pending. Missing connection не обходится как
   разрешение stale callback. Existing source suppression остаётся по контракту GC2.

**Refresh.** `refresh(owner, verified_account_key)` читает generation + encrypted row в
короткой локальной transaction, закрывает её, decrypt/provider refresh/UserInfo выполняет
без DB lock. Account нового access token должен совпасть с management namespace.
Omitted refresh token сохраняет предыдущий; rotated token используется из ответа.
В writeback transaction повторно сравниваются connected status, generation **и exact
ciphertext/key_version snapshot**. Только после совпадения выполняется GC2 guarded write;
иначе результат stale, более новые credentials не изменяются. Это реализуемо текущими
caller-connection queries и BEGIN IMMEDIATE без новой conditional SQL helper/schema.
Concurrent local refresh имеет один snapshot winner; это не обещание координации
provider-side token rotation между независимыми remote requests. Runtime должен
избегать параллельного refresh одного grant; durable serialization следует увязать с
GC3b2r при появлении нескольких writers/workers.

Invalid refresh grant даёт reauthorization_required только если snapshot ещё актуален;
если credentials уже заменены, результат stale. Tours, suppression и сохранённые rows
не удаляются. DB status автоматически не меняется на новый enum (GC2 его не имеет);
future API обязан правильно показать reauthorization outcome. Timeout/protocol/grants
errors typed fail closed, без writeback и automatic retry.

**Disconnect и ограничение remote revoke.** `disconnect(owner, account)` требует
существующий connected namespace и атомарно вызывает GC2 local disconnect/purge плюс
OAuth-attempt invalidation. Возвращает disconnected / deferred_guard_required, не
сохраняет token для отложенной отправки. Поэтому local purge не зависит от provider и
не может позже отозвать grant новой авторизации. Повторный вызов для уже disconnected /
missing namespace fail closed; session cancel и data-deletion APIs ещё не добавлены.

Низкоуровневый `provider.revoke(token)` реализован и tested отдельно: fixed POST form,
bounded response, HTTP 200 с empty/empty-object body; ошибки sanitized. **Исходный local-only режим
connection service его не вызывает; явный revoke=True добавлен GC3b2r ниже.** Одна проверка generation перед remote call не
закрывает race: новая authorization может пройти после проверки или пока revoke в сети;
Google revoke затрагивает весь project/account grant. Поэтому best-effort remote revoke
orchestration в текущем GC3b2 **отложена**, а не объявлена безопасной/завершённой.

#### GC3b2r — durable revocation coordination (локально завершён 2026-11-05)

Завершено для **локальных publication/purge/dispatch guarantees**, описанных ниже.
Provider-level exactly-once, отмена отправленного запроса и automatic recovery после
remote dispatch **не заявляются и не реализованы**. Это намеренно conservative outcome,
а не release approval. Изменены пять файлов: `database/db.py`,
`database/google_calendar_queries.py`, `services/google_calendar_connection_service.py`,
новый `tests/test_google_calendar_revocation.py` и этот roadmap.

**Documented boundary / policy.** Проверена [официальная Google revocation documentation](https://developers.google.com/identity/protocols/oauth2/web-server#tokenrevoke)
(2026-11-05): revoke затрагивает account/project grant, все scopes и clients проекта;
HTTP 200 означает успешную обработку, HTTP 400 — error response; после success эффект
может наступить позже. В проверенном endpoint contract не дано cancellation/status API,
idempotency key или верхней границы задержки эффекта. Timeout/crash не доказывает,
что Google не получил запрос. Локальный lease или generation не может отменить его.
**Выбор реализации:** даже success/rejection после handoff не снимает fence автоматически;
это наша fail-closed policy, не обещание Google о вечной неопределённости.

**Coordination domain.** `google_grant_key(account)` = SHA-256 canonical compact ASCII
JSON tuple `["guide-os-google-account-fence-v1", verified_account_key]` (32 bytes).
Owner, client ID, environment и encryption key version намеренно не входят в key.
В **одной coordinator DB** все owners/client IDs одного Google account используют
общий fence. Client ID не выдаётся за project ID. Поскольку проверенного project mapping
в settings пока нет, это conservative **superset** Google grant boundary: разные
проекты того же account в этой DB тоже блокируются вместе. Разные Google accounts
независимы (tested). Multi-project independence внутри одной DB не реализована.

Для live activation нужна документированная project topology: один изолированный Google
project на coordinator DB и все его participating writers/clients под этим protocol.
Staging/production должны иметь разные projects либо явно общий coordinator protocol;
независимые DB при общем Google project безопасно координировать не умеют. Внешние apps,
старые процессы, Google Account UI и другие DB/clients не контролируются этим кодом;
их revocation/authorization может менять grant независимо. Во время rollout старые
writers должны быть остановлены до activation, а не писать поверх новых guards.

**Actual schema (additive/idempotent).**

- `google_calendar_grant_fences`: BLOB grant_key PK, monotonic epoch из GC2 allocator,
  phase, random 32-byte operation_id и integer updated_at. CHECK фиксирует phases и
  наличие operation capability только у non-clear row. Одна bounded metadata row на
  pseudonymous account; никакого token, ciphertext, owner/account/client ID или payload.
- `google_calendar_credential_publications`: composite owner/account PK/FK на credentials
  с ON DELETE CASCADE и grant_epoch. Сопоставляет active credential row с publication
  barrier; pre-GC3b2r row без такого evidence интерпретируется как epoch 0. Purge/delete
  credentials удаляет эту owner-scoped связь. FK на tours не добавлялся.

**State machine и recovery.** Status — доказательства, известные локально; in_flight
означает, что dispatch authority уже committed и запрос **мог** уйти, а не точный факт
записи байтов в сеть. Нет lease expiry, dispatch retry queue или automatic TTL release.

| Phase | Переход / публикация credentials |
|---|---|
| absent / clear | Publication допустима при актуальном epoch; новый revoke может получить exclusive operation capability |
| not_dispatched | Fence и local purge committed; provider handoff ещё не разрешён. Только holder может CAS claim → in_flight; duplicates не получают dispatch ownership |
| in_flight | Durable marker записан **до** provider call; crash в промежутке тоже считается неопределённым. Publication заблокирована |
| succeeded | Provider вернул успешный response; effect-settlement не доказан, fence остаётся |
| rejected | Typed negative authorization/revocation outcome; не используется как доказательство разрешения grant, fence остаётся |
| ambiguous | Timeout, cancellation после claim, unknown failure или восстановление оставшегося in_flight. Publication заблокирована без срока |

`recover_revocation(grant_key, expected_epoch, operation_id)` — **trusted operator-only
primitive**, не owner-facing API. Он сравнивает epoch + capability под write lock:
not_dispatched → clear с **новым** publication barrier и уничтожением capability;
in_flight → ambiguous; succeeded/rejected/ambiguous → recovery_required без снятия fence.
Stale holder не может clear/finish более новую operation. Late response после перевода
в ambiguous не меняет её обратно и не разрешает publication. Ни clock advance, ни
рестарт, ни удаление owner/account namespace не снимают blocking phase.

**Concrete disconnect API.** `disconnect(owner, account, revoke=False)` сохраняет прежний
GC3b2 local-only default и outcome deferred_guard_required (это historical label,
не отложенная очередь). Он не захватывает токен и не выдаёт dispatch capability.
Низкоуровневый coordinated revoke использует `disconnect(..., revoke=True)`.
По owner decision GC3c от 2026-11-05 этот режим не доступен через пользовательский API
до реализации recovery; обычное пользовательское отключение использует только local-only default.


В короткой BEGIN IMMEDIATE transaction проверяется принадлежащий owner namespace,
читается current encrypted row, при актуальном publication epoch извлекается только
refresh token (либо access token). Затем GC2 disconnect атомарно инвалидирует OAuth
attempts/generation, purges credentials и unconfirmed content и устанавливает
not_dispatched fence. Всё это одна transaction; DB failure откатывает purge и fence.
После commit plaintext token остаётся только в private redacted memory work item.
Provider I/O идёт **вне lock**, после отдельного durable CAS claim → in_flight.

Если token отсутствует, старый по publication epoch или не decryptable, local purge
всё равно выполняется и результат not_dispatched, без network call. Confirmed tours,
source suppression и links сохраняются. Duplicate/concurrent disconnect делает local
purge/invalidation для своего owner, но не получает чужую operation capability и не
отправляет повторный запрос. Повторный вызов уже disconnected namespace поддержан;
missing/foreign namespace fail closed до изменения global coordinator.

После handoff функция возвращает disconnected / confirmed_recovery_required либо
recovery_required. Provider failures не восстанавливают credentials. Cancellation до
claim оставляет not_dispatched для safe operator cancellation; после claim записывается
ambiguous (либо in_flight остаётся blocking при DB failure). Success с ошибкой локального
completion также оставляет blocking in_flight. При рестарте encrypted retry payload нет:
not_dispatched можно **отменить**, но не возобновить отправку потерянного token. После
любой возможной отправки автоматической повторной передачи нет.

**Publication guards.** До fallback-token validation и в final transaction callback
сначала проверяется GC3b1 receipt, затем grant fence. Receipt epoch (выданный в момент
issue из того же monotonic allocator) должен быть **новее** последнего grant barrier.
Так credentials, полученные до/во время неподходящего revoke, не публикуются даже
после safe cancellation not_dispatched. Fresh OAuth после нового clear barrier допустим.
GC3b1 assertion остаётся до первого create/reconnect/write; GC2 generation guards не
обходятся, reconnect штатно инвалидирует receipt под тем же lock.

Refresh snapshot включает grant_epoch и publication evidence конкретных credentials.
Перед provider I/O проверяется clear/current grant; writeback снова проверяет clear,
тот же epoch, generation и exact encrypted snapshot. Старый refresh не перезаписывает
row ни при активном fence, ни после safe clear с новым barrier. Fallback token не может
реиспользовать row прежнего barrier. `store_credentials` также отвергает blocking fence
и stale/missing expected epoch для account, у которого уже существует barrier; новый
optional grant_epoch argument backward-compatible только для untouched epoch-0 grants.
Это защитный storage gate, не замена full callback orchestration.

Старые credentials других owners не удаляются чужим disconnect; их service readiness
теперь recovery_required, а не возможность refresh/publish. Raw GC2 connected field
сам по себе не является effective ready. GC3c/read consumers должны учитывать этот
outcome; никогда не показывать другому owner причину/участника чужой operation.
Public statuses/errors не содержат other owner ID, account key, operation ID или phase.
Privileged coordinator queries нельзя экспортировать в пользовательский API.

**Privacy / retention / keys.** Hash — псевдоним, **не anonymization**: известный Google
ID можно проверить словарём. Новый HMAC secret/keyring не вводился. SHA-256 purpose/domain
фиксирован; смена AES key version не создаёт новую coordinator namespace. Нельзя
самовольно менять derivation, salt, чистить таблицу или восстанавливать старую DB:
это удалит safety fence/ABA barrier. Backup/migration обязаны переносить coordinator
state и monotonic allocator; live restore требует отдельной quiescence/recovery review.

После explicit integration-data deletion owner/account и credential-publication rows
удаляются по GC2/cascade, а global fence остаётся без raw account/owner identifiers.
Он нужен для уже отправленного запроса и ABA. Tokens/credential ciphertext не хранятся
в coordinator и не оставляются для retry; event descriptions отсутствуют. Blocking и
clear-barrier metadata не имеют TTL: это bounded single row, не неограниченная история.
Retention/deletion policy для pseudonymous safety metadata — обязательный privacy gate
перед live activation; не утверждать, что эти hashes не являются персональными данными.

**Operational resolution после dispatch.** В этом коде **нет force-clear** даже для
HTTP 200, нет operator boolean «считать завершённым» и нет фиксированного safe wait.
Нужно остановить всех старых dispatch holders и исследовать provider outcome. Если
out-of-band подтверждение settlement недоступно, тот же grant остаётся recovery_required.
Google Account UI/manual revoke сам по себе не доказывает, что старый network request
не завершится позже. Восстановление этого grant потребует отдельно reviewed provider
settlement mechanism; оно не выдумывается в GC3b2r.

Практический альтернативный путь — отдельная owner-authorized migration на подтверждённо
независимый Google project + isolated coordinator DB/deployment, где старый project
revoke не затрагивает новый grant; с переносом core/source данных, сохранением старых
fences и выводом старых writers из эксплуатации. Это отдельная staging/release task,
не runtime reset и не действие данного этапа. Без такого решения blocked только этот
Google account в данном coordinator domain; calendar/tours/tips/core и другие accounts
работают. При unacceptable operational cost remote mode нельзя включать live; local-only
purge остаётся доступным. Provider-level validity вне deployment/external clients не
гарантируется, invalid grants требуют reauthorization как прежде.

**Verification (2026-11-05):**

```sh
.venv/bin/python -m pytest -q tests/test_google_calendar_revocation.py tests/test_google_calendar_storage.py tests/test_google_calendar_oauth_state.py tests/test_google_calendar_security_foundation.py tests/test_google_calendar_oauth_provider.py tests/test_google_calendar_connection_service.py
```

**290 passed in 5.01s**: 32 новых revocation cases и 258 existing Google cases.
Один final `.venv/bin/python -m pytest -q` — **2200 passed, 1 skipped, 1454 warnings in
82.37s**, exit 0. Перед full run loopback probe получила sandbox PermissionError;
полный suite выполнен один раз с разрешёнными local test sockets. Provider calls —
только fake transport, fake clocks/ephemeral keys/temp DB; ни Google accounts, ни live DB
не затрагивались. `git diff --check` — PASS. Остальные local changes сохранены.

На момент закрытия GC3b2r GC3c мог начинать **код** отдельно с owner/auth checks и recovery_required contract,
не добавляя force-clear или обход fence. Live activation остаётся закрытой до isolated
staging automated/owner validation, project/client inventory, retention policy и
операционного принятия conservative recovery policy. Overall GC3 не complete; HTTP,
frontend/runtime/workers, live provisioning, commit/push/deploy не выполнялись.

**Verification (GC3b2, 2026-11-05):**

```sh
.venv/bin/python -m pytest -q tests/test_google_calendar_oauth_provider.py tests/test_google_calendar_connection_service.py tests/test_google_calendar_storage.py tests/test_google_calendar_security_foundation.py tests/test_google_calendar_oauth_state.py
```

Результат: **258 passed in 4.01s**, exit 0. `git diff --check` — PASS; local roadmap links
и static fixed-endpoint/no-logging contracts проверены. Все provider запросы fake, synthetic credentials,
ephemeral keys, temp DB и fake clocks; реальные Google accounts/endpoints не вызывались
тестами. Изменений shared schema/query/runtime нет; full backend suite не повторялся.
Независимые локальные изменения других задач сохранены.

Исторический срез GC3b2/GC3b2r (до GC3c): local coordination завершена; до live activation остаются provisioning/separation/key backup/rotation readiness и
подтверждение Google client/redirect/scopes на isolated staging в отдельной release
задаче. HTTP routes, callback HTML/log hygiene, authenticated management/session hooks,
explicit integration-data deletion API, frontend/runtime/workers не реализованы.
Overall GC3 **не complete**. Commit/push/deploy и staging/production mutations не выполнялись.

#### GC3c — принятый MVP-контракт отключения (owner decision, 2026-11-05)

- «Отключить» удаляет локальные credentials и drafts, останавливает синхронизацию
  и сохраняет созданные туры; generation/attempt invalidation и защита от stale writes сохраняются.
- Повторное подключение выполняется новым OAuth и разрешено только при отсутствии
  блокирующего существующего fence. Новый OAuth не является recovery или обходом fence.
- Отзыв разрешений выполняется пользователем отдельно в Google Account; это действие
  само по себе не снимает локальный fence и не доказывает завершение старого network request.
- Remote revoke не доступен через пользовательский API до реализации recovery:
  не экспонировать `revoke=True` и не вызывать его автоматически при обычном disconnect.
- Все существующие fences сохраняются без очистки, force-clear и обхода; правила
  GC3b2r и publication barriers остаются в силе.

Это решение заменяет прежнее продуктовое требование пытаться вызвать remote revoke
при обычном disconnect. Контракт: `docs/mini_app/API_CONTRACT_v1.md`, раздел
«Google Calendar — GC3c: MVP disconnect policy». Решение фиксирует продуктовую политику,
не объявляет GC3c реализованным и не разрешает live activation/deploy.

**Локальная реализация GC3c — 2026-11-06 (по переданному владельцем итогу).**
Реализованы session-bound OAuth, статус готовности, чтение и выбор календарей,
локальный disconnect. Remote revoke не доступен через пользовательский API;
существующие fences и publication barriers сохранены. Чтение календарей следует
[CalendarList API](https://developers.google.com/workspace/calendar/api/v3/reference/calendarList/list).

Изменённые файлы реализации:
- `web_api/app.py`
- `services/google_calendar_connection_service.py`
- `services/google_calendar_oauth_client.py`
- `database/google_calendar_queries.py`
- `tests/test_google_calendar_api.py`

Переданные результаты проверок: targeted — **340 passed**; полная регрессия —
**2241 passed, 1 failed, 1 skipped**; `git diff --check` — **PASS**.
Единственный failure — тест Guide Operator вне изменённых файлов: по переданному
описанию запрещённая подстрока `999` встретилась внутри случайного UUID.
На момент фиксации GC3c эта причина требовала проверки; в последующем итоге GC4
владелец сообщил отдельный успешный повтор (**1 passed**) без изменения assertions.
Failure не воспроизвёлся; исходная причина этим не доказана. Исторический GC3c run
остаётся с failure; последующий полный backend run приведён в разделе GC4.

На момент GC3c recovery, frontend и workers не были реализованы; последующая локальная
реализация frontend отражена в GC4 ниже. Live OAuth и логи reverse proxy требуют
отдельной проверки перед активацией. Isolated staging/owner validation и остальные
release gates сохраняются; локальная реализация не является live PASS.
Окружения не менялись; commit/push/deploy не выполнялись по переданному итогу.
GC4, recovery и deployment этим закрытием не активируются; overall GC3 не объявляется complete.


### GC4 — Mini App connection flow

- Scope: профиль, статусы подключения, явный выбор календарей, disconnect confirmation.
- Exclusions: event preview/conversion, изменение Telegram UX.
- Prerequisites: GC3 и typed sanitized DTO.
- Acceptance: понятные loading/error/reauth states, возврат OAuth в WebView/browser,
  ни один календарь не выбран молча; disconnect показывает последствия для drafts.
- Verification: UI/client checks и staging connection flow на isolated test accounts.

**Локальная реализация GC4 — 2026-11-06 (по переданному владельцем итогу).**
Реализованы OAuth initiation/return, effective readiness, явный выбор календарей
и подтверждение локального disconnect. Remote revoke недоступен; существующие
fences и publication barriers сохранены. UI-флаг по умолчанию выключен.

Изменены согласованные шесть файлов реализации:
- `miniapp/src/api/httpClient.ts` — HTTP client и mocks;
- `miniapp/src/features/settings/GoogleCalendarConnection.tsx` — connection UI;
- `miniapp/src/features/settings/SettingsOverlay.tsx`;
- `miniapp/tests/googleCalendarConnection.test.tsx`;
- `web_api/app.py` — HTML callback;
- `tests/test_google_calendar_api.py`.

Переданные результаты проверок:
- Frontend — **417 passed**, build — **PASS**.
- Google backend — **328 passed**.
- Полный backend — **2268 passed, 1 skipped**.
- Прежний тест Guide Operator UUID/999 отдельно — **1 passed**, без изменения assertions.
- `git diff --check` — **PASS**; mock-flow проверен в браузере.

Это зафиксированные результаты реализации, а не новый запуск тестов или live-аудит
при данной docs-правке. Остаются isolated staging OAuth, реальные устройства/
Telegram WebView и проверка логов reverse proxy; live readiness не объявляется.
Флаги и окружения не менялись; commit/push/deploy не выполнялись по переданному итогу.
Recovery и workers не реализованы. GC5 и deployment не активированы; остальные
release gates и ограничения GC3b2r сохраняются.

### GC5 — ручная загрузка событий

- Scope: явный load выбранных calendars, окно, pagination, recurrence exceptions,
  all-day/timezone, source deletion markers и повторяемое сохранение candidates.
- Exclusions: background scheduling, confirmation, writes в Google.
- Prerequisites: GC4, R2 и уточнение границ окна, provider semantics/identity из GC1.
- Acceptance: occurrence dates определяют выбор; старое createdAt не исключает будущее
  событие; повторы не дублируются; failed page не маркирует source deleted.
- Verification: deterministic fixtures для boundaries/ongoing/leap day/timezones,
  recurring moved occurrence, pagination/error/reload; staging manual loading evidence.

#### GC5 — local manual-load API (2026-11-06)

Owner approved P2 and seven files: provider client, connection service, Google queries,
API registrar, new tests/test_google_calendar_loading.py, API contract, this roadmap.
Schema, frontend, real databases, flags and environments are unchanged in this scope.

- Authenticated POST /app/v1/google-calendar/accounts/{account}/load accepts only the
  current positive integer generation; owner comes exclusively from a real Mini App
  session. Only server-selected calendars are loaded. This backend scope adds no
  Mini App load button or preview. Exact HTTP/DTO contract: API_CONTRACT_v1.md, GC5.
- P2 window is [00:00 today, 00:00 +12 calendar months) in Asia/Tashkent; February 29
  clamps to February 28 next year. Inclusion is by occurrence overlap, not creation
  timestamp. Ongoing intervals stay complete. All-day ends are exclusive; timed
  values use the business timezone. Unrepresentable timed spans/precision require
  manual correction before any future conversion.
- Fixed read-only encoded calendar events endpoint, singleEvents/showDeleted=true,
  response timezone Asia/Tashkent. Query padding +/-2 days covers floating all-day
  dates; local filtering uses the exact unpadded window. No sync tokens. Bounds:
  250 items/page, 100 pages/calendar, existing 64 KiB response limit and timeouts.
- Complete calendar scans normalize before commit. Repeated page tokens, malformed
  data, conflicting duplicate occurrences and exceeded limits fail closed. Publication
  is atomic per calendar; other calendars can succeed with safe partial outcomes.
- Generation advances on a new load, every explicit selection save, and selected
  calendars disappearing from calendar listing. This rejects selection ABA and stale
  scans/refreshes without purging credentials, drafts or rates. Candidate generation
  follows the guard without rewriting content. Every commit rechecks selection,
  generation, ciphertext and grant-publication evidence. No provider IO under locks.
- Canonical recurring identity survives moves. New source snapshots/revisions retain
  the previous complete draft and explicit rate for GC6 review. New candidates have
  unknown rate and reserved/unpaid defaults. Ignore, source-removed, linked and
  tour-deleted identities never return automatically.
- Only explicit returned cancellation markers hide unconfirmed candidates. Minimal
  id-only markers resolve retained aliases; parent cancellation retains a barrier for
  future children. Linked tours/links/confirmation evidence stay unchanged, while
  source revision records a cancelled marker. Absence, failed/empty scans and deselection
  never mean deletion. Google markers can disappear: GC5 does not claim full historical
  deletion coverage without later GC10 synchronization.
- SQL remains in queries; candidates change no core/domain tables. Remote revoke,
  recovery and bypassing existing fences remain unavailable.

Primary sources checked 2026-11-06:
[events.list](https://developers.google.com/workspace/calendar/api/v3/reference/events/list),
[event resource](https://developers.google.com/workspace/calendar/api/v3/reference/events),
[recurrence](https://developers.google.com/workspace/calendar/api/guides/recurringevents).

Verification (current working tree, 2026-11-06):

- Google targeted suite: **382 passed, 44 warnings in 8.20s** (54 new GC5 cases).
- Full backend: **2323 passed, 1 skipped, 1504 warnings in 103.06s**.
- Full Mini App frontend: **417 passed**; TypeScript/Vite production build **PASS**.
- Syntax/layer-boundary checks and `git diff --check`: **PASS**.
- All Google IO uses fake transports, isolated test databases and controlled clocks.
  Loopback probe was denied in the sandbox; final suites used approved local sockets.
  No real Google account, real database, environment, flag, Git mutation or deploy.

Live gates remain open: isolated
staging provider pagination/recurrence/cancellations, OAuth/session/WebView/proxy logs,
owner validation. No GC6, recovery, workers, Google writes, commit/push/deploy activation;
overall GC3/GC4 live readiness is not declared.

### GC6 — preview и редактирование

- Scope: отдельный список/карточка кандидатов, source label, form prefill, draft overrides,
  ignore, unknown income, visible status/payment и review дат/ставки/итога.
- Exclusions: создание тура, новые occupancy/finance rules, AI extraction.
- Prerequisites: GC5 и одобренные R1/R3/R4.
- Acceptance: правки сохраняются при reload/source revision; candidates не выглядят
  подтверждёнными турами; неподдерживаемый interval требует исправления.
- Verification: UI/service tests, unknown против explicit zero, total против daily,
  ignored resync; invariance occupancy/reports/reminders согласно R1.

#### GC6 — local Mini App drafts and manual load (2026-11-07)

Owner explicitly approved ten files: Google queries, connection service, API registrar,
new backend candidate tests; HTTP client/mocks, connection UI, candidate panel/editor,
existing frontend Google tests; API contract and this roadmap. No migration required.

- Added the explicit Mini App manual-load button using GC5 with saved selection and
  current generation. Unsaved calendar selection cannot be loaded. P2 is unchanged.
- Added session-owned paginated candidate list/detail, guarded full-draft replacement,
  and durable ignore. Generation/readiness/fence/publication checks and opaque version
  comparison occur inside each mutation transaction. Stale edits never restore drafts.
- Separate list/detail labels identify Google Calendar drafts, not tours. Russian
  loading/empty/result/error/stale/invalid/retry states, source-change comparison,
  read-only cancellation notice and ignore confirmation are present. No create action.
- Full ongoing/multi-day dates stay editable. Invalid dates/clock intervals cannot be
  saved as corrected; unsupported source mappings require explicit interval review.
  Daily rate is null or an exact decimal string, including explicit zero; server
  estimates the saved inclusive-date total. Reserved/unpaid defaults stay visible.
- Existing complete drafts/rates survive source reload. Reviewed source/interval
  revisions live in existing candidate JSON; source changes are never silently applied.
  Legacy missing review baselines are shown explicitly. Ignore survives repeated loads.
- DTOs omit raw identities, credentials, attendees/creator and arbitrary provider data.
  Summary omits notes; detail exposes only necessary draft/source comparison fields.
  Client uses authenticated shared HTTP machinery, default-off flags and separate
  realistic mocks; no hidden HTTP-to-mock fallback or source HTML execution.
- Core tour/calendar/financial/reminder data remains unchanged by reads, saves, ignores
  or loading. No conversion, confirmation, recovery, workers, Google writes or release.

Detailed HTTP/DTO semantics and supported input limits: API_CONTRACT_v1.md, GC6.
Verification on the current working tree (2026-11-07):

- Google backend targeted checks: **419 passed, 45 warnings** (37 GC6 candidate cases).
- Full backend: **2360 passed, 1 skipped, 1505 warnings in 124.06s**.
- Final full frontend: **431 passed** (43 Google flow/client cases); build **PASS**.
- Initial frontend run had a Reports test timing failure while tour summary was still
  loading; the untouched Reports test file passed independently (**34 passed**), and
  final full runs passed. No unrelated assertion or implementation was changed.
- Syntax/layer-boundary checks and `git diff --check`: **PASS**.
- Browser inspection used an isolated local mock preview, without activating flags:
  explicit selection/load, prefilled full dates/defaults, rate zero save, source revision
  retaining edits, ignore confirmation and repeated-load suppression were verified.
  Screenshot evidence: `/tmp/gc6-preview/draft-zero.png` (synthetic mock data only).
- Provider IO is fake; DBs are isolated test files. The loopback probe was sandbox
  denied, so HTTP regression checks used approved local sockets. No real Google
  account, environment, flag, live DB, commit/push/deploy action.

Isolated staging and real device
browser/Telegram WebView/provider/OAuth/proxy-log gates remain open. Local checks do
not establish overall GC3/GC4/GC6 live readiness; subsequent GC7 work is recorded below.

### GC7 — single-tour confirmation

- Scope: atomic tour/group creation + source link через существующий write service.
- Exclusions: batch и применение source changes к уже созданному туру.
- Prerequisites: GC6, согласованная ставка/defaults, audit conflict mapping.
- Acceptance: явный review, существующие validation/conflicts, logical multi-day link,
  повтор и concurrent submit не создают второй тур; ошибки сохраняют draft.
- Verification: service/API isolation, duplicate/new-key/replay/race/rollback tests,
  multi-day и conflict cases; staging bot/Mini App parity созданного обычного тура.

**GC7 реализован локально — 2026-11-07.** Владелец согласовал scope из 11 файлов:
`database/queries.py`, `services/tour_service.py`, `database/google_calendar_queries.py`,
`services/google_calendar_connection_service.py`, `web_api/app.py`,
`miniapp/src/api/httpClient.ts`, `miniapp/src/features/settings/GoogleCalendarCandidates.tsx`,
`tests/test_google_calendar_candidates.py`, `miniapp/tests/googleCalendarConnection.test.tsx`,
`docs/mini_app/API_CONTRACT_v1.md`, этот roadmap.

Добавлены session-owner-bound single-confirm API, Russian review/confirmation UI,
узкие caller-connection options существующего tour write/conflict пути, atomic
tour/group + source link + minimal receipt, exact-version guards и transactional
deletion tombstones в обоих personal-tour delete query paths. Identical replay
возвращает исходный результат даже после удаления/отключения без восстановления тура;
conflicting key reuse, new-key duplicate и stale/ignored/removed source fail closed.
Source updates не переписывают созданный тур; retained receipt не содержит descriptions.

Фактические Mini App правила сохранены: day off/time overlap блокируют, разные
интервалы в один день требуют явного предупреждения. Acknowledgement привязан
к текущему authoritative calendar snapshot, включая изменившуюся metadata;
старый token не разрешает создание после изменения или исчезновения предупреждения.
Backend checks/write/link выполняются в одной caller-owned transaction.

Проверки текущего local working tree:
- Targeted backend — **194 passed** (Google candidates/API/loading/storage + tour service).
- Полный backend — **2378 passed, 1 skipped**, 1505 warnings, 107.03s.
- Frontend — **437 passed**; targeted Google frontend — **49 passed**.
- TypeScript/Vite build и `git diff --check` — **PASS**.

Первый targeted запуск был ограничен sandbox loopback sockets; повтор с разрешёнными
локальными sockets прошёл. Тесты используют temp DB/fake provider, не live Google.
Браузерный synthetic mock flow проверен до review с полными датами, daily rate,
итогом и статусом/оплатой. Перед финальным success-click браузерный контроль стал
недоступен; success/warning/retry проверены frontend-тестами, rendered success не заявляется.
После успеха кнопка «Открыть обновлённый календарь» перезагружает приложение;
автоматическое переключение месяца не добавлено. Synthetic Google mock не переносит
созданный entry в отдельное mock-хранилище календаря при reload; реальная backend
запись читается обычным календарём через существующие query/service пути.

Isolated staging, реальные OAuth/provider/device/WebView/proxy-log проверки и
bot/Mini App parity созданного тура остаются открытыми. P2, default-off flags,
local-only disconnect, fences и publication barriers сохранены. GC8, recovery,
background workers и deployment не активированы; live data/окружения не менялись,
commit/push/deploy не выполнялись.

### GC8 — batch confirmation

- Scope: явный выбор нескольких готовых drafts, per-item review/results и retry.
- Exclusions: silent all-import, обход required fields, новая bulk finance model.
- Prerequisites: GC7 и одобренный R6 по частичному успеху.
- Acceptance: каждый элемент использует GC7, конфликты между элементами проверяются
  на актуальном календаре; успешные элементы не повторяются при retry.
- Verification: mixed valid/invalid/conflicting/foreign items, interruption/retry,
  concurrent single+batch, UI показывает точные результаты каждого элемента.

**GC8 реализован локально — 2026-11-07.** Owner approved exactly eight files:
`services/google_calendar_connection_service.py`, `web_api/app.py`,
`miniapp/src/api/httpClient.ts`,
`miniapp/src/features/settings/GoogleCalendarCandidates.tsx`,
`tests/test_google_calendar_candidates.py`,
`miniapp/tests/googleCalendarConnection.test.tsx`,
`docs/mini_app/API_CONTRACT_v1.md`, this roadmap.

Batch API accepts 1–20 explicit items, validates all request shapes and duplicate
candidate IDs/request keys before any conversion, then delegates sequentially to GC7
with one transaction per item. Earlier commits remain successful and affect subsequent
conflict reads. Sanitized per-item results distinguish stale, invalid, blocked,
warning, review-required, readiness errors and unknown outcomes. No alternative tour
creation, source linking or deletion hook was added.

Mini App selection requires saved eligible drafts; review shows each item's dates/time,
explicit daily rate, estimated total, status/payment and eligibility. A separate click
submits only the reviewed selection. Item-specific warnings require explicit ack and
another submit. Exact requests are retained in tab sessionStorage before dispatch;
ambiguous responses/remounts retry identical keys/bodies, while known successes remain
successful and are omitted from unresolved retry. Changed revisions/conflicts require
fresh review. Browser-tab closure/storage erasure loses the local retry envelope, but
GC7 durable links/tombstones still prevent duplicate creation. Interrupted HTTP work
may continue server-side; no batch-wide cancellation/rollback is claimed.

Browser verification: local synthetic two-item selection → review (zero/positive rate,
full dates, defaults) → two individual success results was observed. This is mock-only;
the Google mock does not populate the independent calendar mock store. Real calendar,
financial, bot/Mini App parity, OAuth/provider, isolated staging, Telegram device/WebView
and proxy-log validation remain open. No activation, release or live readiness claimed.

**GC8 verification — 2026-11-08:** candidate backend 76 passed; broader Google
backend targeted run 233 passed (before the final four candidate cases); full backend
2490 passed, 1 skipped. Google frontend 60 passed; full frontend with one worker
448 passed. Default parallel frontend runs produced 447 passed / 1 failed in existing
`reports.test.tsx` (tour-summary assertion before loading completes); that report file
passes alone. No unrelated reports changes made. Frontend build and whitespace check
passed. Backend tests cover mixed outcomes, all-input prevalidation, earlier-item
conflicts, exact retries, interruption/response loss, concurrent single/batch and
batch/batch, disconnect/source races, per-item write rollback and deleted-source replay.
Frontend tests cover selection/review, multiple results, item warning ack, partial
success, exact unknown retry after remount and response validation. These are local
checks, not staging/device/live readiness evidence.

### GC9 — изменения источника

- Scope: revision diff, явное применение выбранных изменений, source removed,
  ignored/deleted-tour tombstones и reconnect/resync behavior.
- Exclusions: auto-overwrite/delete confirmed tour, restore deleted tour, Google writes.
- Prerequisites: GC8, R4 и существующая update-service validation.
- Acceptance: user edits не теряются; stale review требует обновления; source deletion
  сохраняет tour; повторное применение идемпотентно, ownership сохранён.
- Verification: changed draft/changed tour/concurrent local edit, deleted source/tour,
  ignored changed source, reconnect/full reload; staging review сценарии.

#### GC9a — source-change review backend foundation (local, 2026-11-08)

Implemented in five files: `database/db.py`, `database/google_calendar_queries.py`,
`services/google_calendar_connection_service.py`,
`tests/test_google_calendar_source_review.py`, this roadmap. No HTTP/frontend wiring,
explicit apply, recovery, workers, Google writes, environment activation or release.

Reused GC5 occurrence identity, full-calendar publication transaction and source
removal markers; GC6 candidate overrides/explicit source-review acknowledgement;
GC7 confirmation/link/receipt and deletion suppression; GC8 sequential confirmation.
Existing tour update validation remains unchanged: it guards personal ownership and
operator-managed tours, checks date/time order and updates logical groups. It is not
an atomic source-review apply primitive and is **not** called by GC9a.
There is currently no explicit reimport path; ordinary loading never clears ignored,
source-removed or deleted-tour dispositions. GC9a does not introduce one.

The new additive `google_calendar_source_reviews` table separates normalized provider
**baseline** and **current** snapshots from editable candidates and normal tours.
Initial candidate load records the source baseline. Subsequent loads update current
source only; candidate edits/rate remain intact. GC6's explicit `reviewSource` accepts
the current provider baseline without adopting source fields into the draft. GC7
confirmation atomically retains the exact provider baseline before removing the
candidate; it never mistakes the locally edited draft/tour for provider history.
Later linked-source refresh/removal updates review evidence only, leaving tour status,
payment, income, notes, dates and reminders under existing personal-tour semantics.
Linked baselines cannot be accepted through the GC9a primitive; reviewed tour apply is
reserved for GC9b. Existing confirmation revision/receipt format is unchanged.

`source_change_review(owner, account, candidate_id, generation)` is a read-only
service method (no HTTP route). It reuses effective credential readiness, generation,
fence/publication and default-off guards. The owner-scoped model includes opaque ID,
generation, source state/removal flag, baseline/current/confirmation revisions,
`baselineKnown`, sanitized baseline/current source, per-field before/after `changes`,
separate local candidate/rate or owner-scoped local tour values/group link, and an
opaque evidence `version`. Version binds these snapshots, candidate edits, local tour
values and generation; future apply must re-read it and authoritative conflicts in
its own transaction. GC9a does not consume it as an apply authorization token.
Raw event/occurrence/account identifiers, receipts, credentials, attendees and creator
payloads are not returned. Known snapshots compare exact original temporal bounds as
well as normalized values, so unsupported intervals/precision are not silently erased.
An etag/metadata-only revision can change with no allowed-field differences.

Future source-apply allowlist is exactly `title`, `city`, `notes`, `startDate`,
`endDate`, `startTime`, `endTime`. Financial/payment/status fields, company/source,
owner/group identity and Guide Operator metadata are excluded. The read model reports
whether the retained group consists of existing personal tours; no assignment or tour
mutation is implemented.

Historical linked imports without a retained baseline report `baselineKnown=false`,
`baseline=null`, `changes=null`, with retained confirmation revision if available.
They may expose a newly loaded current source, but do not invent historical values
from a tour or treat an identical later refresh as baseline acceptance. Legacy
candidates can recover a baseline only when the actual previously reviewed provider
snapshot still exists at that exact revision; otherwise the same unknown state is
explicit. Unknown baselines require a future explicit decision before apply.

Removal purges unconfirmed candidate/review content and prevents confirmation;
linked-source cancellation retains the connected user's baseline and tour, with a
minimal current cancellation marker. Ignore and imported-tour deletion purge review
content while retaining existing suppression/link/receipt. Local disconnect purges
all new source-review content along with credentials/drafts; minimal dedup records
survive. Reconnect can obtain a fresh current snapshot, but an erased baseline remains
unknown. Integration-data erasure cascades the new table. No description content is
added to durable source identities or confirmation receipts. Provider IO/normalization
stays outside SQLite write locks; all evidence writes share the existing publication,
candidate-review or confirmation transaction and roll back with it.

Remaining GC9 work: bounded list/discovery and authenticated review HTTP contract;
explicit handling of unknown baselines; selected-field apply with same-transaction
local-tour/revision/conflict checks, idempotency and baseline acceptance; review UI and
staging/device/provider validation. Recommended bounded GC9b: backend-only explicit
single linked-source apply using the existing tour validation boundary and a narrow
connection-aware update primitive, with field allowlist, revision/local-edit/conflict
review and deterministic rollback/replay tests. Split HTTP/UI into later bounded work;
do not bypass unknown baseline decisions or add automatic reimport/update.

**GC9a verification — 2026-11-08:** new review tests 21 passed within focused
GC9a/GC5–GC8 regression: **258 passed**, 45 existing aiohttp warnings. The initial
sandboxed focused run had 257 passed / 1 loopback-bind permission failure; rerunning
with permission for the local HTTP test server passed all 258. One full backend run,
required by the additive shared schema change: **2511 passed, 1 skipped**, 1505
existing aiohttp/deprecation warnings (128.00s). `git diff --check`: PASS.
Tests use isolated databases and synthetic provider snapshots/transports and cover
candidate overrides, accurate source baseline/current differences, linked tour/source
deletion isolation, repeat publication, moved recurrence identity, suppression,
unknown legacy baselines, owner/generation/default-off guards, disconnect/reconnect,
local-tour evidence changes and rollback at refresh/review/confirmation/purge
boundaries. No live migration/account/provider calls or environment changes.

GC8's historical parallel `reports.test.tsx` failure (passes separately/one worker)
remains recorded above. Frontend is unchanged and is not retested in GC9a. Isolated
staging → automated checks + owner functional validation → commit/push → verified
revision production deployment → smoke remains a separately authorized release
sequence. GC9a is local implementation/isolated verification, not live readiness.

#### GC9b0 — transaction-composable tour updates (local, 2026-11-19)

Owner-approved prerequisite, exactly four files: `database/queries.py`,
`services/tour_service.py`, `tests/test_tour_service.py`, this roadmap.
GC9b source apply/commands and overall GC9 are **not** implemented/completed.

`update_tour_entry`, SQL `update_tour_extended` and
`update_tour_extended_by_group` now accept keyword-only `conn`. With a caller-owned
connection a write requires an active transaction; ownership lookup, UPDATE, group
result reads and operator metadata reads use that connection. These paths never open,
close, commit or roll back the caller connection, including validation/projection
errors. Caller controls commit/rollback; exceptions propagate. Without `conn`, the
existing service read/update/result sequence and SQL `run_write_with_retry` ownership
are retained; this does not make legacy service calls atomically multi-step.

`check_entry_conflicts(..., conn=...)` now resolves the excluded entry/group and
reads all candidate conflicts, group rows and operator assignment metadata in that
same snapshot. It observes uncommitted edits/metadata and excludes the complete
owner-scoped group even when its identity was just changed or its excluded row is
not canonical. Personal owner predicates, service operator rejection and existing
SQLite operator-write triggers remain active. Projection validation failures leave
the caller's connection/transaction available for explicit rollback. No conflict
classification or warning acknowledgement behavior is changed: day off/time overlap
blocks, non-overlapping same-date times warn; update alone does not acknowledge or
orchestrate these checks for a caller.

Nullable fields use separate keyword-only `clear_fields` (collection of SQL field
names), supported by the same service/SQL update paths. Supported fields are exactly
`note`, `start_time`, `end_time`; time clearing requires **both** names. Explicit
clearing writes SQL NULL. Unknown fields, a single cleared clock, or a non-NULL value
supplied for a cleared field are rejected before writing. In the service, existing
note whitespace normalization occurs first, so `draft.note=''`/whitespace together
with `clear_fields=('note',)` explicitly clears the note. To clear clocks supply
`draft.start_time=None`, `draft.end_time=None` and both time names in `clear_fields`.
Ordinary `None` still omits a SQL field: legacy empty/whitespace notes and both-null
times in an ordinary update retain stored values. There is no global reinterpretation
of None, payload/API change or automatic opt-in by existing callers. Other nullable
columns (including financial values and day locations) are not clearable through this
new option. Existing paired-time/date-order validation, text normalization and
single-span/multi-row group update semantics are preserved.

Tests cover legacy retry/None behavior, caller commit and rollback, injected failure
after a group write, no second connection/retry wrapper, uncommitted group/range and
operator metadata visibility, nullable clear/validation cases, multi-row groups,
foreign-owner/exclusion rejection, operator service/DB protection, malformed projection
errors and existing warning/block/validation behavior. No frontend tests are needed or
run; GC8's previously recorded parallel reports-test limitation remains unchanged.

**GC9b0 verification — 2026-11-19 (current shared working tree):**
- Final `tests/test_tour_service.py`: **49 passed** (37 new prerequisite cases).
- Focused tour/Mini App API/operator/GC7–GC9a regression: **339 passed**, 538
  aiohttp warnings; this run preceded the final two additional tour cases, which
  passed in the final 49-case tour run and are included in the full run below.
- One full backend run after the final implementation: **2876 passed, 1 skipped**,
  2312 aiohttp/deprecation warnings, 120.63s.
- `git diff --check`: **PASS**. Frontend unchanged and not retested.
The initial restricted API run was blocked by sandbox loopback bind permission
(174 failed / 165 passed); rerunning with local test-server permission passed all
339 focused cases. All tests used isolated temp databases and fake provider/service
transports; no live data, provider requests or environment changes were performed.
The transaction prerequisite is locally verified for GC9b1; neither GC9b apply nor
live readiness is declared complete.

GC9b1 remains a separate bounded task: explicit single linked-source apply with exact
review/local-state/linkage/generation evidence, selected-field baselines, same-transaction
conflict recheck and explicit warning acknowledgement, durable input/result replay and
rollback tests. It must compose the shared update primitive inside its own transaction,
handle unsupported intervals/unknown baselines explicitly and preserve financial and
unselected fields. No Google source apply, durable command, HTTP route, UI, provider IO,
runtime/environment changes, Git mutations or deployment were added in GC9b0.
Isolated staging/device/live gates remain open; these local primitives are not live
readiness evidence. Stop after this prerequisite; GC9b1 is not started.

#### GC9b1 — explicit single-source apply (local, 2026-11-19)

Five files: `database/db.py`, `database/google_calendar_queries.py`,
`services/google_calendar_connection_service.py`,
`tests/test_google_calendar_source_apply.py`, this roadmap. GC9 overall remains open.

Backend-only `apply_source_changes(owner, account, source_id, data)` requires exactly
`generation`, `version` (GC9a review evidence), `commandKey` (canonical UUIDv4),
`groups` (nonempty, unique explicit selection), `conflictToken` (null or returned hash).
Owner is trusted caller identity, not a body field. Allowed groups: `title`, `city`,
`notes`, `schedule`. Schedule selects all four dates/times together, plus source interval,
all-day/timezone/correction metadata in the baseline. Forbidden/unknown groups and
empty selection fail validation without writes. Group ordering is semantically ignored.

One BEGIN IMMEDIATE handles receipt lookup/input hash comparison, credential/generation/
fence readiness, exact source/baseline/local-tour/link review, validation, authoritative
conflicts (excluding the owned group), GC9b0 update, partial baseline advancement and
receipt insertion. No network IO or hidden transactions. Faults roll back tour,
baseline and receipt together. GC9a review now accepts the caller connection; company
is included in local review evidence so concurrent changes invalidate review too.

Commands reject foreign/stale evidence, removed/suppressed sources, missing/deleted
or protected tours. Unknown baseline and legacy multi-row groups return
`review_required`; this bounded implementation supports normal GC7 single-span groups,
including multi-day spans, rather than flattening distinct legacy rows. Unsupported
provider intervals return `correction_required`; no source correction editor is added.
Noncanonical unselected local text/company returns review-required rather than being
silently normalized/changed. Income/payment/status/tips and unselected local fields
remain unchanged. Empty note and all-day schedule explicitly use GC9b0 clear_fields.

Outcomes: `applied` with entry/group IDs; `blocked` with date/reason; `conflict` with
date/token; `review_required`; `correction_required`. Same-date warning needs explicit
resubmission with its exact snapshot token; changed conflicts require new review.
Source review alone is never a conflict acknowledgement. Paired clock/date validation
and normal normalization/update logic are reused, not duplicated.

Only selected source-field baseline values advance. Unselected before/after differences
remain visible. While baseline is composite its revision is `fields-v1:<hash>`; after
all baseline values match current source it becomes the exact current source revision.
Confirmation revision/GC7 receipt stay immutable. Explicit nonempty no-op selection is
recorded as `applied` (accepts only selected baseline fields, no implied all-field consent).

New `google_calendar_apply_commands` stores owner/key, semantic input SHA256 and minimal
result JSON, never descriptions or credentials. Successful identical replay precedes
readiness/stale checks and returns the original result without applying again, including
after source/local changes, deletion or disconnect. This does not assert the tour still
exists. Conflicting key reuse fails closed. Failed/blocked/warning/review outcomes have
no receipt, so corrected acknowledgement can be resubmitted. Concurrent different
commands with the same old evidence cannot both apply; identical commands replay.
Receipts are retained independently of source-content cleanup. No restoration/relinking
or Google writes, batch apply, HTTP routes or UI are added.

Verification, 2026-11-19: focused apply/review/tour/GC7–GC8 tests **168 passed**
(including **22 new apply cases**), 1 aiohttp warning. One full backend run after
implementation: **2898 passed, 1 skipped**, 2312 aiohttp/deprecation warnings,
123.47s. `git diff --check`: PASS. Temp databases and synthetic snapshots/fake
transports only; no frontend tests run. The historical parallel reports-test
limitation remains unchanged. Checks cover partial baselines/finance preservation,
explicit clears, stale evidence, conflicts/changed acknowledgement, concurrent
commands/replay, write-boundary rollback, unknown/removed/deleted/protected sources,
disconnect and post-deletion read-only receipts. No live readiness is established.

Remaining bounded work: authenticated single-review/apply HTTP contract (session owner,
strict body/response handling), then separate Russian selected-group/conflict/retry UI.
Unknown-baseline recovery, legacy multi-row handling and source correction remain
explicit future decisions, not implicit fallbacks. Staging/provider/device/live gates
remain open; no commit/push/deploy or live readiness declaration.

#### GC9c — authenticated source review/apply HTTP (local, 2026-11-19)

Exactly four files: `web_api/app.py`, `tests/test_google_calendar_source_http.py`,
`docs/mini_app/API_CONTRACT_v1.md`, this roadmap. Domain/schema/ordinary API and GC7/GC8
behavior are unchanged. No frontend/client wiring, provider IO or legacy expansion.

New GET `/app/v1/google-calendar/accounts/{account}/sources/{source}/review`
requires exactly one generation query; POST same prefix plus `/apply` requires the
existing GC9b1 command body with no query parameters. Both reuse real session owner,
current allowlist and default-off flag. Owner fields/extra query/body fields are
rejected. JSON object, types, duplicate keys and 65,536-byte body boundary are strict.
Review returns the existing sanitized model, including version and explicit unknown
baseline/removal/unsupported interval/local multi-row evidence, and never applies.

Apply delegates once to GC9b1. Only `applied`/identical replay is 200. Actual warning
maps to 409 `conflict_ack_required` with date/token details; blocking conflict to 409
`calendar_conflict`; review-required to 409 `review_required`; unsupported interval to
422 `correction_required`. Foreign/stale/missing/suppressed/deleted/protected targets
and conflicting key reuse remain non-disclosing 409 `candidate_stale`. Existing
readiness/auth codes remain; unexpected/SQLite failures on the new routes produce a
fixed safe 500 `internal_error`. Validation is 400; runtime oversized reads can be
413. Exact examples/error pairs are in API_CONTRACT_v1.md.

Body commandKey/domain receipt is authoritative. Optional Idempotency-Key must occur
once and equal commandKey; no competing generic HTTP cache and no automatic mutation
retry. Replay returns original minimal data, never reapplies or asserts current tour
existence. Session/allowlist/flag checks still run before replay. Credentials, raw
provider snapshots/internal source identities/database errors are not returned.

Verification: **197 focused tests passed**, including **40 new HTTP cases**, 85
existing aiohttp warnings (8.12s). Real in-process router/session tests plus actual
loopback HTTP review/apply/oversize flow; isolated DB and fake provider snapshots.
Coverage includes auth/forgery/allowlist/disabled integration, foreign selectors,
strict JSON/types/size/query/header, review eligibility flags, stale/lifecycle,
conflict ack/block, replay/key conflict, finance/unselected-field preservation,
read-only review and unexpected error/no retry. Existing confirmation/batch and Google
API regressions pass. `git diff --check`: PASS. Full backend not repeated for this
isolated wiring; frontend unchanged, no frontend tests/build. Historical parallel
reports-test limitation is unchanged. Local test permission allowed loopback only;
no real account/provider/data/migration/environment changes or deployment.

Remaining GC9 work: bounded Russian review/selected-group/conflict/retry UI and typed
client, preserving exact command on response loss; UI list/discovery design remains
separate. Unknown-baseline recovery, unsupported interval correction and multi-row
support are not added. Staging, real OAuth/provider, Telegram device/WebView and live
functional gates remain open. GC9 overall/live readiness are not complete. No commit,
push or deploy; stop after GC9c.

#### GC9d1 — typed source review/apply client (local closure, 2026-11-21)

Exactly three files: `miniapp/src/api/httpClient.ts`,
`miniapp/tests/googleSourceClient.test.ts`, this roadmap. No UI, backend, routes,
source-apply rules, dependencies or environment files changed.

A separate `GoogleSourceClient` sits beside the existing Google connection/editor
client. HTTP methods target the verified complete prefix
`/app/v1/google-calendar/accounts/{account}/sources/{source}` with `/review?generation=...`
and `/apply`, encoding both path segments. Review models include provider baseline/
current snapshots, original temporal boundaries, typed differences, separate local
candidate/tours, opaque evidence and explicit baseline/removal/correction/group state.
Runtime validation rejects malformed or mismatched evidence/selector/generation,
unknown diff fields and malformed local snapshots; it never reconstructs version hashes.
Eligibility evidence is preserved rather than treated as client authority to apply.
Local financial numbers remain descriptive server values, not a client finance model.

The shared authenticated request-once helper accepts optional scoped response parsing
and auth-retry control. Defaults preserve existing callers. The new source client
uses its own parser and single-attempt mode (including no automatic 401 resubmission),
existing session bootstrap/Bearer auth, no-store, combined external cancellation and
30-second timeout. No Google calls or calendar-store mutation. The existing GC7/GC8
client interfaces and behavior are unchanged.

`createGoogleSourceCommand(account, review, groups, conflictToken?)` creates a frozen
snapshot with copied/frozen group selection, exact review generation/version, source
selector and a fresh UUIDv4 command key. It is serializable for a later UI to retain;
this slice does not add persistent UI retry storage. Explicit retry passes the same
snapshot unchanged. New review/selection/acknowledgement calls the builder explicitly
and creates a fresh key; apply never generates/replaces keys. Each HTTP client instance
also rejects changed attempted input under the same key before another request,
including after an unknown result. No second Idempotency-Key header/cache is added;
backend domain receipts remain authoritative across instances/reloads.

Apply returns a discriminated outcome: `applied`, `rejected` (HTTP status/code plus
validated conflict/block/review/correction details), or `unknown`. Confirmed domain
409/422 responses retain evidence and require explicit user action. Known auth,
validation, lifecycle and disabled-integration rejection remains distinct from
uncertainty. Network/abort/timeout, malformed response, invalid success/details and
server 5xx become unknown; no failed transport is interpreted as rollback or success.
503 integration_disabled is an explicit rejection, not an inferred mutation outcome.
Raw server messages are not propagated by the new outcome model. Review errors throw
safe ApiError/cancellation failures; no empty-success fallback or retry is introduced.

Fixture-driven `createGoogleSourceMockClient(reviews,outcomes,account)` supports
account/id/generation lookup, detached review copies, scripted outcomes, attempted-key
binding and successful receipt replay. Its default has no review/success fixtures.
It is a protocol test adapter, not a tour/conflict/baseline engine, and does not
populate the separate mock calendar or simulate backend lifecycle authorization.
Tests must supply realistic review/outcome fixtures; mock success is not domain/live
evidence.

Verification for this task: focused new source client (31), existing Google connection/
GC7–GC8 (60), shared HTTP client (75): **166 passed across 3 files**. TypeScript
`tsc --noEmit` plus Vite production build: **PASS**. `git diff --check`: **PASS**.
The system Node 26 binary could not start because libsimdjson.33.dylib was absent;
checks used the already installed `/opt/homebrew/opt/node@22/bin` via process-only PATH.
No Node installation, dependency or persistent environment change was made.
Focused checks are not full frontend coverage; no unrelated reports tests were run.
The historical parallel reports-test limitation remains separately recorded above.

GC9d2 remains a separately authorized bounded UI task: review/eligibility display,
explicit field-group selection, source-vs-local evidence, conflict acknowledgement,
Russian results and retry of unknown outcomes with the original persisted snapshot.
UI must obtain fresh review for stale data and never silently apply all changes or
regenerate keys after response loss. It must not treat mock protocol outcomes as live
calendar readiness. GC9 remains incomplete; staging/provider/device/live gates remain
open. No UI implementation, commit, push or deployment in GC9d1.

#### GC9d2a — bounded linked-source discovery foundation (local, 2026-11-21)

Four files: `database/google_calendar_queries.py`,
`services/google_calendar_connection_service.py`,
`tests/test_google_calendar_source_review.py`, this roadmap. No schema, routes,
frontend/client/UI, provider or environment changes.

`linked_sources(owner, account, generation, page_size=20, cursor=None)` is a trusted
owner-scoped read-only service. Generation must be a positive JSON-style integer
(not bool/string), page size an integer 1–50. It reuses effective connection,
credential, fence/publication, expiry and default-off guards. No remote calls or
baseline/receipt/tour mutation. Existing candidates, confirmation, batch, review and
apply contracts are unchanged. Summary is informational; subsequent full review and
apply must independently revalidate current evidence.

One SQL keyset page ordered by increasing source rowid fetches at most page_size+1
rows; the extra row determines nextCursor. There are no per-item service calls, no
unbounded materialization/in-memory pagination, offset pagination or total count.
SQL range/eligibility filtering and correlated title/exists checks use existing tables;
LIMIT bounds returned materialization, not a hard SQLite CPU/scan-work guarantee for
large sparse/corrupt namespaces. No index/schema tuning is claimed in this slice.

Only linked source records with an existing owner-scoped personal tour group are
included. Empty/missing targets, ignored/deleted-tour dispositions and groups containing
operator/day-off projections are excluded. Multi-row/multi-day tour groups do not
multiply source entries. Each source identity has its own entry/selector even if a
legacy data set explicitly links multiple source identities to the same group; no
source identities are merged. Listing never repairs/recreates/relinks anything.
The first row in the group's normal date/end/id order supplies a readable title,
falling back to company and then «Тур» when title/company are blank.

Result: `{generation, items, nextCursor}`. Items contain only opaque decimal `id`
(compatible with existing review lookup), local `title`, `state`, `baselineKnown`,
`hasDifferences` (boolean or null), and `sourceRemoved`. States are `changed`,
`unchanged`, `source_removed`, `baseline_unknown`, `source_unavailable`.
Known baseline/current normalized snapshots are compared using existing review-field
semantics. Metadata/etag-only revision changes may have no field differences.
Unknown baseline never means unchanged: hasDifferences is null. Removal also has null
difference assessment and does not delete the retained tour. Missing current evidence
with a known baseline is source_unavailable. No snapshot content, descriptions,
credentials, raw provider/account/occurrence IDs or coordination fields are returned.

Cursor is bounded (1–2048 characters), canonical base64url authenticated-encrypted
opaque evidence. A domain-separated key derived from the current configured keyring
key protects it; owner/account/environment are associated context. Payload binds
last selector, generation, page size, current grant epoch and credential ciphertext
fingerprint. Malformed/tampered/foreign/stale context fails closed. Same-generation
credential refresh invalidates cursors; generation changes, disconnect/reconnect and
fences remain guarded. Key rotation can invalidate cursors; restart from first page.
No new key/config/storage is introduced and cursor contents are never user-facing.

Each page reflects a fresh guarded SQLite transaction. **No snapshot-consistent
pagination is claimed**: upcoming deleted links disappear; later added links may be
seen, and summaries may change. Restart after lifecycle invalidation. Cursor does not
provide consent or apply authorization.

Verification (2026-11-21): focused discovery/review + Google storage/apply/GC7–GC8
candidate/loading regressions **234 passed**, 2 existing aiohttp warnings (10.16s).
Includes 26 new discovery cases (47 total cases in the review/discovery module).
Checks cover page boundaries/order, minimal titles, cursor tamper/context/lifecycle,
refresh/flag/fence guards, changed/unchanged/removed/unknown states, suppression/missing/
protected exclusion, logical group fanout and read-only retained state.
`git diff --check`: PASS. Shared schema/mutation behavior unchanged, so no full backend
rerun. No frontend/build/browser checks for this backend-only slice. Tests use isolated
temp DB and fake provider transports; historical frontend reports-test limitation is
unchanged. Local checks do not validate staging, provider accounts or live readiness.

#### GC9d2b1 — authenticated linked-source discovery endpoint (local, 2026-11-21)

`GET /app/v1/google-calendar/accounts/{account}/sources` delegates to GC9d2a
`linked_sources`. The route requires a durable authenticated session and current
allowlist, enforces the integration flag, and validates the generation, page size
and cursor inputs. The service checks account ownership, readiness and cursor
context. See [API contract](API_CONTRACT_v1.md#google-calendar--gc9d2b1-linked-source-discovery-http-local)
for parameters, response and error codes.

Local verification with `.venv`: 313 focused HTTP, discovery, candidate,
confirmation, loading and review/apply cases passed in the sandbox. Both loopback
HTTP cases passed when run separately with permission to bind to localhost.
`git diff --check` passed.

#### GC9d2b2 — typed linked-source discovery client and mock (local, 2026-11-21)

`GoogleSourceClient.listLinkedSources(account, generation, { pageSize?, cursor?, signal? })`
requests one page using the existing authenticated source transport. It URL-encodes the
account and supplied query values. Omitted page size uses the server default of 20.
The client accepts positive safe JavaScript integers for generation and integers 1–50
for page size. It preserves cursors and review selectors as strings. The caller chooses
whether to request the next page, and each page can reflect updated source state.

Runtime checks validate the response generation, page size, cursor and minimal item
fields. The five source states retain their baseline, comparison and removal semantics.
Recognized HTTP failures preserve their status and code in `ApiError`. Malformed
responses surface as `invalid_response`, and unrecognized 5xx responses surface as
`server_error` with the HTTP status. The transport uses the existing cancellation and
timeout behavior. Review/apply command snapshots and explicit retry behavior are unchanged.

Mock mode follows the existing mock connection's account and generation. It offers
synthetic changed, unchanged, removed and unknown-baseline sources with paginated
selectors that open matching reviews. One scripted title apply updates that fixture's
review and list summary and supports identical receipt replay. Custom fixtures can
still script other apply outcomes, including an unknown result and explicit retry.
These fixtures exercise the client protocol. The mock calendar store and live Google
Calendar are outside this simulation.

Verification with installed Node 22.23.4: **200 focused tests passed** across three
files (65 source client, 60 Google connection/GC7–GC8, 75 shared HTTP). The shared
HTTP tests emitted three React `act(...)` warnings. TypeScript `tsc --noEmit`,
Vite production build and `git diff --check` passed.

#### GC9d2c — linked-source review and explicit apply UI (local, 2026-11-21)

In Google Calendar settings, «Изменения в связанных турах» opens the first page.
«Показать ещё» requests one additional page. The list merges rows by source selector,
and «Обновить список» replaces the page chain. Account, generation and Mini App
session changes reset visible list and review state. Obsolete reads are cancelled or
ignored. Opening a page does not fetch reviews for its items.

Choosing a tour opens its review. The panel distinguishes current Google values,
current Guide OS values and the prior Google baseline where available. The user
selects changed groups from title, city, notes and dates/times. Dates and times are
one group. Nothing is preselected. Financial and payment fields are outside the
selection. Removed sources, unknown baselines, unavailable source data and unsupported
intervals or tour groups remain readable without apply controls.

The confirmation shows the selected changes and submits one immutable command.
A same-date warning requires explicit acknowledgement with the warned selection
and current matching review. A blocking conflict or stale review requires a new
review before another attempt. Confirmed success or receipt replay reloads the
review, first discovery page and existing calendar entries. Remaining differences
come from refreshed server evidence.

An in-flight or unknown command blocks new source applies. The command stays in
memory across settings navigation and component unmount. Retry is explicit and
sends the original object, key and body only from the original Google account
and Mini App session. A generation change resets discovery, but a retry under the
same account/session still uses the original generation, so the server can replay
its receipt or reject stale evidence. The transport checks the session before and
after auth bootstrap. A changed session or full page reload ends access to this
retry. After reload, reopen the review to see saved state before deciding what
to apply. Nothing is stored in the browser for recovery of the command.

Verification with installed Node 22.23.4: **216 focused tests passed** across three
files (76 Google settings/GC7–GC9, 65 source client, 75 shared HTTP).
TypeScript, Vite production build and `git diff --check` passed. Three existing
React `act(...)` warnings came from the shared HTTP tests.

Chrome on a 360 × 780 viewport with synthetic data confirmed settings discovery,
review, keyboard selection/confirmation, Escape focus return, successful apply
and the refreshed review. A separate mock scenario lost the response after
commit and then replayed the exact command on explicit retry. The removed
source stayed read-only and the review fit without horizontal overflow.

The agreed GC9 scope is locally complete. Legacy row repair, missing-baseline
recovery and source interval correction remain outside this scope. Staging,
owner functional validation, Telegram/device and live-provider gates remain open.
At GC9 closure, GC10 had not started.

### GC10 — фоновая инкрементальная загрузка

- Scope: checkpoint/cursor, bounded scheduled loading, retry/backoff, lock/cancellation,
  recovery invalid cursor через безопасный reload; окно двигается вперёд.
- Exclusions: webhooks, Telegram notifications, AI и Google writes.
- Prerequisites: GC9, R7: checks каждые 30 минут и manual refresh; уточнить window refresh; provider restrictions проверить
  перед кодом, не предполагать совместимость cursor с любыми window parameters.
- Acceptance: движущееся окно не теряет новые occurrences; checkpoint лишь после
  успешной загрузки; reload сохраняет dedup/ignore/links; disconnect/flag останавливают
  jobs, старый job не восстанавливает connection; сбой не затрагивает core.
- Verification: fake-clock/cursor-expiry/pagination/retry/concurrency/outage tests,
  staging recovery evidence. Split loader recovery и scheduler при >5 файлах.

#### GC10a1 — bounded provider page contract (local, 2026-11-22)

`GoogleCalendarOAuthClient.event_sync_page` returns one read-only page from the
existing GC5 provider transport. A bootstrap query uses the existing P2 window
with GC5's two-day transport padding for floating all-day dates. A delta query
uses `syncToken` without `timeMin` or `timeMax`. Both use the same expanded-event,
deletion-marker, timezone and field parameters. Within either sequence, the
caller repeats the original query and adds only `pageToken` on continuations.
An intermediate page (even an empty one) has a continuation. Only the last page
has a candidate checkpoint. Malformed or ambiguous token evidence fails closed.
Each call makes at most one request, with the existing 250-item and 64 KiB
response limits and provider timeouts. The page's diagnostic representation
redacts tokens and event content. A delta HTTP 410 becomes a distinct sanitized
rescan signal. Manual GC5 still works without requesting or requiring a sync token.
[Google Calendar events.list](https://developers.google.com/workspace/calendar/api/v3/reference/events/list),
[Google Calendar incremental synchronization guide](https://developers.google.com/workspace/calendar/api/guides/sync).

Local verification with `.venv`: 226 focused provider, connection, GC5 loading,
and GC9 source review/apply tests passed, including 26 new cases. One existing
aiohttp AppKey warning. `git diff --check` passed.

The remaining GC10a cycle must bind its durable checkpoint to calendar and query
configuration. On P2 window advance, a fresh bounded bootstrap is needed to
discover unchanged events or recurring instances entering the window. Deltas
alone cannot prove coverage for those entries. On 410, the cycle must rebootstrap
without erasing Guide OS state. An explicit cancellation is different from an
event leaving the window or a missing event in a scan. The cycle still needs to
handle moved events by existing identity, avoid importing new out-of-window
events, and preserve local drafts, confirmed tours and suppression. Live provider
behavior at the window boundary remains a staging verification item.

This slice implements no checkpoint persistence, publication, lease or resync
orchestration. GC10a remains open for that bounded cycle, including guarded
publication, atomic checkpoint advancement, crash recovery and lifecycle tests.
GC10b scheduler/runtime wiring has not started.

#### GC10a2 — durable progress and guarded checkpoint storage (local, 2026-11-22)

Two additive tables store progress and committed checkpoints by
`(user_id, account_key, calendar_key)`. Both reference the existing calendar with
cascade on deletion. The unused legacy calendar checkpoint column stays untouched.
A versioned query profile, selected calendar timezone and exact ISO window
endpoints determine the query fingerprint. The caller must change the profile version
whenever provider parameters or their interpretation change. Progress retains the
query context needed to resume that exact request. A changed window or query profile
requires bootstrap and cannot reuse incompatible pagination or a sync token.

The caller checks its integration flag and decrypted credential readiness, then
claims inside a short SQLite write transaction using the credential snapshot tag
and grant publication epoch. Storage verifies connection generation, current
credential publication and tag, grant fence and calendar selection. Lease duration
is 1–300 seconds (default 60). Another caller cannot acquire the same live claim.
Expiry allows an exact-context resume with a new monotonic epoch. Explicit restart
after expiry discards pending pagination and starts from a compatible committed
checkpoint or bootstrap. Changes to generation, grant or credentials fence earlier
holders. Selection/timezone changes clear progress and checkpoint, including
deselection followed by reselection within the same generation. Disconnect and
reconnect clear selected state, and integration-data deletion cascades. Provider IO
happens after the claim transaction ends.

An initial or recovery sequence has a fixed bootstrap window. An incremental
sequence uses the compatible committed token throughout pagination. Page publication
checks the claim, lease and exact request position, applies caller-supplied SQL on the
same connection, and records the next position in the caller's transaction. Only a
terminal page can replace the checkpoint. Failed or incomplete work leaves the
previous checkpoint intact. The last exact page repeats as a no-op under the same
live claim, including terminal replay until replacement or expiry. The receipt binds
the requested position and cursor, result tokens and caller-supplied content digest.
Older, conflicting or repeated cursors fail closed. A sequence allows at most 100
pages, with no checkpoint publication on overflow. Tokens stay server-side.

After an incremental 410, the guarded transition marks the last checkpoint unusable
for deltas, keeps its value until terminal replacement and issues a new recovery
claim epoch. It keeps domain rows intact. Neither claim nor publication interprets
absence from a provider window as deletion.

Focused verification in `.venv`: **110 tests passed** across sync storage, Google
storage and GC5 loading. The new tests cover repeated migration, independent callers,
expiry and reclaim, stale lifecycle and credentials, page and checkpoint rollback,
replay, query mismatch, and recovery with retained domain data.
One full backend run after the final implementation passed with **3049 passed,
1 skipped** in 171.33 seconds. `git diff --check` passed.

At GC10a2 closure, the remaining work was to wire one explicit synchronization
cycle, preserve GC5/GC9 ordering and coordinate manual load. GC10a3 records that
implementation below.

#### GC10a3 — bounded explicit synchronization and shared manual ownership (local, 2026-11-22)

`GoogleCalendarConnectionService.sync_calendar(owner, account, generation, calendar, max_pages=4)`
targets one explicitly selected calendar. Each call makes up to four event-page
requests, including a 410. Pages contain at most 250 provider items. A traversal
allows at most 100 pages and 2,500 unique staged occurrences. Oversize or malformed
work fails closed and keeps the last safe position and committed checkpoint.
Credential preparation can perform one guarded refresh with identity verification.
Provider calls run outside SQLite write transactions.

Outcomes expose status and attempted event-page count. `completed` means a terminal
checkpoint was committed. `more_work` allows a subsequent invocation to resume.
Other outcomes are `busy`, `stale`, `integration_disabled`, `recovery_required`,
`reauthorization_required`, `provider_unavailable` and `provider_invalid`.
A sync claim lasts up to 90 seconds. The service releases a still-current claim
on budget exhaustion or failure, retaining its position. A crash can leave it to
expire before another invocation resumes. The old claim epoch cannot publish
after expiry/reclaim. Generation, selection, credential and grant evidence is
checked before publication, including after credential refresh.

A new additive table holds normalized events only while traversal is pending.
Intermediate page staging and its position commit together. The terminal page
stages its items, publishes the entire calendar batch via the existing
`publish_loaded_event` rules, clears staging and advances the checkpoint in one
transaction. Exact duplicates do not reapply effects, and conflicting duplicates
fail closed. Recurring parent cancellation is applied after child updates even
across pages. Transient failure keeps staging resumable and publishes no partial
calendar. Live confirmed tours, financial data, accepted baselines, candidate
overrides, suppression and receipts retain the existing GC5/GC9 rules.

HTTP 410 discards only unfinished delta staging and marks the old checkpoint
unusable. Recovery starts a bounded full bootstrap without clearing domain rows.
As the exact P2 Asia/Tashkent window rolls to the next day, its fingerprint changes
and starts a fresh bootstrap so unchanged occurrences entering the window can be
discovered. Existing half-open overlap, all-day and ongoing semantics still apply.
An explicit moved-out occurrence updates review evidence for a known identity
while preserving the draft or tour. New out-of-window occurrences cannot become
candidates. Only explicit cancellations remove source eligibility. Absence,
including during bootstrap or window rollover, carries no deletion meaning.
How live Google reports window crossings remains a staging verification item.

Manual GC5 still uses its existing non-token provider query and response shape.
It checks and reserves the same calendar claims before advancing the generation.
If any selected calendar is busy, nothing is published and the existing HTTP
409 `connection_unavailable` response allows retry. The manual reservation is
bounded by a 300-second lease. A permitted manual load carries compatible
committed checkpoints into the new generation without changing tokens or their
query fingerprints. Incomplete staging for those calendars is discarded, so
the next sync starts from the committed token or bootstraps. Existing manual
per-calendar atomicity and partial-success responses are preserved.

Focused `.venv` verification: **383 passed**, including bounded continuation,
checkpoint rollback, 410 preservation, window rollover and moves, owner/selection
isolation, manual contention, refresh races and GC5/GC9 regressions.
The final full backend run passed with **3074 passed, 1 skipped** in 165.62 seconds.
`git diff --check` passed.

GC10a is locally implemented. GC10b scheduler/runtime wiring, staged provider
and owner functional validation, and rollout remain open.

#### GC10b1 — bounded synchronization worker (local, 2026-11-22)

`GoogleCalendarSyncWorker` invokes GC10a3 only. It borrows the connection
service and provider, and requires both the Google integration and Mini App
API to be enabled. No runtime starts it in this slice. A cycle fetches and
attempts at most the configured batch size (default 4, maximum 8), with the
existing four event-page budget per calendar. The default loop waits up to
15 seconds between cycles. An in-process lock rejects overlapping cycles.

Manual per-calendar publication and the background terminal transaction both
set the next due time to 1,800 seconds after success, including empty results.
Partial manual success schedules only the completed calendars. Resumable work
and cooperative cancellation retry after 15 seconds. Busy and still-current
stale outcomes wait 30 and 60 seconds respectively, without recording success.
Transient provider and unexpected attempt errors back off from 60 seconds,
doubling to a 1,800-second cap. Invalid provider responses wait 30 minutes.
Reauthorization and recovery conditions wait an hour when the candidate is
still eligible for lookup. A blocked grant is excluded from selection.

SQLite orders the bounded result by `(due_at, user_id, account_key, calendar_key)`.
An attempted calendar moves forward in the queue. Filtering runs in SQL for
selection, connected state, credential presence, current grant publication and
the Mini App allowlist. The due index supports the unrestricted ordered query.
On the local SQLite planner, an allowlist can use the owner prefix of the unique
scope index and sort matching rows. SQL can examine more rows than the result
limit, especially when many are filtered. A local credential check excludes
unusable envelopes before dispatch. A valid stored refresh grant can renew an
expired access token through the existing service, which rechecks lifecycle
before provider page calls and publication.

A 150-second compare-and-set reservation prevents two workers from dispatching
the same due row. Its revision cannot overwrite newer manual or background
success. A lost reservation or result is recoverable after the hold expires.
Selection and timezone changes reset schedule rows. GC10a claims remain the
authority for coordinating provider work and fencing publication across
processes and manual callers.

The worker exposes `start`, `run_cycle`, `run_forever`, `request_stop` and
`shutdown`, with injectable clock, wake function and synchronization call.
Stop wakes the default idle wait and prevents new provider work. Shutdown waits
up to 15 seconds by default, then cancels and waits up to one more second.
Cancellation retains committed GC10a progress. If an injected call ignores
cancellation, shutdown reports that work is still pending. The caller must keep
the borrowed provider alive until that task exits. Logs report only fixed
outcomes or generic failures, and a failed calendar does not stop the batch.

Focused `.venv` verification: **295 passed**, covering worker scheduling,
fair selection, access policy, concurrent callers, shutdown/resume and GC10a
loading, provider, storage and GC9 regressions.
The full backend suite finished with **3097 passed, 1 skipped** in 171.72 seconds.
`git diff --check` passed.

At GC10b1 closure, the remaining work was to connect the worker to the runtime's
Mini App lifecycle. GC10b2 records that wiring below.

#### GC10b2 — one worker in the Mini App application lifecycle (local, 2026-11-22)

The Google routes register one `aiohttp.cleanup_ctx` on the Mini App application.
The same context serves the standalone `guide_os_miniapp_api.py` entrypoint,
the Mini App listener started by `bot.py` (including both consolidated launchers),
and the GuideShop link listener when it hosts the Mini App API. Those entrypoints
initialize SQLite before starting the application. The Guide Operator API,
outbound worker and a GuideShop listener without Mini App routes have no Google
worker. Repeated registration or startup signals do not create another worker.
Separate application instances have separate lifecycle ownership, with database
claims still coordinating their work.

Google integration defaults off. In that state the application constructs no
Google provider or worker and needs no Google credentials to start. An enabled
Mini App with Google enabled validates its explicit settings before the listener
starts. The combined GuideShop/Mini App listener uses the settings passed to its
launcher and retains its required `BOT_TOKEN` check. Importing the standalone
Mini App entrypoint does not load bot configuration or Google environment settings.

On startup the application creates the provider and service used by the HTTP
routes and passes the same service and Mini App policy to GC10b1. Startup and
teardown are paired even when another startup hook or the listener fails.
Unexpected worker exit is logged without private data and leaves the HTTP host
running. Worker scheduling and synchronization policy stay with GC10b1 and GC10a.

Cleanup requests stop, awaits the worker's 15-second shutdown budget and gives
cancellation up to one more second to finish. An owned provider closes only
after the worker exits. If a task ignores cancellation beyond the budget, cleanup
logs it and defers closing the provider until that task exits. Injected provider
clients are borrowed and stay open for their owner. The worker's existing
checkpoint, cancellation and claim rules apply during shutdown.

Verification used the repository `.venv` in a candidate built from `HEAD`
plus the Google backend changes and their prerequisites. The candidate had no
`.env`, dotenv was disabled, and unrelated working changes were excluded.
Focused runtime, worker, HTTP and import/startup regressions: **341 passed**
in 12.28 seconds. The standalone import passed without `BOT_TOKEN`, and the
enabled combined listener rejected missing or blank tokens before starting.
The full isolated backend suite finished with **2961 passed, 5 skipped**
in 127.87 seconds. `git diff --check` passed.

GC10 is locally complete. GC11 still requires isolated staging, owner functional
validation, Telegram device/WebView checks and live Google provider verification.

### GC11 — regression gate и закрытый staging pilot

- Scope: automated regression/security и owner functional validation на staging allowlist.
- Exclusions: production deploy, публичный запуск, новые функции.
- Prerequisites: GC2–GC10 gates, все product decisions закрыты; isolated staging DB,
  Google accounts/calendars, OAuth client/credentials и Telegram runtime/accounts.
- Acceptance: two-account isolation, OAuth WebView/browser, recurrence/all-day/ongoing,
  rate/conflicts/multi-day, single/batch retry, changes/deletes/disconnect/reconnect,
  flag-off/outage; неизменность core domains. Владелец явно фиксирует functional result.
- Verification: targeted integration/security tests, backend/frontend regression suites
  и production build; sanitized staging evidence с revision, checks, owner result,
  limitations. Существующие baseline CI defects записать отдельно, не объявлять green.

## 4. Доставка после реализации — отдельная release task

1. Разрабатывать и валидировать в изолированном staging; не использовать production
   DB, credentials, Google accounts/calendars или Telegram poller для тестов.
2. Завершить automated checks и owner functional validation на staging (GC11).
3. Только затем commit/push проверенных изменений: Git-команды выполняет владелец,
   если последующая задача явно не переопределяет это правило. Зафиксировать точный SHA;
   если source изменился после проверки, повторить затронутые gates.
4. По отдельному production scope выложить проверенную revision, выполнить smoke и
   записать результат. Staging result не переносится на production как PASS.

Release evidence: revision/artifact mapping, environment/service identifiers без
секретов, время/timezone, команды и результаты automated checks, owner validation,
OAuth redirect/consent/privacy/data-deletion readiness, migrations/backup/recovery,
flag/allowlist, smoke results и rollback/kill-switch runbook. Production OAuth readiness
и необходимая Google verification проверяются до release. Никаких credentials в evidence.
GC0 не меняет окружения, не выполняет Git mutations или deploy и не заявляет live PASS.

## 5. Статус решений после GC1

R1–R7 одобрены владельцем 2026-10-29 (см. раздел 1), не pending proposals.
Обязательных продуктовых решений, блокирующих GC2 storage, не осталось.
P2 (полуоткрытая граница 12 календарных месяцев и leap-day clamp) одобрено владельцем
в GC5 2026-11-06. Остальные технические предложения: ручная daily rate вместо автоматического деления total,
ежедневный rolling-window refresh в дополнение
к утверждённым 30-минутным checks (до GC10). Эти детали не приписывать владельцу.
GC1 фиксирует audit и GC2 storage plan в [отдельном документе](GOOGLE_CALENDAR_IMPLEMENTATION_AUDIT_GC1.md).
GC2 реализован как local storage foundation; GC3a — как unwired local settings/crypto.
Overall GC3 не завершён; GC3b2 provider/finalization/refresh реализованы локально;
explicit remote revocation использует GC3b2r fence; recovery после dispatch fail closed.
GC3c реализован локально по переданному владельцем итогу от 2026-11-06 (см. раздел GC3c);
прежнее предложение best-effort Google revocation заменено принятой local-only
disconnect policy. GC4 connection UI реализован локально по переданному владельцем
итогу от 2026-11-06 (см. раздел GC4). Live activation gates ещё не пройдены;
GC5 manual-load API, GC6 preview/edit/ignore UI и GC7 single-candidate confirmation
и GC8 explicit batch confirmation реализованы локально. Live readiness не объявляется.
Git mutations, изменение окружений и deploy
этим этапом не разрешены.

## 6. Отдельный будущий EX workstream

| Этап | Scope | Exclusions / prerequisites | Acceptance и verification |
|---|---|---|---|
| EX1 | Ручной export одного личного тура | Отдельный owner scope, Google write consent/security audit; Guide Operator assignments исключены | Preview и явное подтверждение; owner isolation, write dedup/retry и staging checks |
| EX2 | Опциональный auto-export новых личных туров | После EX1; явный opt-in, не импорт существующих; assignments исключены | Создание ровно одного linked event; retry/flag-off/outage tests |
| EX3 | Linked-event updates и conflict resolution | После EX2, отдельный контракт владения/конкурентных изменений | Review conflicts, отсутствие silent overwrite; two-system race tests |

Ни один EX этап не является prerequisite import и не разрешает Google writes в GC.
Daily tips Mini App-first уже выпущены независимо от этого roadmap; их правила,
GuideShop и Guide Operator здесь не пересматриваются.
