# Контуры обучения и Gradual Offloading

[Хранение сложных структур](document-representation.md) · [Процессы и механики](runtime-mechanics.md) · [Предметные модули (D12)](../architecture/domain-modules.md) · [Оценка и приёмка (D10/D15)](evaluation-protocol.md)

В `unidock` есть **два полностью независимых контура обучения**: (1) общее качество чтения/критика OCR внутри ядра (`tools/learning/`) и (2) обучение словарей и лёгких классификаторов автономных предметных модулей `D12` (`extensions/<name>/`). Рабочее чтение документов **никогда** не запускает обучение.

## 1. Разделение проверки исправления и права на обучение

```mermaid
flowchart LR
    I["pol_finding (issue)"] --> A["rev_amendment\n(append-only)"]
    A --> R["rev_review_action\n(reporter != reviewer, fixed)"]
    A --> P["rev_training_permission\n(grant_id, purpose, processor, expires)"]
    PR["rev_provenance\n(sha, family, cohort)"] --> V["fs.eligible_amendment"]
    R --> V
    P --> V
    RV["rev_training_revocation\n(отзыв grant_id)"] -.->|"исключает"| V
    V --> E["Authority.export\n(SHA-256 манифест, train/validation)"]
    E --> BW["Песочница bwrap\n(CPU-only, без сети)"]
    BW --> REG["Registry\n(content-addressed Version)"]
```

В миграции `migrations/pg19/006_rev.sql` доступ к обучению строится по принципу **fail-closed** (отсутствие записи о происхождении или разрешении запрещает обучение):

- **`rev_amendment`:** неизменяемая запись предложения исправления, привязанная к конкретным `(job, item)` и `method`.
- **`rev_review_action`:** append-only журнал решений (`checking` / `blocked` / `fixed` / `dismissed` / `withdrawn`), уникальные индексы `one_decision` и `one_withdrawal`, обязательное правило `reporter ≠ reviewer`.
- **`rev_provenance`:** закрепляет `(sha → family, cohort)`, где `cohort ∈ {'synthetic', 'development', 'regression', 'evaluation', 'unknown'}`.
- **`rev_training_permission` / `rev_training_revocation`:** отдельное срочное разрешение на `(issue, purpose, processor)` с возможностью мгновенного отзыва.
- **SQL-представление `fs.eligible_amendment`:** автоматически исключает пример, если:
  - нет решения `fixed` от зарегистрированного в `rev_reviewer` ревьюера (`reporter ≠ actor`);
  - разрешение отозвано или истёк `expires`;
  - для `kind = 'consumer'` нарушено правило `purpose = source` (и `purpose ≠ 'general'`);
  - отсутствует `rev_provenance`, отозван путь (`NOT path_ok(rev)`), или **любой другой файл той же `family`** находится вне `('synthetic', 'development')`.

## 2. Изоляция когорт `D15` и экспорт набора (`tools/learning/selection.py`)

Класс `Authority` выполняет дополнительную проверку поверх файлового хранилища перед запуском воркера:

- **`partition(origins)`:** гарантирует, что вся семья `family` (версии, копии, шаблонные родственники) принадлежит ровно одной паре `(cohort, split)`.
- **`check()` и `recheck()`:** заново сверяет подпись `proof`, отсутствие `grant.revoked`, срок действия (через внедряемый `clock`), принадлежность `origin["cohort"]` к разрешённому множеству (`synthetic`/`development`), целостность исходного PNG и SHA-256 вырезки (`crop_sha`).
- **`export()`:** атомарно публикует каталог датасета с `manifest.json` (`v = 1`, `purpose`, `processor`, `cohorts`, `rows` с `grant_id`, `seed = 20261224`) и SHA-256 каждого PNG-фрагмента. Неподходящие записи не валят выгрузку, а учитываются в счётчике `skipped`.

Для защиты от утечки в отчётах и при дообучении `tools/learning/offload.py` предоставляет `validate_training_cohort(origins)` (`ALLOWED = {'synthetic', 'development'}`, `PROTECTED = {'regression', 'evaluation', 'unknown'}`).

## 3. Изолированное обучение ядра OCR (`tools/learning/isolate.py`, `train.py`)

Обучение запускается **только явно** внутри песочницы `bwrap` (зависимости закреплены в [engines/learning/requirements.txt](../../engines/learning/requirements.txt)):

