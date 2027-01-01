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

Перед дообучением и сравнением в бенчмарках действует отдельный гейт подтверждения человеком (`tools/learning/gold_dataset.py`, CLI `python3 -B -m tools.learning check-gold`):

- `filter_approved_gold()` (`tools/eval/snapshots.py`) и функции `load_approved_gold_for_eval()`, `load_approved_gold_for_training()`, `evaluate_gold_training_readiness()` допускают только слепки со статусом `gold_verified`, `human_verified == True`, непустым `reviewer` и явным `provenance.review_scope == "individual"`. Групповые решения и записи без указанного вида проверки не дают допуска.
- Любые машинные слепки всегда остаются `silver` (`human_verified: false`), а весь архив `corpus/snapshots/` (71 документ, 66 семейств) помечен `cohort: "validation"` и жёстко изолирован от обучения по `D15`.

## 3. Изолированное обучение ядра OCR (`tools/learning/isolate.py`, `train.py`)

Обучение запускается **только явно** в одном из двух изолированных контуров (базовые зависимости закреплены в [engines/learning/requirements-cpu.txt](../../engines/learning/requirements-cpu.txt); профильные наборы разделены на Контур A CPU — `engines/learning/requirements-contour-a.txt` и Контур B GPU — `engines/learning/requirements-contour-b-gpu.txt`; однокомандная установка CPU-рантайма в `target/learning/env` выполняется через `./engines/learning/setup_cpu_env.sh` с проверкой `python3 -B -m ops.doctor`, манифесты — в [engines/learning/README.md](../../engines/learning/README.md)):

- **Контур A (CPU `bwrap`, побитовый SHA-256):** `--unshare-all`, `--cap-drop ALL`, `--hostname sandbox`, `--die-with-parent`, `--new-session`, RO ФС, `OMP_NUM_THREADS=1`, `CUDA_VISIBLE_DEVICES=-1`. Обучает `MultiTaskCellCriticV2` (FP32) и `tsr_edges`; двойной прогон обязан дать идентичный SHA-256 артефакта (`verify_bit_exact_contour_a`).
- **Контур B (GPU `--network=none`, CDI):** `engines/learning/Dockerfile.train-gpu`, `CUBLAS_WORKSPACE_CONFIG=:4096:8`, `CUDNN_DETERMINISTIC=1`, `CTC_BACKWARD_DEVICE=cpu`, свежая **LoRA/DoRA от замороженной базы `v0`** (`r ∈ {8, 16}`, `rsLoRA`; последовательная LoRA-on-LoRA запрещена). Приёмка — provenance + двойной прогон с `ΔCER_dev ≤ 0.001`.
- **Анти-забывание и `Readiness Gate` (`tools/learning/readiness.py`):** Kish `DEFF` (`n_eff ≥ 30`), минимумы по тирам (`critic_v2`: ≥ 150 реальных из ≥ 15 семейств и ≥ 5 000 синтетики; `l1_lora`: ≥ 300 из ≥ 25; `vlm_lora`: ≥ 1 000 из ≥ 50), split `80/20` строго по `family_id`, replay `70–80%` синтетики с `m_max = 20`, `L2-SP`, `Canary Non-Forgetting` (200 строк, стоп при росте CER `> 0.2 п.п.`).

Платформа обучения в `tools/learning/` унифицирована поверх `TrainerRegistry`, `ModelFamilyPlugin` (`critic_v2` с реальными градиентами FiLM/`log_vars`, `tsr_edges`, `calibration` и явной заглушкой `l1_lora`), контракта [schemas/learning/v1/training-spec.json](../../schemas/learning/v1/training-spec.json) (`TrainingSpec v1`), общего модуля `cohort_guard.py`, цепочки `PromotionGate` и персистентного `PersistedRolloutManager` (сохранение `Registry.disabled` и tombstone-записей в `state.json`; мост `train → register → ModelBundleLoader → revoke` проверяется сквозными тестами).

