# B · PostgreSQL, транзакции и восстановление

> **Исполнение:** ведущий агент (резервный режим: модель Opus 5.5 недоступна в штатном делегировании, выполнено **0/4** запусков субагентов). Данный отчёт **не выдаётся за независимое ревью Opus 5.5** — это статический разбор единой моделью. Тесты, SQL и контейнеры PG19 не запускались; все расписания и контрпримеры ниже — статический анализ исходных текстов SQL и уже зафиксированных журналов `plan/lab/p032/` и `plan/lab/reviews/P03.2/round-01/bindings.{py,txt}`.

## Охват, пропуски и самый опасный сценарий

**Охват:** G0–G9, G12–G17 (состояние PG19), D02, D04, D08, D09, D13, D18; `plan/contracts/state.md`, `plan/sql/README.md`, `plan/sql/p03/01..07`, `plan/sql/p031/08-policy.sql`, `plan/sql/p032/10-host.sql`, `plan/contracts/p031/correction.md`, `plan/contracts/p032/handoff.md`, `plan/decisions/policies.md` (D13), `plan/reviews/P03.2/round-01/01-codex/bindings.md`, `plan/lab/p032/{README,results}.txt`, `plan/lab/reviews/P03.2/round-01/bindings.{py,txt}`.

**Пропуски:** реальное поведение при сбое питания/FS, производительность и contention при 2 млн поступлений/год, работа реального outbox Agelto и внешнего WAL-барьера не измерялись.

**Самый опасный сценарий:** привилегированная роль `fs_coordinator` (при ошибке кода координатора или гонке) способна: (1) зафиксировать `receive()` без `bind_received()` и опубликовать непривязанное событие; (2) записать два разных `origin` на одну `rev` под разными `delivery_key`; (3) перевести физически удалённую реплику (`removed`) обратно в `held` прямым `UPDATE replica`, воскресив несуществующую копию; (4) удалить оригинал через `arm_retirement` во время активной сборки `snapshot(state='building')`.

## Проверенные механизмы

| Механизм | Обещание | Где обеспечено / пробел | Статус |
|---|---|---|---|
| Барьер эпохи `guard(e)` / `gate FOR UPDATE` | Запрет устаревшей эпохи и гонки с отзывом | Есть в `receive`, `put`, `arm`, `seal`, `promote`; **нет** в `cancel_run`, `step_record`, `adjust` | Частично (`B-03`, `B-05`) |
| Внешняя привязка D18 (`10-host.sql`) | Атомарность `receive` + `bind_received`, неизменяемость `origin` | Нет единой `receive_bound`, нет колонки `origin`, дыры в `old.retain_to` и `host_status` | Пробел (`B-01`) |
| Монотонность `replica.state` и `arm_retirement` | Нельзя воскресить `removed` или удалить читаемую копию | `check_disposal` не проверяет `removed→held`; `arm_retirement` не проверяет `building` snapshot | Пробел (`B-02`) |
| Автомат `attempt`/`job` (`02-work`, `04-analysis-tx`) | Однократная отправка, выход из `unknown`/410 | Нет терминального перехода без фиктивного `observe('received')`; `one_active` клинит `job` | Пробел (`B-03`) |
| Исправления `resolve_issue`/`resolve_layers` (`08-policy.sql`) | Снятие конфликтов и защита от устаревших узлов | Дедлок при `ocr`+`analysis`; запрет закрытия жалоб на не-head `snap`; нет FK в `influence` | Пробел (`B-04`) |
| Масштабирование `gate`, `snapshot`, `delivery` | 2 млн поступлений/год (~5 480/сутки) | Глобальный `gate FOR UPDATE`, `snapshot FOR UPDATE`, 80M строк fanout/год, блокирующий `subscribe` | Риск (`B-05`) |
| PITR и внешний журнал запретов повтора | Нет повторной оплаты и удаления после отката БД | Только описано в `state.md:69` и `integration.md:70-75`, нет схемы и протокола | Только договор (`B-06`) |

