# 19 · Рефакторинг кода и эталонная упаковка

[Документация](../docs/README.md) · [Решения (Редакции 6–7)](../DECISIONS.md) · [План](README.md)

Цель этапа — устранить накопленные костыли, инвертированные зависимости и смешение экспериментального кода с продакшен-ядром, чтобы репозиторий выглядел и собирался как классический поддерживаемый пакет.

## Задачи

- [x] **19.1 · Python-упаковка и форматирование Rust**: добавлен корневой `pyproject.toml` (метаданные, `ruff`, пакеты) и выровнен `cargo fmt --all --check` (`bins/fasynthes/src/ocr.rs`).
- [x] **19.2 · Нейтральные имена в адаптерах и тестах**: убраны упоминания конкретного хоста из `adapters/host/{evaluation,learning}.py`, `tests/verify_docker.py` и `tests/migration/inventory.py`.
- [ ] **19.3 · Устранение `sys.path.insert`-хаков**: убрать все 18 `sys.path.insert` в Python-коде, перейдя на стандартные импорты из корня пакета (`pyproject.toml`).
- [ ] **19.4 · Устранение инвертированных импортов**: разорвать зависимости `adapters/ocr` → `experiments/` (вынести геометрию/преобразования в библиотечный модуль), `ops/` → `benchmarks/`, `benchmarks/` → `tests/` и `examples/`, `tests/` → `experiments/`.
- [ ] **19.5 · Дедупликация утилит и именование скриптов**: вынести повторяющиеся `require`/`check`, `sha`/`encode`/`strict`/`unique`, `decimal`/`numeric` в общий модуль и унифицировать именование проверочных скриптов (`verify_*.py` / `verify_*.sh`).
- [ ] **19.6 · Разделение `adapters/` и очистка `method.lock` / старых скриптов E05**: из `adapters/ocr/method.lock` уже убраны `target/e05/build/debug/fs-darkline` и `engines/darkline/control.lock`; осталось перенести тестовые помощники оценки/обучения из `adapters/host/{evaluation,learning}.py` в `tests/integration/` и `experiments/learning/`, отделить поставляемые контракты схем от дублёров `adapters/providers/`, убрать ссылки на `experiments/` из `method.lock` и вывести/заменить старые Darkline-скрипты в `experiments/pdf/`.
- [ ] **19.7 · Отвязка Rust-тестов от `plan/`**: вынести `examples.json` из `plan/contracts/v1/` в `tests/fixtures/` (или `schemas/`), чтобы `bins/fasynthes/tests/{review,scan}.rs` не зависели от дерева `plan/`.
- [ ] **19.8 · Имя крейта и изоляция лаборатории Rust**: переименовать `fasynthes-fasynthes` (`bins/fasynthes/Cargo.toml`) в чистое имя (`fasynthes-app` или `fasynthes-cli`) и убрать/изолировать лабораторный код (`bins/fasynthes/src/lab*`, `crates/pg/src/lab/`, ветки `FS_LAB`).
- [ ] **19.9 · Удаление fault-injection из продакшен-CLI**: убрать или закрыть feature-флагом безусловные команды инъекции сбоев (`lose`, `lose-read`) в `bins/fasynthes/src/service/mod.rs`.
- [ ] **19.10 · Чистка `ocr.rs` и типизированные ошибки**: убрать из `bins/fasynthes/src/ocr.rs` жёстко заданные профили этапа (`local6`/`local7`) и путь `/ocr.sock`; заменить строковое сопоставление ошибок (`e.to_string().as_str()`) на типизированные `enum`-ошибки.
- [ ] **19.11 · Удаление номеров этапов и дробление монолитов**: переименовать рабочие модули с номерами этапов (`benchmarks/*18.py`, `tests/test_*18.py`, `local6`/`local7`, `defer16`, `pool16`, `pool32`) и разбить монолитные файлы (`bins/fasynthes/tests/scan.rs` 959 L, `review.rs` 742 L, `storage.rs` 643 L, `tests/integration/providers.py` 576 L).

После завершения этапа актуализировать [документацию архитектуры](../docs/architecture.md) и подтвердить зелёный `./tests/verify.sh`.
