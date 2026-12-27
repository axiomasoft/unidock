---
name: unidock-extension-dev
description: >-
  Builds and refactors standalone domain modules inside extensions/<name>/
  on top of normalized PostgreSQL 19 observations. Enforces the standard level-1
  contract, cohesive subpackages, zero hardcoded regexes, exact Decimal math,
  address/1 provenance, and family-level cohort isolation.
---

# unidock Extension Developer

## Стандартная структура модуля `extensions/<name>/`
На верхнем уровне каталога держи только точку входа и артефакты контракта модуля:
- `README.md` — назначение, схема и устройство подпакетов;
- `__init__.py` — публичные реэкспорты модуля;
- `schema.json` — выходной контракт JSON Schema Draft 2020-12 (без жёстких enum-костылей под конкретные печатные формы);
- `model.json` — версионируемые словари, пороги, веса и указатель `weights_dir`;
- `seed.sql` — идемпотентная регистрация в `lib_handler` и `pol_extension_registration` (`narrowing_only = true`).

Сложную Python-логику разноси по связным подпакетам (`engine/`, `normalization/`, `verification/`, `training/` и т. п.), наследуя расширение от `BaseDomainModule` (`adapters/extensions/module_base.py`) с `ExecutionContext`/`TuneOptions` и общими примитивами `adapters/extensions/` (`lexers`, `grounding`, `weights_store`, `linear_head`, `verification_base`, `verify_seed_sql`/`generate_seed_sql`). Удерживай файлы `<= 450` строк и функции `<= 90` строк / `<= 12` веток `if` (ratchet `COMPLEXITY_ALLOWLIST` покрывает `extensions/`).

## Инварианты реализации
1. **Ноль предметных регулярных выражений:** в `extensions/**/*.py` запрещён импорт `re` и вызовы `re.compile`. Словари, алиасы и пороги выносятся в `model.json`; для лексинга используй `AhoCorasickMatcher` / `UnicodeTableDfa` из `adapters/extensions/lexers.py`.
2. **Точный `Decimal` и политика «как напечатано»:** денежные и количественные расчёты выполняй только на `Decimal` (не `float`). Не перезаписывай исходные числа — фиксируй расхождения в диагностике.
3. **Состояния и прослеживаемость:** строго различай `0`, `""`, `absent` и `gap`; каждая сущность и строка ссылается на `address/1`; PROV-DM Merkle-корень должен совпадать с Rust (`crates/core/src/extensions/gate/`).
4. **Изоляция когорт и эталонов:** любая функция обучения или экспорта датасета обязана вызывать `guard_domain_training_cohort(examples)` из `adapters.extensions.base` (изоляция по целым `family_id`) и использовать только подтверждённые человеком эталоны (`gold_verified`).
5. **Изоляция границ:** расширение может использовать `adapters.extensions.*`, но ядро (`crates/`, `bins/`, `adapters/`, `ops/`, `tools/`, `benchmarks/`) никогда не импортирует `extensions/`.

## Проверка перед завершением
- `python3 -B -m unittest tests.unit.test_extension_sdk tests.unit.test_domain_modules tests.unit.test_package_boundary` и тесты модуля.
- Проверь `Draft202012Validator.check_schema(schema)`, `verify_seed_sql(...)`, `model.json` (`weights`, `weights_dir`) и пути загрузки (`Path(__file__).resolve().parents[1] / "model.json"`).
- Заверши проверками `python3 -B -m tests.check_repo` и `python3 -B ops/scratch.py status`.