## Четыре расписания двух транзакций

| № | Транзакция T1 | Транзакция T2 | Состояние после COMMIT / обрыва / повтора |
|---|---|---|---|
| 1 | W1 арендовал `job` (`fence=1`), истёк TTL; `reap` → `ready`, `claim` W2 → `leased(fence=2)` | Поздний W1 вызывает `put(fence=1)` / `reserve(fence=1)` / `arm(fence=1)` | `lease()` отклоняет W1 (`fence=1≠2`), данные W2 целы. **Но** при вызове `PREPARE step_record` или `cancel_run` без обёртки `guard`+`lease` гарантия зависит только от кода координатора; при сбое после `arm` W1 (`fence=1`) `reap` не перехватывает `reconcile` (корректно). |
| 2 | W1 выполняет `put`/`arm`/`accept_item` под `guard(e=1)` (`FOR SHARE`) | Хост вызывает `revoke_path(e=1)` (`gate FOR UPDATE`, `e→2`) | Сериализация работает: если T1 успела первой, `arm` фиксируется на `e=1`, T2 ждёт и переводит `e→2` (эффект T1 требует внешнего барьера перед отправкой); если T2 первая, T1 видит `epoch=2≠1` (`stale policy`). **Пробел:** отзыв *внешнего* родителя в Agelto не меняет `gate.epoch` и невидим локальному `path_ok`. |
| 3 | T1 запускает `arm_retirement(e, pol, t, sha)` (`gate FOR UPDATE`, проверка `original_hold`, `retain_to`, `release_vote`) | T2 запускает `keep_source(e, sha)` либо начинает `start_snapshot` (читает оригинал без `original_hold`) | `keep_source` блокируется на `gate` и получает `lock timeout` (проверено в `policy.py`), либо успевает до T1 и блокирует `arm_retirement`. **Пробел:** `start_snapshot` берёт только `guard(e)` и не создаёт `original_hold` — `arm_retirement` **не проверяет** `snapshot(state='building')` и `job(state IN ('leased','reconcile'))`, и удаляет копию прямо под работающим воркером. |
| 4 | T1 открывает `report_issue(i1, ocr)` и `report_issue(i2, analysis)` на `snap=s1` (head) | T2 вызывает `resolve_issue(i1, 'fixed', s2)` после `seal(s2)` | `clean_head` запрещает возврат `head` на `s1`, `expire_head` отзывает голоса `release_vote`. **Пробел:** `resolve_issue` (стр. 190) падает с `'other finding'` из-за открытого `i2` (`analysis`, `kind<>'consumer'`), а `resolve_layers` (стр. 214) принимает только `kind IN ('reader','ocr')` — **взаимная блокировка**, выход только через принудительный `dismissed` или правку SQL. |

## Основные замечания