Поддерживаемые ветки в `tools/learning/train.py` (устаревшие `lstmtraining` и 1-битная Keras CNN `32×112×1` удалены):

| Ветка | Движок и задача | Процедура | Артефакты и самоконтроль |
|---|---|---|---|
| `critic_v2` | **`MultiTaskCellCriticV2`** (`multitask-critic-v2`) | RGB `48×192×3` + `(y1, y2)` 1D-CNN + 16 мета-признаков + FiLM → 3 головы (калиброванная $T_A$ `p_err`, 8 дефектов, cross-check verifier). Лосс Kendall–Gal–Cipolla + Focal `γ=2` + `L2-SP` | `critic_v2.weights.bin`, `critic_v2.manifest.json`, `artifact.sha256`, `fingerprints.json`, `train_metrics.json` (побитовый SHA-256 в Контуре A) |
| `l1_lora` | **`PP-OCRv6` LoRA** (`pp-ocrv6-lora`) | Контракт Контура B (`r ∈ {8, 16}`, `rsLoRA`, `CTCLoss` на CPU/NRTR, строго от замороженной `v0`) | `lora_adapter.bin`, `provenance.json`, `fingerprints.json` (`ΔCER_dev ≤ 0.001`) |

Доменно-нейтральный генератор синтетики (`tools/learning/synthetic.py`) проверяет алфавит OFL/Apache-шрифтов (`osifont` исключён), ограничивает `InkBleed` в `[0.1, 0.3]` и принимает внешний `lexicon_provider` из `extensions/<name>/`. `Domain Gap Gate` (`tools/learning/domain_gap.py`) считает `KID`, `MMD²` и 5-fold `C2ST AUROC` на когорте `development` (`< 0.75` — пропуск, `> 0.95` — отказ).

## 4. Единый CLI, воспроизводимость и `Exact Unlearning` (`tools/learning/{repro,amendments,evaluate,pipeline,unlearning,__main__}.py`)

- **`repro.py`:** проверяет строгие пины `engines/learning/requirements-cpu.txt`, `engines/learning/SHA256SUMS`, `engines/paddle-ocr/SHA256SUMS`, `bwrap` и офлайн-аудит `.whl` (SHA-256, запрет `.pth` и `AGPL`/`GPL`/`SSPL`/`BSL`).
- **`unlearning.py`:** доказательный `Exact Unlearning` при `grant.revoked` (приближённые методы `GA`/`GD`/`KL`/`NPO`/`SCRUB`/`INFLUENCE` запрещены). Исключает целую `family_id` из `Authority.revoked_families()`, отключает всех потомков в DAG `Registry` до `v0`, увеличивает `catalog_epoch`, чистит производные кэши (`TRUNCATE fs.wrk_ocr_staging`) с сохранением оригиналов D13 `keep`, SLA `≤ 5 с` (`tenant-LoRA < 1 с`). Поддерживает семейный `SISA` (`S = 4..8, R = 4`) при `N ≥ 20 000`.
- **`offload.py`:** статгейт Холма–Бонферрони по 5 защищённым классам (`comma`, `minus`, `zero`, `unit`, `wrong_address`), `FWER ≤ 0.05`, блокировка выхода из `shadow` при `n_eff < 200`; `OffloadRolloutManager` (`shadow → canary_5 → canary_20 → promoted`) с маршрутизацией по `hash(family_id) mod 100` и автооткатом по SHA-256.
- **`amendments.py` / `evaluate.py` / `pipeline.py` / `__main__.py`:** `FileJournal` с поддержкой `family` и цепочкой SHA-256, `catalog_epoch` в `state.json`, единый CLI `python3 -B -m tools.learning {list-models,check-env,check-gold,export,train,evaluate,revoke,cycle}` (`critic_v2` / `tsr_edges` / `calibration` / `l1_lora`).
- В `tools/learning/store.py` и `adapters/ocr/engines/{worker,tess_profile}.py` все прямые вызовы `tempfile` заменены на `ops.scratch.Scratch`.

