# Запуск следующей сессии (после закрытия этапов 18 и 19 · 25.12.2026)

## Текущее состояние

- **Этап 18** ([plan/18-done-ocr.md](../18-done-ocr.md)) и **этап 19** ([plan/19-done-refactor.md](../19-done-refactor.md)) полностью завершены и переведены в `done`.
- **Текущий этап** — [20 · Подключение хостов, сжатое хранение, транспорты и поиск](../20-current-host.md).
- Ключевые результаты последней сессии:
  - `18.2`: фильтрация скрытых слоёв `OCG`/`OCMD` (`OcConfig`, `BaseState /OFF`, gap `ocmd_visibility_expression` для `/VE`) и `/Annots` в `crates/readers/src/office/pdf_objects.rs`; исправлен пропуск векторных чертежей с заголовком в `adapters/ocr/page.py`; параметризован `FS_OCR_MAX_PAGES` (`1..=1024`, по умолчанию `32`) в `bins/fasynthes/src/ocr.rs` и `adapters/ocr/local.py`; строго разделены `EMPTY_RENDER`, `RENDER_FAILED`, `OCR_EMPTY` (`OcrPageOutcome` + `observation-v1.json`).
  - `18.4`: детерминированное определение кодировок TXT (`crates/readers/src/office/encoding.rs` на `encoding_rs`: BOM/UTF-8/UTF-16LE/BE/CP1251/CP866/KOI8-R), DOCX (`mc:AlternateContent`, `w:vanish`, рекурсивные `word/embeddings/*` с сохранением `cells`/`strings`/`row` и `unsupported_layer` для непрозрачных `.bin`), ODS, GGE XML (Минстрой 3.01), `Error::Multivolume`, RAR4/RAR5 (`_rar5_is_volume`), обобщённая поддержка UTF-8 не-ASCII имён (bit 11) и политика по дублям (`adapters/batch/archives.py`). Закреплено в **Редакции 9** [DECISIONS.md](../../DECISIONS.md).
  - `18.5`–`18.7`: `adapters/ocr/{registry,confidence,evidence,cascade,alignment,critic,document,incremental}.py`, `tools/learning/offload.py` (реестр движков, `cell_confidence` с обнулением при невязке, `ConformalCalibrator`, `EvidenceBundle` 300–400 DPI, 5-уровневый каскад, `IoNew`/`set_IoU` → `fs.link`, `LiteRtCriticEngine`, `Decimal`-критик, Hamming drift, 2-проходный сбор сносок/модификаторов, инкрементальный DAG с *early cutoff*, opt-in `DeepSeekGpuEngine` с `gpu_unavailable`).
  - `18.8`: сводный прогон [benchmarks/ocr_summary.py](../../benchmarks/ocr_summary.py) по всем 13 PDF (34/34 страниц `OK`, 0 неверных адресов, 0 ложных предложений на 8 не-сметных PDF): `code` 0/109 → `ocr` 1/109 → `prepared` 42/109 → `combined` 42/109 → `retry` **46/109** → живой **`agy`** (6/6 ответов, 4/6 восстановлено) **50/109**. Отчёты: `target/reports/stage18-summary.{json,md}` (вне Git).
  - **Редакция 10** [DECISIONS.md](../../DECISIONS.md): зафиксированы универсальное ядро синтеза без предметного хардкода, полные эталонные слепки `reference-snapshot/1` (`silver → gold`, двухуровневый компаратор независимо от порядка блоков) и подключаемые предметные модули `D12` поверх БД (`20.10`–`20.11`).
  - **VitePress-документация**: добавлены `package.json`, `docs/.vitepress/config.ts`, `docs/index.md`, `docs/getting-started/*`, `docs/concepts/*`, `docs/internals/*` (`vitepress build docs` зелёный, `tests/check_repo.py` сканирует `docs/**/*.md`).
- Подтверждены зелёные проверки: `cargo fmt --all --check`, `cargo clippy --locked --offline --workspace --all-targets --all-features -- -D warnings`, `tests.check_repo`, `tests.check_decisions`, `SHA256SUMS`, `75/75` `tests/test_*.py`, `./tests/verify.sh`, `./tests/verify-integration.sh`, `./tests/verify-search.sh`, `./tests/verify-eval.sh`.
- **Важно:** штатное включение PDF/OCR по умолчанию по-прежнему закрыто до независимой выборки D15 и приёмки E05 (этап 21).