### B-01 · Обход привязки `10-host.sql`, несогласованность `origin` и баг `old.retain_to`
- **Тяжесть / уверенность:** S0 / высокая.
- **Место:** `plan/sql/p032/10-host.sql:19-60`, `plan/sql/p03/03-library-tx.sql:74-106`, `plan/sql/p03/06-operations.sql:149-156`, `plan/contracts/p032/host-ingest.json`, `plan/contracts/v1/response.json`.
- **Обещание:** атомарные `receive` + `bind_received`, неизменяемый `origin` для внешней версии, безопасный повтор по `delivery_key` и новым ключам (вопросы Codex B-1, B-2).
- **Контрпример:** (1) `fs_coordinator` вызывает `receive()` с `COMMIT` без `bind_received()` → в `event`/`delivery` уходит `revision.added` без записи в `host_refs`, `host_status` возвращает `'binding missing'` (`bindings.txt:9`). (2) Вторая команда с другим `delivery_key`, тем же `(ref, sha, version_no)`, но иным `origin` (`parent=52` вместо `51`) проходит проверку `bind_received` (`bindings.txt:8`) — у одной `rev` два разных `origin`. (3) **Дополнительная находка сверх Codex:** `receive():98` проверяет `old.retain_to = until_ts`; повторная поставка той же версии с новым `delivery_key` и более поздним `until_ts` (не `infinity`) падает с `'revision conflict'`. (4) При отозванной `a.rev` повтор `receive():82` падает с `'request conflict'` вместо `'denied'`. (5) `host_status` возвращает только `rev` (без `doc` и статуса живых реплик) и даёт `accepted` при 0 живых копий (`bindings.txt:7`). (6) В `READ COMMITTED` выбор `doc` в том же операторе, что и `gate FOR UPDATE`, видит старый снимок (`bindings.txt:3`).
- **Существующая защита:** `10-host.sql` проверяет `a.source_proof->'ref'`, но не `origin`, не `old.retain_to` и не закрывает прямой вызов `receive()`/`INSERT INTO external_*` от роли `fs_coordinator`. Схемы `host-ingest.json` (пропускает `version_no: 1.0`, пустой/дублированный `origin`, `occurrence='direct'` при непустом `origin`) и `response.json` (пропускает `accepted` без `doc`/`rev`/`request_sha`) не заменяют валидацию в коде.
- **Последствия:** осиротевшие события в Agelto, подмена родительского происхождения, ложные отказы при синхронизации сроков удержания и утечка факта конфликта вместо `denied`.
- **Минимальная правка:** ввести единую функцию `receive_bound(...)` (внутри `gate FOR UPDATE`, **отдельный** следующий `SELECT` карты `external_document`, сверка неизменяемого `origin`/`acl`/`sha`/`bytes`/`version_no` на уровне `external_version`, `retain_to` сравнивать через `>=` или хранить в `acquisition`, при отозванном `a.rev` возвращать `'denied'`); отозвать у хостовой роли прямой `receive` и `INSERT` в `external_*`; возвращать из `host_status` `(doc, rev, request_sha, replica_alive)`. Закрыть `host-ingest.json` и ввести схему ответа для `host.ingest`/`host.status`.
- **Файлы и фаза:** `plan/sql/p032/10-host.sql`, `plan/sql/p03/03-library-tx.sql`, `plan/sql/p03/06-operations.sql`, `plan/contracts/p032/host-ingest.json`, `plan/contracts/v1/response.json` — фазы 0а и 1г.
- **Будущая проверка:** повторить все пробы `bindings.py` под ограниченной ролью + тест `retain_to` (не `infinity`) + тест двух `origin` на одну `rev` (ожидание — отказ в самой БД) + тест `receive` без `bind` (невозможен).

### B-02 · Воскрешение удалённой реплики и удаление копии под активным `building` snapshot
- **Тяжесть / уверенность:** S0 / высокая.
- **Место:** `plan/sql/p031/08-policy.sql:54-62,102-125`, `plan/sql/p03/03-library-tx.sql:24`, `plan/sql/p03/06-operations.sql:153`, `plan/sql/p03/07-statements.sql:108`.
- **Обещание:** необратимость удаления (`removed` нельзя вернуть в `held`) и невозможность удалить последнюю копию во время чтения/сборки.
- **Контрпример:** (1) `fs_coordinator` выполняет `UPDATE replica SET state='held' WHERE state='removed'`. Триггер `fixed_identity('state')` разрешает менять поле `state` на любое значение (не проверяет монотонность, в отличие от `revoked`/`blocked`), а `check_disposal` срабатывает только при `NEW.state IN ('retiring','removed')`. (2) `change_replica` в `07-statements.sql:108` допускает `('lost','held')`, не отличая потерю от `removed`. (3) Идёт сборка `snapshot(state='building')` без отдельной записи `original_hold`; срабатывает `arm_retirement` — условие `08-policy.sql:113-122` проверяет только `head` + `release_vote` и `original_hold`, пропуская `snapshot(state='building')` и `job(state IN ('leased','reconcile'))`. (4) Сиротская реплика (создана до сбоя без `revision`) не может быть удалена через `arm_retirement`, так как `EXISTS(SELECT FROM revision WHERE sha=x.sha)` требует `revision`.
- **Существующая защита:** `retirement` уникален по `(store,object_id,ver)`, но не запрещает обратный переход `removed→held` в `replica`.
- **Последствия:** потерянная/удалённая копия числится живой (нарушение `reparse_original`), либо копия удаляется прямо под работающим `reader-worker`.
- **Минимальная правка:** усилить `check_disposal` (запретить любые выходы из `removed`, а из `retiring` разрешить только `removed`); в `arm_retirement` добавить проверку `NOT EXISTS(SELECT FROM snapshot s JOIN revision r USING(rev) WHERE r.sha=x.sha AND s.state='building')` и активных `job`; добавить отдельную ветку очистки подтверждённых сирот без `revision`.
- **Файлы и фаза:** `plan/sql/p031/08-policy.sql`, `plan/sql/p03/03-library-tx.sql`, `plan/sql/p03/07-statements.sql` — фаза 1в.
- **Будущая проверка:** попытки `removed→held`, `retiring→held` отклоняются триггером; `arm_retirement` при `snapshot(state='building')` без `original_hold` отклоняется; очистка сироты после подтверждённого сбоя G0 проходит по квитанции.