## 5. Content-addressed реестр моделей и отзыв гранта (`tools/learning/registry.py`)

`Registry` исключает плавающие теги вроде `latest`:

- Каждая модель адресуется неизменяемым `Version(engine, task, sha256_manifest)` с полями `contract`, `lineage`, `license`, `source`, `parents[]` и ссылкой на `run.dataset`.
- **`resolve(version)`** рекурсивно проверяет всю цепочку родителей, отсутствие циклов, статус `disabled`, права на датасет и SHA-256 файлов.
- **`choose(policy, operation, address, budget)`** проверяет допуск области (`region in budget['allow']`), режим размещения (`local` / `worker`), малый контракт (`operation`, `RGB8`, `memory_mib`, `cpu_ms`, `usd8`, `gpu = False`) **до** загрузки весов и выбирает маршрут в порядке `region → document → operation`.
- **`impacted(target, catalog)`** и **`impacted_by_family(family_ids, catalog)`** находят все модели (включая транзитивных потомков по графу `parents`), в обучении которых участвовал отозванный `grant`, `grant_id` или **целая `family_id`**, без повторного открытия изображений или весов.
- **`disable(target, catalog)`** и **`rollback(version, catalog)`** отключают затронутые версии в реестре и рекурсивно обходят DAG до ближайшего чистого предка (`v0`).
- Перед назначением `admission` реестр проверяет каждую строку и разделение семейств по когортам. Реальная строка без признака проверки, с неизвестным статусом или с отзывом блокирует весь набор. Единственная заявленная когорта может заполнить пропуск в строке. Явное расхождение с манифестом блокирует допуск.
- Только синтетика получает `synthetic-shadow`. Для реальных строк машинная отметка или сводный признак участия модели ограничивает допуск уровнем `model-silver-shadow`. При явной двусторонней проверке доступен `reviewed-shadow`, при подтверждении человеком всех реальных строк — `human-gold-reviewed`. Для эталона со статусом `gold_verified` обязательно личное подтверждение конкретного файла с указанием проверившего.

Для `tsr_edges` манифест задаёт файл образцов (по умолчанию `samples.json`) и обязательный `samples_sha256`. Поле `rows` запрещено. Тренер вычисляет допуск по обеим коллекциям `edges` и `fusion` из проверенного файла и сохраняет его вместе с моделью. Реальные образцы должны сохранить решение о проверке исходного файла. Экспортёр переносит отметку личной проверки и хеш идентификатора проверившего, а машинные образцы сохраняют `silver`. Старые наборы без этих сведений нужно заново экспортировать из проверенных источников.

Для каждого семейства разрешена одна пара `(cohort, split)`. Имена `family_id` и `family` в одной строке должны совпадать. Если `split` отсутствует, используется `train`. Выборка `validation` не участвует в подборе весов TSR.

## 6. Gradual Offloading и калибровка порогов

После выпуска новой версии модели качество сравнивается на `validation` без затрагивания `holdout D15`:

- **`evaluate_offloading` / `measure_cascade_offloading` (`tools/learning/offload.py`):** считает `accuracy_delta`, `offload_reduction_pp` (снижение доли эскалаций в `CascadeReport` / `HybridExecutionReport`). Допуск (`admitted = True`) требует одновременно `accuracy_delta >= min_accuracy_delta` и `tuned_wrong_address <= max_wrong_address` (по умолчанию `0`).
- **`Mondrian Cluster-LTT` (`adapters/ocr/cascade/calibration.py`):** подбирает порог `λ` по стратам `(modality, criticality)` под целевой риск `α` (строгое `c > λ`); сертификаты и переходы дрейфа `e-CUSUM` хранятся в `fs.pol_stratum_certificate` (миграция `013`). При недостаточном числе семейств возвращает fail-closed.

## 7. Обучение предметных модулей `D12` (`extensions/`)

