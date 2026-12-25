---
name: fasynthes-extension-dev
description: >-
  Builds and refactors standalone D12 domain modules inside extensions/<name>/
  on top of normalized PostgreSQL 19 observations. Enforces the standard level-1
  contract, cohesive subpackages, zero hardcoded regexes, exact Decimal math,
  address/1 provenance, and D15 cohort isolation.
---

# fasynthes D12 Extension Developer

## Стандартная структура модуля `extensions/<name>/`
На верхнем уровне каталога держи только точку входа и артефакты контракта `D12`:
- `README.md` — назначение, схема и устройство подпакетов;
- `__init__.py` — публичные реэкспорты модуля;
- `schema.json` — выходной контракт JSON Schema Draft 2020-12 (без жёстких enum-костылей под конкретные печатные формы);
- `model.json` — версионируемые словари, пороги, веса и указатель `weights_dir`;
- `seed.sql` — идемпотентная регистрация в `lib_handler` и `pol_extension_registration` (`narrowing_only = true`).

Сложную Python-логику разносить по связным подпакетам (`engine/`, `normalization/`, `verification/`, `training/` и т. п.), удерживая файлы `<= 450–500` строк. Не сваливай код в плоские монолиты.

## Инварианты реализации
1. **Ноль предметных регулярных выражений:** в `extensions/**/*.py` запрещён импорт `re` и вызовы `re.compile`. Все словари, алиасы и пороги выносятся в `model.json`.
2. **Точный `Decimal` и политика «как напечатано»:** денежные и количественные проверки выполняй только на `Decimal` (не `float`). Не перезаписывай исходные напечатанные числа — фиксируй расхождения в диагностике.
3. **Различение состояний и прослеживаемость:** не смешивай `0`, `""`, `absent` и `gap`; каждая сущность/строка сохраняет ссылку `address/1`.
4. **Охрана обучения `D15`:** любая функция обучения или экспорта датасета обязана вызывать `guard_domain_training_cohort(examples)` из `adapters.extensions.base` (изоляция по целым `family_id`).
5. **Изоляция границ:** расширение может использовать `adapters.extensions.*`, но ядро (`crates/`, `bins/`, `adapters/`, `ops/`, `benchmarks/`) никогда не импортирует `extensions/`.

## Проверка перед завершением
- `python3 -B -m unittest tests.unit.test_domain_modules tests.unit.test_package_boundary` и доменные тесты модуля (например, `tests.unit.test_estimates_domain`).
- Проверь `Draft202012Validator.check_schema(schema)` и `model.json` (поля `weights`, `weights_dir`).
- Проверь пути загрузки `model.json` (из подпакета `Path(__file__).resolve().parents[1] / "model.json"`).
- Заверши проверками `python3 -B -m tests.check_repo` и `python3 -B ops/scratch.py status`.