### B-03 · Зависание `attempt`/`job` при потере ответа и небезопасные `PREPARE`/`cancel_run`
- **Тяжесть / уверенность:** S0 / высокая.
- **Место:** `plan/sql/p03/04-analysis-tx.sql:40-95`, `plan/sql/p03/02-work.sql:46-58`, `plan/sql/p03/06-operations.sql:97-107`, `plan/sql/p03/07-statements.sql:78-82,98-107`.
- **Обещание:** честный учёт неизвестного исхода и возможность выйти из ожидания после ручной/административной сверки без фиктивных данных и повторной оплаты.
- **Контрпример:** (1) `attempt` в `armed`/`accepted`/`unknown`, внешний провайдер вернул `410 Gone` или истёк TTL при `store=false` — тело ответа утрачено навсегда. По `decide()` требуется `y.transport='received'`, по `observe()` переход в `received` требует `response_sha`/свидетельство ответа. Чтобы разблокировать уникальный индекс `one_active(job)`, придётся подделать `observe('received')`. (2) `cancel_run()` не проверяет `gate.ready`/`epoch`, не пишет `audit` и `run.updated`, и оставляет `armed`-попытки зависшими. (3) `step_record` и `adjust` реализованы как `PREPARE` без встроенных `guard(e)` и `FOR UPDATE` на `job`/`attempt`.
- **Существующая защита:** `one_active` правильно защищает от двойной отправки, но без терминального перехода `lost_outcome` превращается в вечную блокировку `job`.
- **Последствия:** невозможность штатно завершить `job` или пересчитать остаток задачи после невосстановимой потери ответа; риск гонки в `step_record`/`adjust`/`cancel_run`.
- **Минимальная правка:** добавить терминальный переход `abandon_attempt(e, a, reason, proof)` (`transport → 'terminal'`, `validation → 'invalid'`/`'denied'`, `funding` остаётся `'frozen'` или переводится в `'settled'` при подтверждённом биллинге, `job → 'failed'`/`'cancelled'`); добавить `guard(e)`, `audit` и `event` в `cancel_run`; обернуть `step_record` и `adjust` в PL/pgSQL-функции с явными блокировками.
- **Файлы и фаза:** `plan/sql/p03/04-analysis-tx.sql`, `plan/sql/p03/06-operations.sql`, `plan/sql/p03/07-statements.sql` — фаза 5б (схема `02-work`/`04` — до фазы 1а).
- **Будущая проверка:** сценарий `armed → unknown → abandon_attempt` разблокирует `job` при сохранении `funding='frozen'` и ноль повторных отправок.