Предметные модули не разделяют веса с общим OCR ядра и хранят собственные `model.json` + опциональный `weights_dir`:

- **Обязательный барьер `D15`:** методы `tune()` и функции экспорта датасета вызывают `guard_domain_training_cohort(examples)` из `adapters/extensions/base.py` (допускаются только `train`/`development`/`synthetic`, конфликты по `family_id` отклоняются).
- **`extensions/estimates/engine/ml_stack.py` + `training/`:** безрегулярный 4-слойный стек (`OnnxTextEncoder` из `adapters.extensions.embeddings`, `LightGbmColumnClassifier`, `RowTypeViterbiCrf`, `CachedSchemaInducer`) и линейные головы в `training/` под охраной `D15`.
- **`extensions/tz/engine/`:** `tune()` пополняет словари `equipment_tokens` и `unit_to_parameter` и пересобирает `AhoCorasickMatcher` (`aho_dfa.py`); `gliner_grounded.py` реализует fail-closed `GroundedVerifier`.
- **`extensions/procurement_reconcile/`:** композитная 2-стадийная сверка поверх нейтрального `adapters.extensions.embeddings`.

## 8. Выделенное хранилище `learning/` и схемы датасетов (`schemas/learning/v1/`)

Долгоживущее состояние обучения отделено от сборочного каталога Rust `target/` и вынесено в корневую папку **`learning/`** (вне Git, переопределяется через `UNIDOCK_LEARNING_ROOT`), а пересобираемый Python venv (`2.0 GiB`) остаётся в `target/learning/env/` (`UNIDOCK_LEARNING_ENV`):

```text
learning/
  layout.json                    # Манифест (learning-storage-layout/1)
  state.json, backup-state.json  # Эпохи каталога/бэкапов и Exact Unlearning
  cohorts/development/           # Источник правды D15 (snapshots/*.gz, unpacked/)
  cohorts/sourcing/              # Журналы подбора кандидатов
  models/<family_id>/            # Веса, манифесты и локальные backups/ модели
  datasets/<family_id>/          # Датасеты по схеме семейства + dataset-envelope/1
  workspace/                     # Единый Registry и состояние экспериментов
  backups/                       # Общие переносимые бэкапы (tar.gz)
  cache/synthetic/, cache/bundles/ # Перегенерируемый кэш (вне бэкапа по умолчанию)
```

Все контракты хранения закреплены в `schemas/learning/v1/`:
- общая структура рабочего каталога — [storage-layout.json](../../schemas/learning/v1/storage-layout.json) (`learning-storage-layout/1`);
- общая D15-обёртка датасета — [dataset-envelope.json](../../schemas/learning/v1/dataset-envelope.json) (`learning-dataset-envelope/1`, запрещает `validation`/`holdout`);
- схемы хранения по семействам моделей (`TrainerRegistry` → `ModelFamilySpec.dataset_storage_schema`):
  - `critic_v2` → [datasets/critic-v2.json](../../schemas/learning/v1/datasets/critic-v2.json) (дедуплицированные по SHA-256 `RGB8`-кропы, `tar.gz` / `directory`);
  - `tsr_edges` → [datasets/tsr-edges.json](../../schemas/learning/v1/datasets/tsr-edges.json) (14-признаковые записи `jsonl.gz`, **без кропов**);
  - `calibration` → [datasets/calibration.json](../../schemas/learning/v1/datasets/calibration.json) (стратифицированные наблюдения `jsonl.gz`, **без кропов**);
  - `l1_lora` → [datasets/l1-lora.json](../../schemas/learning/v1/datasets/l1-lora.json) (шардированные пары `(crop, gold_text)` от замороженной `v0`, `allow_lora_on_lora: false`).

Команды инициализации и проверки:
```bash
python3 -B -m tools.learning init-layout
python3 -B -m tools.learning check-layout
```

