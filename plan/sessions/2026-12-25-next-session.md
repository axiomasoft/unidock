# Запуск следующей сессии (после завершения этапа 19 · 25.12.2026)

## Текущее состояние

- Все задачи **этапа 19** (`19.1`–`19.11`) в [plan/19-todo-refactor.md](../19-todo-refactor.md) выполнены (файл оставлен с суффиксом `todo` по правилу `tests/check_repo.py` до закрытия этапа 18):
  - `fasynthes-fasynthes` переименован в `fasynthes-cli`; из продакшен-бинарника `fasynthes` убраны `mod lab`, `FS_LAB` и `simulator` (раннер вынесен в `fasynthes-lab-harness` под `--features lab`); команды `lose`/`lose-read` закрыты feature-флагом `fault-injection`.
  - Введён типизированный `fasynthes_model::Error` (`crates/model/src/error.rs`); все 6 точек строкового сопоставления ошибок и все `ensure!` в `crates/` и `bins/` переведены на `Error::...` / `Error::from_anyhow`.
  - `bins/fasynthes/src/ocr.rs` очищен от `/ocr.sock` и `local6`/`local7` (добавлены валидируемый `FS_OCR_SOCKET` и `enum OcrProfile { Ocr, Prepared, CellBlock, CellLine }`).
  - Убраны все `sys.path.insert` и инвертированные импорты; общие утилиты собраны в `adapters/wire.py`; `adapters/ocr/method.lock` очищен от `experiments/` и `darkline`; добавлены `adapters/ocr/worker.py`, `adapters/host/client.py`, `tests/fixtures/{ooxml.py,examples.json}`, `experiments/build-tesseract.sh`; удалены устаревшие Darkline-скрипты E05; убраны все строковые ссылки на `reports/09..18/` (автопроверки закреплены в `tests/test_package_boundary.py`).
  - Переименованы модули с номерами этапов (`benchmarks/*18.py`, `tests/test_*18.py`, `local6`/`local7`, `defer16`, `pool16`, `pool32`); разбиты `bins/fasynthes/tests/{scan,review,storage}/` и `tests/integration/{provider_fixtures,provider_peer,providers}.py`.
- Подтверждены зелёные сквозные прогоны на PostgreSQL 19: `./tests/verify.sh` (`P04 normalized results match`), `./tests/verify-integration.sh`, `./tests/verify-search.sh`, `./tests/verify-eval.sh`, `cargo fmt --all --check`, `cargo clippy --all-targets --all-features -- -D warnings`, `tests.check_repo`, `tests.check_decisions`, `SHA256SUMS` и 53/53 `tests/test_*.py`.
- Актуальные документы: [docs/architecture.md](../../docs/architecture.md), [docs/commands.md](../../docs/commands.md), [docs/batch.md](../../docs/batch.md), [docs/installation.md](../../docs/installation.md), [DECISIONS.md](../../DECISIONS.md).
- Текущий этап — [18 · Сквозное чтение сложных документов и OCR](../18-current-ocr.md).

## С чего начать

Выполнять оставшиеся пункты [plan/18-current-ocr.md](../18-current-ocr.md) по порядку:

1. **`18.2` · Доработка структурной инспекции PDF и 3 состояния OCR**: фильтрация скрытых слоёв `OCG`/`OCMD` и `/Annots` в `crates/readers/src/office/pdf_objects.rs`, исправление пропуска векторных чертежей с заголовком в `adapters/ocr/page.py:44`, параметризация лимита 32 страниц в `bins/fasynthes/src/ocr.rs`, строгое разделение `EMPTY_RENDER`, `RENDER_FAILED`, `OCR_EMPTY`.
2. **`18.4` · Слепые зоны Office, TXT и архивов**: определение кодировок TXT (`chardetng` + `encoding_rs`), `mc:AlternateContent`/`w:vanish`/`word/embeddings/*` в DOCX, решение по ODS/GGE XML/`.doc`, детектор многотомных архивов и политика по дублям/не-ASCII именам.
3. **`18.5` · Реестр подключаемых движков, `confidence` и маршрутизатор 5-уровневого каскада**: `cpu-only` / `cpu-hybrid-agent` / `gpu-hybrid`, `EvidenceBundle` (PNG 300–400 DPI + контекст + адрес), калибровка порогов (Conformal Risk Control).
4. **`18.6` · Цикл дообучения двух локальных нейросетей** (Tesseract LSTM + TensorFlow/Keras → LiteRT), выравнивание `IoNew`/`set_IoU`.
5. **`18.7` · Математический критик (`Decimal`), примитивы больших документов и опциональный GPU-профиль (`DeepSeek-OCR-2`/VLM)**.
6. **`18.8` · Сводный прогон и приёмка этапа 18**, после чего переименовать `18-current-ocr.md` → `18-done-ocr.md`, `19-todo-refactor.md` → `19-done-refactor.md` и перевести `20-todo-host.md` в `current`.

## Обязательные правила и проверки

1. В начале и конце работы выполнять `python3 -B ops/scratch.py status`. Все временные файлы хоста держать только в локальном `tmp/` (`python3 -B ops/scratch.py run ...` или `with Scratch()`).
2. Разовые отчёты писать в `target/reports/` (вне Git); не возвращать `reports/`, `integrations/`, `engines/darkline/`, `research/`.
3. После правок проверять:
   ```bash
   python3 -B -m tests.check_repo
   python3 -B -m tests.check_decisions
   python3 -B -m unittest discover -s tests -p 'test_*.py'
   cargo fmt --all --check
   cargo clippy --locked --offline --workspace --all-targets --all-features -- -D warnings
   ./tests/verify.sh
   ```
4. Прогресс отмечать прямо в [plan/18-current-ocr.md](../18-current-ocr.md) и [plan/README.md](../README.md).