### B-04 · Дедлок `resolve_issue`/`resolve_layers`, тупик не-head жалобы и дыры `influence`
- **Тяжесть / уверенность:** S1 / высокая.
- **Место:** `plan/sql/p031/08-policy.sql:149-256`.
- **Обещание:** атомарное закрытие одновременных дефектов (G14–G17) и запрет использования оспоренных узлов.
- **Контрпример:** (1) На `snap=s1` одновременно открыты `i1 (ocr)` и `i2 (analysis)`. `resolve_issue(i1, 'fixed', s2)` падает из-за `i2` (`f.kind<>'consumer'`), а `resolve_layers` принимает только `('reader','ocr')` — тупик. (2) Жалоба подаётся на исторический не-head снимок `s0`; `report_issue` её принимает (`state='sealed'`), но `resolve_issue(..., 'fixed', ...)` навечно требует `head.snap = x.snap`. (3) `influence(snap, basis, result)` не имеет FK на реальные узлы (опечатка в `node_id` тихо не инвалидирует зависимые узлы), а `hits`/`get_block`/`start_scan`/`eligible` не обращаются к `invalid_output`.
- **Существующая защита:** `guard_edge` запрещает вставлять *новое* ребро к уже оспоренному узлу, но только внутри одного `snap`.
- **Последствия:** зависание процесса исправления и продолжение выдачи оспоренных данных через чтение и поиск.
- **Минимальная правка:** разрешить `analysis` в совместном закрытии (или исключить `analysis` из блокировки `ocr`-замены, пометив `run` как `stale`); для не-head снимка разрешить `fixed` без `promote` с явным статусом `historical_superseded`; ввести `invalid_output` проверку в `get_block`/`hits`/`start_scan`/`eligible` и валидацию существования узлов в координаторе до `report_issue`.
- **Файлы и фаза:** `plan/sql/p031/08-policy.sql`, `plan/sql/p03/07-statements.sql` — фаза 6в.
- **Будущая проверка:** одновременные жалобы `ocr`+`analysis` на `s1` закрываются за одну фиксацию; жалоба на исторический `s0` завершается без смены `head`.

### B-05 · Глобальная сериализация на `gate`/`snapshot` и fanout 80 млн строк/год
- **Тяжесть / уверенность:** S1 / высокая (арифметическая оценка, **не измерение**).
- **Место:** `plan/sql/p03/03-library-tx.sql:40,63-72,77,154`, `plan/decisions/policies.md:85`.
- **Оценка нагрузки (арифметика при 2 млн поступлений/год, ≈ 5 480/сутки, пик неизвестен):**
  - Эксклюзивный `gate FOR UPDATE` вызывается в `receive`, `seal`, `promote`, `tag_set`, `open_run`, `cancel_run`, `switch_index`, `keep_source`, `release_hold`, `arm_retirement`, `finish_retirement`, `report_issue`, `resolve_issue`, `revoke_path`, `subscribe` — грубо 14–20 млн сериализованных транзакций/год поверх 100+ млн `FOR SHARE` (`put`/`claim`/`finish_part`). На пике это грозит очередью к `gate` и ростом задержки `revoke_path`.
  - `snapshot FOR UPDATE` в `building()` (`03-library-tx.sql:40`) и `put()`/`finish_part()` сериализует параллельных воркеров одного 500-страничного PDF.
  - Fanout `enqueue()`: при 20 блоках × 2 подписчика × 2 млн = **80 млн** строк `delivery`/год (без прочих событий); `subscribe()` копирует всю таблицу `event` под `gate FOR UPDATE`, замораживая БД.
  - Таблица `event` неизменяема — нет партиционирования и политики архивации/очистки.
- **Существующая защита:** в `policies.md:85` предложена маска `event_kinds` на `subscriber`, но в SQL `02-work`/`03-library-tx` она не реализована.
- **Минимальная правка:** реализовать ослабление блокировок (см. «Упрощение» ниже), добавить `event_kinds` в `subscriber` + фильтр в `enqueue()`/`subscribe()`, перевести `subscribe()` на пакетный backfill и заложить партиционирование `event`/`delivery` по времени до фазы 7.
- **Файлы и фаза:** `plan/sql/p03/{02-work,03-library-tx,06-operations}.sql`, `plan/sql/p031/08-policy.sql` — фаза 1в/6а (замер — до фазы 7).
- **Будущая проверка:** нагрузочный прогон на временной PG19 (конкурентные `put` 16 воркеров на 1 PDF + фоновый `revoke_path` + подписка при 100k событий), измерение p95 задержки отзыва.

