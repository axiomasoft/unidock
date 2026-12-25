# Запуск следующей сессии (после реорганизации 25.12.2026)

## Текущее состояние

- Репозиторий приведён к эталонной структуре классического пакета (`docs/` — 8 актуальных документов, `plan/archive/` — завершённые этапы 01–17 и прошлые отчёты, `benchmarks/baseline/` — единый контрольный срез из 4 файлов).
- `integrations/agelto/` и `agelto-inventory.json` удалены; в [DECISIONS.md](../../DECISIONS.md) (Редакции 7–8) закреплена стратегия **автономного host-agnostic Docker-контейнера**, конфигурируемого клиентского SDK, **подключаемых движков (`cpu-only` / `cpu-hybrid-agent` / `gpu-hybrid` с опциональным `DeepSeek-OCR-2`)** и **5-уровневого гибридного конвейера с постепенным дообучением двух локальных нейросетей** (Tesseract LSTM + TensorFlow/Keras → LiteRT).
- Костыль `engines/darkline/` удалён: чистый Rust-обход PDF на `lopdf 0.48` перенесён в `crates/readers/src/office/pdf_objects.rs`, поддержана преамбула PDF 2.0, описи Poppler/Tesseract перенесены в `engines/tesseract/`, из `adapters/ocr/method.lock` убрана ссылка на `target/e05/build/debug/fs-darkline` (`18.1`, `18.3` закрыты).
- Все практические выводы из `research/` (включая группировку по `source`/`tag`, ранжирование, `part_search_chunk`, мультитенантность, `UNLOGGED`/партиции, `NOT VALID`, `IoNew`/`set_IoU`, Conformal Risk Control, DAG *early cutoff*, crypto-shredding, `proptest`/`insta`) перенесены в `DECISIONS.md` и `plan/18..21-*.md`; сырой каталог `research/` удалён (сохранён в Git `8b10856`).
- Добавлены [pyproject.toml](../../pyproject.toml) и [deploy/host.env.example](../../deploy/host.env.example); выровнены `cargo fmt --all --check` и `cargo clippy`; убраны оставшиеся упоминания конкретного хоста из нейтральных адаптеров и тестов (`19.1`, `19.2` закрыты).
- Текущий этап — [18 · Сквозное чтение сложных документов и OCR](../18-current-ocr.md).

## С чего начать (выберите трек)

- **Трек A — Стабильность и чистота ядра (рекомендуется первым для надёжной базы)**:
  последовательно выполнить `19.3` → `19.4` → `19.5` → `19.6` → `19.7` → `19.8` → `19.9` → `19.10` в [plan/19-todo-refactor.md](../19-todo-refactor.md).
- **Трек B — Парсинг, оценка уверенности и гибрид двух нейросетей**:
  выполнить `18.2` (OCG/OCMD, `/Annots`, пропуск векторных чертежей, лимит 32 страниц, 3 состояния OCR) → `18.5` (реестр движков, `confidence`, `EvidenceBundle`, маршрутизатор `cpu-only`/`cpu-hybrid-agent`/`gpu-hybrid`) → `18.6` (цикл дообучения Tesseract LSTM и классификатора LiteRT) → `18.7` (математический критик и опциональный GPU-профиль `DeepSeek-OCR-2`) в [plan/18-current-ocr.md](../18-current-ocr.md).

## Обязательные правила и проверки

1. В начале и конце работы выполнять `python3 -B ops/scratch.py status`. Все временные файлы хоста держать только в локальном `tmp/` (`python3 -B ops/scratch.py run ...` или `with Scratch()`).
2. Разовые и сессионные отчёты писать в `target/reports/` (вне Git); не создавать корневую папку `reports/` и не класть `next-session-*.md` в `docs/`.
3. После правок проверять:
   ```bash
   python3 -B -m tests.check_repo
   python3 -B -m tests.check_decisions
   python3 -B -m unittest discover -s tests -p 'test_*.py'
   cargo fmt --all --check
   cargo clippy --locked --offline --workspace --all-targets --all-features -- -D warnings
   ```
4. Прогресс отмечать прямо в файлах этапов `plan/18..21-*.md`. При закрытии этапа обновлять таблицу в [plan/README.md](../README.md).
