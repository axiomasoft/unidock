# Композитный предметный модуль сверки закупок (`procurement_reconcile`)

Автономный модуль `D12` / `DomainModule v2` (`narrowing_only = true`) для 2-стадийного сопоставления позиций между `ВОР`, `ЛСР`, `ТЗ`, `КС-2`, `КС-3` и `КП` с транзитивной фиксацией `pol_derived_lineage` (`W3C PROV-DM DAG`).

## Контракт и структура

- `__init__.py` — публичный реэкспорт `ProcurementReconcileExtension`.
- `schema.json` — выходной контракт JSON Schema Draft 2020-12.
- `model.json` — версионируемые веса стадий сопоставления (`weights_dir: null`).
- `seed.sql` — идемпотентная регистрация в `lib_handler` и `pol_extension_registration`.
- `engine/matcher.py` — Stage 1 (`srch_*` + 128-d `USER2-small` косинусный поиск) и Stage 2 (top-4 `COMEM` сравнительное переранжирование + точный `Decimal(prec=256, ROUND_HALF_UP)`).
- `engine/reconciler.py` — `ProcurementReconcileExtension`, транзитивная инвалидация (`prov:wasInvalidatedBy`) и баланс охвата `A ⊔ I ⊔ G = S`.

## Гарантии изоляции

- При отзыве любой входной ревизии (например, `rev_TZ`) сводка блокируется целиком (`entities = ()`, `invalidated = true`, без частичной выдачи).
- Нулевое использование регулярных выражений (`TID251`, AST, `sys.addaudithook`).
- Все расчёты количеств и сумм выполняются исключительно в `Decimal(prec=256, ROUND_HALF_UP)`.