**Политика кропов и сжатия:** в продакшене нужны только веса моделей (десятки КБ). Кропы требуются только во время обучения визуальных семейств (`critic_v2`, `l1_lora`), дедуплицируются по SHA-256 и хранятся в перегенерируемых `cache/` / датасетах (синтетика `learning/cache/synthetic/` не попадает в бэкап без явного `--include-cache`). Снимки хранятся в `gzip` (`.snapshot.json.gz`), архивы бэкапов — в детерминированном `tar.gz`.

## 9. Переносимый бэкап и перенос обучений (`tools/learning/backup.py`)

Для переноса обученных весов и/или датасетов между машинами без повторного обучения используется детерминированный `tar.gz`-архив с манифестом [schemas/learning/v1/backup-manifest.json](../../schemas/learning/v1/backup-manifest.json) (`learning-backup-manifest/1`, поддерживает `scope: "all" | "model-family"` и `model_family`):

```bash
# Общие бэкапы (по умолчанию пишутся в learning/backups/)
python3 -B -m tools.learning backup create --profile weights-only
python3 -B -m tools.learning backup create --profile full-learning  # добавь --include-cache для synthetic/

# Бэкап отдельного семейства (по умолчанию в learning/models/<family>/backups/)
python3 -B -m tools.learning backup create --profile weights-only --model-family critic_v2
python3 -B -m tools.learning backup create --profile full-learning --model-family critic_v2

# Быстрая проверка манифеста, безопасности и всех SHA-256 без распаковки
python3 -B -m tools.learning backup inspect learning/backups/weights-only-<TS>.tar.gz

# Безопасное восстановление (сначала dry-run, затем применение)
python3 -B -m tools.learning backup restore learning/backups/weights-only-<TS>.tar.gz --dry-run
python3 -B -m tools.learning backup restore learning/backups/weights-only-<TS>.tar.gz
# Контролируемый обход anti-downgrade (обязателен --reason, пишется в restore-audit.jsonl)
python3 -B -m tools.learning backup restore learning/backups/weights-only-<TS>.tar.gz --allow-downgrade --reason "rollback reason"
```

Ключевые гарантии (`BackupPolicy` / `RestorePolicy` в `tools/learning/backup.py`, архивный слой в `tools/learning/backup_archive.py`, состояния и откат в `tools/learning/backup_state.py`):

- **Anti-downgrade (fail-closed):** сравнение `catalog_epoch`, `backup_epoch` и UTC `created_at` целевого каталога и архива; попытка распаковать более старый архив отклоняется с ошибкой `downgrade_blocked`.
- **Exact Unlearning (`union`):** при восстановлении выполняется строгое объединение `revoked_families` целевой машины и архива (записывается в `backup-state.json`, `ws-dev/state.json` и `dev-bundle/journal.jsonl`), отозванные семейства не воскрешаются.
- **Изоляция когорт `D15`:** проверка `cohort_guard.guard_validation_disjoint` против read-only `corpus/snapshots/`.
- **Безопасность и атомарность:** временные файлы строго в `tmp/` через `ops/scratch.py`, запрет ZipSlip/traversal/symlink/архивных бомб, полная проверка SHA-256 до замены, локальная откатная копия `.pre-restore-backups/<timestamp>/` и автоматический откат при сбое.

Текущий статус: контур `tools/learning/` проверен на когорте `development` (`admission=reviewed-shadow`) для актуальных веток **`critic_v2`** (`MultiTaskCellCriticV2` FP32 в Контуре A CPU `bwrap` с побитовым SHA-256) и **`l1_lora`** (`PP-OCRv6` LoRA от `v0`), с подтверждённым `Exact Unlearning` откатом по `family_id`. Устаревшие ветки `Keras/LiteRT` и `Tesseract lstmtraining` удалены. Промышленное включение штатного PDF/OCR остаётся закрытым до независимой выборки `D15` ([backlog/d15-independent-acceptance](../../backlog/d15-independent-acceptance/README.md)).