## С чего начать

Последовательно выполнять задачи **этапа 20** ([plan/20-current-host.md](../20-current-host.md)):

1. `20.1` · Комплект встраивания контейнера (`deploy/profiles/`), выбор схемы каскада и переопределяемый клиентский SDK (`HostClient`, `IngestManifestBuilder`, `PolicyHook`, `ResultConsumer`).
2. `20.2` · Сквозная проверка независимого клиента (прямой файл, вложение, восстановление квитанции, `host.read`, повтор, отзыв, смена версии, исправления).
3. `20.3` · Боевой гибридный контур с прямыми адаптерами AGY и Codex CLI поверх маршрутизатора уверенности (`18.5`) и замера снижения эскалаций (`18.6`).
4. `20.4` · Сжатое хранение блоков `zstd1` (`D03`, `EXP-5`) в PostgreSQL с обратной совместимостью для `json1`.
5. `20.5` · SSRF-безопасный прямой HTTP (`D00`, `NT-01`–`NT-02`) в `crates/io/src/portal.rs`.
6. `20.6` · Боевые HTTPS-транспорты моделей и биллинг (`D00`, `D11`, `D14`, матрица `T-01`–`T-10`, сверка `USD-8`).
7. `20.7` · Русский (`ru_unaccent`), триграммный (`pg_trgm`) и числовой поиск (`observation_number`), перекрывающиеся окна, группировка `acquisition.source`/`tag` и граница мультитенантности.
8. `20.8` · Закрытие `D12` (регистрация расширений и повышение эпохи при откате политики).
9. `20.9` · Оптимизация БД для массового потока (`UNLOGGED`/партиционированный staging, `NOT VALID`, `#[serde(flatten)]`).
10. `20.10` · Полные эталонные слепки `reference-snapshot/1` (`silver → gold` с проверкой на сильной модели уровня Neon + `Decimal`/пиксельный аудит) и двухуровневый компаратор (код по координатам/топологии независимо от порядка блоков + агент-арбитр на серую зону).
11. `20.11` · Подключаемые предметные модули `D12` поверх БД: (а) **модуль смет** (500+ страниц, перепутанные страницы, отделённые шапки, несколько смет в одном файле — замена временных правил `benchmarks/estimates.py`), (б) **модуль анализа ТЗ** (поиск оборудования и техпараметров, синтез таблиц).

После закрытия этапа 20 перейти к **этапу 21** ([plan/21-todo-release.md](../21-todo-release.md), задачи `21.1`–`21.8`: чистая сборка, боевые лимиты D17/`cgroup v2`/backpressure, E14/EXP-1/E06/DR/crypto-shredding, G13, supply-chain/152-ФЗ/`proptest`/`insta`, закрытая приёмка D15 с Krippendorff α ≥ 0.800 / cluster bootstrap / Clopper-Pearson, телеметрия хостов и итоговое решение о выпуске).

## Обязательные правила и проверки

1. В начале и конце работы проверять `python3 -B ops/scratch.py status`. Все временные файлы хоста — только в локальном `tmp/` (`ops/scratch.py run` / `Scratch()`).
2. Не создавать корневой `reports/`, не возвращать `integrations/`, `engines/darkline/`, `research/`; разовые отчёты писать в `target/reports/`.
3. Не ломать границы из `tests/test_package_boundary.py` и не менять файлы из `schemas/SHA256SUMS` и `benchmarks/baseline/SHA256SUMS`.
4. Все новые ошибки Rust оформлять через `fasynthes_model::Error`.
5. Обязательные проверки после изменений: `cargo fmt --all --check`, `cargo clippy --locked --offline --workspace --all-targets --all-features -- -D warnings`, `./tests/verify.sh`, `python3 -B -m tests.check_repo`, `python3 -B -m tests.check_decisions`, `python3 -B -m unittest discover -s tests -p 'test_*.py'`, `sha256sum --quiet -c schemas/SHA256SUMS && (cd benchmarks/baseline && sha256sum --quiet -c SHA256SUMS)`.