- `--unshare-all`, `--cap-drop ALL`, `--hostname sandbox`, `--die-with-parent`, `--new-session`;
- перед запуском `bwrap` функция `train(..., *, authority)` повторно вызывает `authority.open(dataset)` и сверяет `processor` и наличие `split == 'train'`;
- read-only бинды `/usr`, `/env`, `/data`, `train.py`, `features.py`; запись разрешена только в `/out`;
- строго **CPU-only и 1 поток**: `CUDA_VISIBLE_DEVICES=-1`, `OMP_NUM_THREADS=1`, `OPENBLAS_NUM_THREADS=1`, `TF_NUM_INTRAOP_THREADS=1`, `TF_NUM_INTEROP_THREADS=1`, фиксированный `SEED = 20261224`, `tf.config.experimental.enable_op_determinism()`;
- учёт ресурсов (`wall_s`, `cpu_s`, `peak_kib`, `usd8 = 0`, `hardware_cost = None`).

Две поддерживаемые ветки в `tools/learning/train.py`:

| Ветка | Движок и задача | Процедура | Артефакты и самоконтроль |
|---|---|---|---|
| `numbers` | **Tesseract 5 LSTM** (`tesseract-numbers`) | `combine_tessdata -e` извлекает `numbers.lstm` из базового `rus.traineddata`; проверенный по SHA-256 `tesstrain/generate_line_box.py` (`BOX_SHA`) строит `.box`; `tesseract --psm 7 lstm.train` создаёт `.lstmf`; `lstmtraining --continue_from numbers.lstm --max_iterations 160 --learning_rate 0.0001 --sequential_training` | `numbers.traineddata` и квантизованный `integer.traineddata` (`--convert_to_int`); ошибка `no LSTM change`, если веса не изменились |
| `comma` | **Keras → LiteRT** (`keras-comma`) | CNN на тензорах `(32, 112, 1)`: `Conv2D(8, 3)` → `MaxPool` → `Conv2D(12, 3)` → `MaxPool` → `Flatten` → `Dense(24)` → `Dense(1, sigmoid)`, `adam` + `binary_crossentropy`, 24 эпохи по 12 батчей | `initial.keras`, `checkpoint.keras`, `inference.keras`, `comma.tflite` (для Уровня 2 каскада) и `fingerprints.json`; ошибка `no Keras change`, если отпечаток весов не изменился |

## 4. Единый CLI, воспроизводимость и пакет проверенных исправлений (`tools/learning/{repro,amendments,evaluate,pipeline,__main__}.py`)

- **`repro.py` и `engines/tesseract/build.sh --check`:** проверяют все 47 закреплённых CPU-зависимостей `engines/learning/requirements.txt` (по PEP 503 без требования `pip`), синтаксис `build.sh`, все 10 хэшей `engines/tesseract/control.lock`, `best.lock`, SHA-256 `tesstrain/generate_line_box.py` (`BOX_SHA`) и работу `bwrap`.
- **`amendments.py`:** `FileJournal` реализует append-only JSONL-журнал отзывов с цепочкой SHA-256 (`prev`, `event`, `digest`); `load_amendment_bundle()` загружает выгрузку проверенных исправлений (`development`/`synthetic`) с проверкой непересечения семейств между `train` и `validation`.
- **`evaluate.py`:** прогоняет базовую и дообученную модели через `bwrap` (`litert` или `tesseract`), пропускает калиброванные чтения через `CascadeRouter` (`CPU_HYBRID_AGENT`) и вычисляет `measure_cascade_offloading`.
- **`pipeline.py` и `__main__.py`:** единый CLI `python3 -B -m tools.learning {check-env,export,train,evaluate,revoke,cycle}` без привязки к синтетическим данным; поддерживается атомарное состояние `state.json` и флаг `--verify-rollback`.
- В `isolate.py` путь по умолчанию к Tesseract выровнен на `target/e05/tess/usr` (с `resolve_runtime_paths`), в `train.py` исправлено разбиение на батчи для небольших наборов проверенных исправлений (`max(1, min(12, len(y)))`).

## 5. Content-addressed реестр моделей и отзыв гранта (`tools/learning/registry.py`)

`Registry` исключает плавающие теги вроде `latest`:

- Каждая модель адресуется неизменяемым `Version(engine, task, sha256_manifest)` с полями `contract`, `lineage`, `license`, `source`, `parents[]` и ссылкой на `run.dataset`.
- **`resolve(version)`** рекурсивно проверяет всю цепочку родителей, отсутствие циклов, статус `disabled`, права на датасет и SHA-256 файлов.
- **`choose(policy, operation, address, budget)`** проверяет допуск области (`region in budget['allow']`), режим размещения (`local` / `worker`), малый контракт (`operation`, `RGB8`, `memory_mib`, `cpu_ms`, `usd8`, `gpu = False`) **до** загрузки весов и выбирает маршрут в порядке `region → document → operation`.
- **`impacted(grant, catalog)`** находит все модели (включая потомков по графу `parents`), в обучении которых участвовал отозванный `grant` (по `grant` или SQL `grant_id`), без повторного открытия изображений или весов.
- **`disable(grant, catalog)`** и **`rollback(version, catalog)`** отключают затронутые версии в реестре и выбирают первого безопасного родителя, проходящего `resolve()`.
- Допуск `admission` выводится из фактических когорт манифеста: `synthetic-shadow` (только `synthetic`) или `reviewed-shadow` (с `development`).

## 6. Gradual Offloading и калибровка порогов

После выпуска новой версии модели качество сравнивается на `validation` без затрагивания `holdout D15`:

- **`evaluate_offloading` / `measure_cascade_offloading` (`tools/learning/offload.py`):** считает `accuracy_delta`, `offload_reduction_pp` (снижение доли эскалаций в `CascadeReport` / `HybridExecutionReport`). Допуск (`admitted = True`) требует одновременно `accuracy_delta >= min_accuracy_delta` и `tuned_wrong_address <= max_wrong_address` (по умолчанию `0`).
- **`ConformalCalibrator` (`adapters/ocr/cascade/confidence.py`):** подбирает порог `λ` под целевой риск `α` (по умолчанию `0.02`); при недостаточной калибровочной выборке возвращает `λ = 1.0` (fail-closed, все спорные ячейки идут на проверку).

## 7. Обучение предметных модулей `D12` (`extensions/`)

Предметные модули не разделяют веса с общим OCR ядра и хранят собственные `model.json` + опциональный `weights_dir`:

- **Обязательный барьер `D15`:** методы `tune()` и функции экспорта датасета вызывают `guard_domain_training_cohort(examples)` из `adapters/extensions/base.py` (допускаются только `train`/`development`/`synthetic`, конфликты по `family_id` отклоняются).
- **`extensions/estimates/training/`:**
  - `classifiers.py` — посимвольная токенизация (`ё→е`, униграммы и биграммы, без `re`) и три сериализуемые линейные головы `LinearMultiClassHead` (averaged perceptron): `column_role_classifier`, `row_type_classifier`, `total_kind_classifier`, веса сохраняются в `model.json` либо отдельно в `weights_dir` через `weights.py` (с проверкой SHA-256).
  - `dataset.py` — `export_training_dataset()` выгружает разделы `columns.jsonl`, `rows.jsonl`, `totals.jsonl` и `dataset_manifest.json` с SHA-256 и списком `families`.
- **`extensions/tz/engine/extractor.py`:** `tune()` пополняет словари `equipment_tokens` и `unit_to_parameter` в версионируемом артефакте `DomainModelArtifact`.

Текущий статус: контур `tools/learning/` проверен сквозным циклом `python3 -B -m tools.learning cycle --verify-rollback` на когорте `development` (`admission=reviewed-shadow`) для обеих веток — `comma` (Keras 3.16 → LiteRT 2.0.3: `accuracy_delta=+0.50`, `offload_reduction_pp=+100.0`, `tuned_wrong_address=0`, `wall_s=2.22s`) и `numbers` (Tesseract 5.3.4 LSTM на float `tessdata_best`: `accuracy_delta=0.0`, `pair_accuracy=1.0`, `tuned_wrong_address=0`, `wall_s=6.43s`), с подтверждённым откатом к базовой версии после отзыва гранта. Промышленное включение штатного PDF/OCR остаётся закрытым до независимой выборки `D15` ([backlog/d15-independent-acceptance](../../backlog/d15-independent-acceptance/README.md)).
