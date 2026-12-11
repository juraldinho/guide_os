# Guide Exchange EX-2 — серверная часть Guide OS

Статус: код и тесты локально, флаг выключен. Не задеплоено. Контракт:
Guide Operator `docs/architecture/GUIDE_EXCHANGE_CONTRACT_v1.md` (разделы 1.2, 2.3, 3, 4.2, 5, 8, 9).

## Что добавлено

- Флаг `GUIDE_OS_GUIDE_EXCHANGE_V1_ENABLED` (по умолчанию выключен, `true/1/yes/on`).
  Выключен: оба входящих маршрута отвечают 503, маршруты Mini App отвечают 503,
  нет строк, уведомлений и sweep. Прежнее поведение не меняется.
- `services/guide_exchange_service.py` — приём `published`/`state_changed`, правило
  «свободен», видимость, ответ, отзыв, lapse (sweep и ленивая проверка при чтении).
- Входящие маршруты (`web_api/guide_operator_integration.py`), scope
  `guide-operator:guide-requests:write`:
  `POST /integration/v1/guide-request-recipients/{recipientId}/published` и `.../state`.
- Mini App (`web_api/routes/guide_operator_requests.py`):
  `GET /app/v1/guide-operator/requests`, `GET .../{recipientId}`,
  `POST .../{recipientId}/respond` (`decisionEventId, kind, totalUsd, comment`),
  `POST .../{recipientId}/withdraw` (`decisionEventId`).
- Исходящее событие `guide_request.response.v1` → `.../{recipientId}/response`, scope
  `guide-os:guide-requests:respond` (добавлен в список подписи).
- Таблицы `guide_exchange_requests`, `guide_exchange_responses`, `guide_exchange_inbox`.
- Уведомления `guide_request_received`, `guide_request_closed`; ссылка
  `guide_operator:guide_request:{recipient_id}`.
- Sweep не чаще раза в 5 минут, до 50 активных ответов за раз, внутри цикла
  существующего outbound worker (в том числе в consolidated runtime).

## Пересборка таблицы уведомлений

`_migrate_guide_operator_guide_notifications_exchange` в `init_db()`: одна транзакция
`BEGIN IMMEDIATE`. Порядок:
1. Проверка необходимости, повторно — под блокировкой.
2. Проверка набора колонок.
3. Копирование строк со всеми значениями и id.
4. Переименование, восстановление двух индексов и счётчика AUTOINCREMENT.
5. Сверка числа строк.

Любая ошибка откатывает транзакцию, старая таблица остаётся нетронутой. При
следующих запусках пересборка ничего не делает. Тест —
`tests/test_guide_exchange_notification_rebuild.py`. Он работает на схеме из
`tests/fixtures/guide_os_schema_staging_651e9b7.sql`: это все объекты базы,
созданной `init_db()` текущего origin/staging, со строками всех шести прежних типов.
Перед первым запуском в каждой среде сделать резервную копию базы.

## Решения, где контракт молчал или расходился с кодом

1. Токен Operator → Guide OS несёт фиксированный `sub`, гида в нём нет. Поэтому гид
   берётся из payload и проверяется по подтверждённому подключению с тем же
   `connection_id` и `company_id`: неизвестный, чужой или неподтверждённый — один и тот же 404.
2. `state_changed` проверяет гида и запрос по сохранённой строке, но не требует
   подтверждённого подключения. Иначе `closed/removed` после отключения получал бы
   постоянный 404 у Оператора.
3. Guide OS применяет любое состояние с бо́льшим `state_seq`, кроме изменений после
   `closed` (Оператор — источник истины). Строгой проверки переходов из 2.3 нет.
4. Тело запросов Mini App в camelCase (`decisionEventId`, `totalUsd`), как в
   существующих действиях с назначениями. В 4.2 указаны snake_case имена.
5. Повторный `respond` при активном ответе — 409 `response_exists`; сначала нужен отзыв.
6. «≈» в тексте уведомления ставится только при неточном среднем (правило 1.3).
   В шаблоне раздела 8 «≈» стоит всегда.
7. Текст `guide_request_closed` берётся из текущего состояния строки при отправке:
   - `guide_selected` или `closed/filled` → «выбран другой гид»;
   - `closed/cancelled` → «запрос отменён»;
   - иное → уведомление устарело и не отправляется.

   Получатели — гиды с `my_response_state != none`, включая отозвавших ответ.
8. Закрытая строка видна откликнувшемуся гиду 30 дней от `updated_at`; после закрытия
   строка не меняется.
9. `averageUsd` в API — точное значение с двумя знаками, округляет интерфейс.
10. Флаг не внесён в `.env.example`: тест документации окружения сверяет точный список.
    Так же сделано для флага отмены дней.
11. Список запросов: до 200 кандидатов, до 50 видимых в ответе.

## UNVERIFIED

- Пересборка на реальной базе staging/production не запускалась (только схема staging и тестовые строки).
- Доставка новых текстов в Telegram и экран Mini App (EX-3) не проверялись.
- Стоимость правила «свободен» на больших списках не измерялась.
