# 19 · Рефакторинг кода и эталонная упаковка

[Документация](../docs/README.md) · [Решения (Редакции 6–7)](../DECISIONS.md) · [План](README.md)

Цель этапа — устранить накопленные костыли, инвертированные зависимости и смешение экспериментального кода с продакшен-ядром, чтобы репозиторий выглядел и собирался как классический поддерживаемый пакет.

## Задачи

- [x] **19.1 · Python-упаковка и форматирование Rust**: добавлен корневой `pyproject.toml` (метаданные, `ruff`, пакеты) и выровнен `cargo fmt --all --check` (`bins/fasynthes/src/ocr.rs`).
- [x] **19.2 · Нейтральные имена в адаптерах и тестах**: убраны упоминания конкретного хоста из `adapters/host/{evaluation,learning}.py`, `tests/verify/verify_docker.py` и `tests/migration/inventory.py`.
- [x] **19.3 · Устранение `sys.path.insert`-хаков**: убраны все `sys.path.insert` в Python-коде, модули переведены на стандартные импорты из корня пакета (`pyproject.toml`).
- [x] **19.4 · Устранение инвертированных импортов**: разорваны зависимости `adapters/ocr` → `experiments/` (библиотечные модули вынесены в `adapters/ocr/{align,geometry,tess_profile,worker}.py`), `ops/` → `benchmarks/` (`benchmarks.corpus batch`, автономный `ops.demo`), `benchmarks/` → `tests/` (`adapters/host/client.py`) и `examples/` (`benchmarks/ocr/estimates.py`), `tests/` → `experiments/` (`tests/fixtures/ooxml.py`).
- [x] **19.5 · Дедупликация утилит и именование скриптов**: общие `require`/`encode`/`sha`/`unique`/`strict`/`parse_decimal`/`parse_numeric` собраны в `adapters/wire.py`; унифицировано именование проверочных скриптов (`tests/verify_search.py`, `benchmarks/verify_capacity_report.py`, `experiments/verify_{hybrid,ocr}_report.py`).
- [x] **19.6 · Разделение `adapters/` и очистка `method.lock` / старых скриптов E05**: тестовые помощники оценки/обучения/CLI-дублёр перенесены в `tests/integration/{evaluation,direct_double}.py` и `experiments/learning/pricing.py`; `adapters/ocr/method.lock` очищен от ссылок на `experiments/` и `darkline`; старые Darkline-скрипты E05 заменены на `experiments/build-tesseract.sh`.
- [x] **19.7 · Отвязка Rust-тестов от `plan/`**: `examples.json` скопирован в `tests/fixtures/examples.json`, `bins/fasynthes/tests/{review,scan}/` больше не зависят от `plan/`.
- [x] **19.8 · Имя крейта и изоляция лаборатории Rust**: `fasynthes-fasynthes` переименован в `fasynthes-cli`; ветки `FS_LAB`/`mod lab` убраны из продакшен-бинарника, `simulator.rs` перенесён в `tests/support/`, лабораторный раннер вынесен в `fasynthes-lab-harness` под `--features lab`.
- [x] **19.9 · Удаление fault-injection из продакшен-CLI**: команды `lose` и `lose-read` закрыты feature-флагом `fault-injection` (выключен по умолчанию; в `ops/build.sh` включается только при `FS_FAULT_INJECTION=1`).
- [x] **19.10 · Чистка `ocr.rs` и типизированные ошибки**: профили `local6`/`local7` заменены на `OcrProfile::{Ocr,Prepared,CellBlock,CellLine}`, путь `/ocr.sock` заменён на валидируемый `FS_OCR_SOCKET`; введён `fasynthes_model::Error`, все 6 точек строкового сопоставления `e.to_string()` переведены на `Error::from_anyhow`.
- [x] **19.11 · Удаление номеров этапов и дробление монолитов**: переименованы модули `benchmarks/*18.py` и `tests/test_*18.py`, убраны `local6`/`local7`/`defer16`/`pool16`/`pool32`; разбиты `bins/fasynthes/tests/{scan,review,storage}/` и `tests/integration/{provider_fixtures,provider_peer,providers}.py`.

После завершения этапа актуализировать [документацию архитектуры](../docs/architecture.md) и подтвердить зелёный `./tests/verify.sh`.
