# Эталонные слепки полного синтеза корпуса (`corpus/snapshots/`)

Этот каталог хранит сжатые (детерминированный gzip `mtime=0`) полные слепки `reference-snapshot/1` ([schemas/eval/v1/reference-snapshot.json](../../schemas/eval/v1/reference-snapshot.json)) для всех **71** входного документа регрессионного корпуса ([corpus/archive/](../archive/)).

## Жизненный цикл (строгое правило подтверждения человеком)

- **Все автоматически собранные слепки (`reader-worker`, `agy-neon`, `codex-tera`, локальный OCR) ВСЕГДА имеют статус `silver`**, `provenance.human_verified: false` и `provenance.reviewer: null`.
- Автоматическое присвоение `gold_verified` машиной **запрещено**.
- Переход **`silver → gold_verified`** выполняется **только явным действием человека** через CLI `approve` или нейтральные API `/v1/review/*` и `/v1/control/*` (`adapters/host/review/`) из независимого desktop GUI-клиента [apps/client](../../apps/client/README.md).
- В обучение/калибровку допускаются **только** слепки с `status == "gold_verified"` и `human_verified == true` (`filter_approved_gold()` в [tools/eval/snapshots.py](../../tools/eval/snapshots.py) и гейт [tools/learning/gold_dataset.py](../../tools/learning/gold_dataset.py), CLI `python3 -B -m tools.learning check-gold`), при этом весь регрессионный корпус помечен `cohort: "validation"` (D15: никогда не входит в обучение).

## Структура

- `common/<CODE>.snapshot.json.gz` — 20 общих/синтетических документов корпуса.
- `estimates/<CODE>.snapshot.json.gz` — 51 документ сметного и негативного корпуса.
- `SHA256SUMS` — контрольные суммы всех 71 сжатого файла (проверяются в [tests/check_repo.py](../../tests/check_repo.py) и [tests/unit/test_corpus_snapshots.py](../../tests/unit/test_corpus_snapshots.py)).

## Происхождение

- **57 нативных/офисных документов:** `reader-worker` (`reader/1`) в [benchmarks/corpus/snapshot_native.py](../../benchmarks/corpus/snapshot_native.py).
- **14 визуальных документов (13 PDF / 34 страницы + 1 JPG):** единый конфиг-слой `AgentFacade` ([adapters/providers/facade.py](../../adapters/providers/facade.py)) + `MediaArtifact` по схеме [schemas/eval/v1/visual-page.json](../../schemas/eval/v1/visual-page.json) и профилям из [deploy/tools.example.json](../../deploy/tools.example.json) (`agy-neon`, `codex-tera`, `agy-helium` и др.).

## Команды

```bash
# Запустить локальный сервер нейтральных API /v1/review/* и /v1/control/*
python3 -B -m adapters.host.review --port 8765

# Запустить основной независимый desktop GUI-клиент (apps/client)
cd apps/client && cargo run -- --api http://127.0.0.1:8765 --reviewer "name"

# Проверить готовность gold_verified-набора перед обучением/бенчмарками
python3 -B -m tools.learning check-gold

# Проверить целостность SHA256SUMS, схему и 1-в-1 покрытие 71 документа
python3 -B -m benchmarks.corpus.synthesize verify

# Пересобрать визуальные слепки через любой настроенный профиль tools-config/2
python3 -B ops/scratch.py run python3 -B -m benchmarks.corpus.synthesize build --only-visual --profile agy-neon --page-workers 4

# Явно утвердить слепок человеком (silver -> gold_verified)
python3 -B -m benchmarks.corpus.synthesize approve MIX-PDF-001 --reviewer "name"

# Матрица комбинаций OCR × агент-профиль (dry-run)
python3 -B -m benchmarks.ocr.matrix --dry-run

# Аудит текущего локального синтеза против слепков (TwoLevelComparator)
python3 -B ops/scratch.py run python3 -B -m benchmarks.corpus.synthesize audit
```