### B-06 · Отсутствие спецификации внешнего журнала запретов для PITR
- **Тяжесть / уверенность:** S1 / высокая.
- **Место:** `plan/contracts/state.md:69`, `plan/contracts/p032/handoff.md:38`, `plan/decisions/integration.md:70-75`.
- **Обещание:** отсутствие автоматической повторной оплаты (`arm`) и повторного удаления (`arm_retirement`) после PITR, даже если откат БД стёр последние строки.
- **Контрпример:** БД fasynthes откатывается на 5 минут назад. Потеряны строки `attempt(transport='armed')` и `retirement`, но внешняя отправка или удаление файла на томе уже произошли. В плане упомянут «внешний журнал», но нет ни его формата записи, ни протокола синхронизации (`write-ahead` до вызова vs `freeze`), ни процедуры двусторонней сверки при откате только БД Agelto.
- **Существующая защита:** `G13` требует закрытый старт, но без конкретного формата внешнего журнала и ключа сверки оператор не отличит «никогда не отправлялось» от «стёрто при PITR».
- **Последствия:** риск двойного списания, повторного удаления или расхождения `doc/rev/origin` между Agelto и fasynthes.
- **Минимальная правка:** специфицировать минимальный append-only журнал за пределами PG (запись `(epoch, kind=arm|retire, key, sha, ts)` с `fsync` до внешнего эффекта) и двусторонний протокол сверки `host_refs` ↔ outbox Agelto после PITR любой из сторон (заморозка интервала при пробеле).
- **Файлы и фаза:** `plan/contracts/state.md`, `plan/decisions/integration.md`, `docs/runbooks/restore.md` — фаза 1в/7а.
- **Будущая проверка:** симуляция PITR PG19 на 5 мин назад после `arm` и `arm_retirement` при сохранном внешнем журнале → система замораживает оба ключа, ноль повторных отправок.

## Сильнейшее упрощение SQL без потери инвариантов

1. В `building()` / `put()` / `finish_part()` заменить `snapshot FOR UPDATE` на `FOR SHARE` (оставив `FOR UPDATE` только в `seal` и `abort_snapshot`) — разблокирует параллельную запись частей одного PDF.
2. В не меняющих `gate.epoch` операциях (`receive`, `seal`, `open_run`, `keep_source`, `release_hold`, `arm_retirement`) заменить `gate FOR UPDATE` на `guard(e)` (`FOR SHARE`) + блокировку целевой сущности (`FOR UPDATE`, для `arm_retirement` — `blob FOR UPDATE` по общему SHA); перенести `catalog_epoch` в отдельный счётчик/`SEQUENCE` или условный `UPDATE`.
3. Добавить `event_kinds text[]` в `subscriber` (по умолчанию без `block.stored` для Agelto) и пакетный backfill.

**Теряемая гарантия:** строгая глобальная линейная сериализация `catalog_epoch` между несвязанными документами (для согласованности индекса достаточно монотонного `cut` при публикации поколения) и мгновенное глобальное закрытие `subscribe()` одной транзакцией (заменяется курсорным барьером с пересверкой).

## Вопросы на стыках для ведущего

1. **(B/A):** требуется ли в `host_status` и `receive_bound` возвращать живое состояние реплик (`replica_alive`) отдельно от исторического статуса приёма `accepted`?
2. **(B/C):** допустимо ли добавить в `attempt` явный терминальный статус `lost_outcome` (для `410`/TTL при `store=false`) с сохранением `funding='frozen'` до сверки биллинга?
3. **(B/D):** какая сторона является владельцем истины при PITR только одной БД (Agelto или fasynthes) и должен ли внешний `fence`-журнал жить на стороне координатора вне тома PG?
