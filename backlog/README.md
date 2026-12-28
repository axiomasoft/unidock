# Бэклог задач unidock

[Документация](../docs/README.md) · [Сводка готовности](../docs/reference/readiness.md) · [Стандарт структуры](../docs/architecture/repo-standard.md)

Каждая открытая задача ведётся в отдельном каталоге `backlog/{slug}/` (`kebab-case`) с обязательным файлом `README.md` (цель, контекст, архитектурные решения, объём работ, критерии приёмки и чеклист `- [ ]`). После завершения и проверки задача удаляется (история сохраняется в Git).

> **Завершённые волны (1–5), `T19`, `T21`, `T17`, `T18` и `T16`:** все 13 инженерных задач (`core-concurrency-sandbox-verification`, `document-ir-pg19-evolution`, `pdf-internals-gatekeeper-render-sandbox`, `spreadsheets-formulas-core-neutrality`, `scan-geometry-reversible-pipeline`, `hybrid-table-structure-recognition`, `multipage-stitching-and-pss`, `local-ml-ocr-and-exact-unlearning`, `blind-first-vlm-cascade-and-routing`, `global-math-verification-solver`, `calibrated-uncertainty-clustered-ltt-drift`, `domain-modules-v2-isolation-extraction`, `synthetic-chaos-benchmark-and-eval-hardening`), а также `local-ocr-convergence-and-training` (`T19`), `core-architecture-and-extensibility-audit` (`T21`), `host-integration-protocol-hardening` (`T17`), `estimates-extension-parity` (`T18`) и `e14-physical-deletion-signoff` (`T16` — `quint` 7/7, `sudo ./ops/verify_dm_flakey.sh`, DR/crypto-shredding и операционная подпись владельца `D13` от `2026-12-27`, fail-closed дефолт `keep` сохранён) выполнены, прошли проверки и удалены из рабочего дерева (полная история — в Git).

## Порядок выполнения по сессиям

Перед стартом любой сессии проверьте состояние окружения: `python3 -B -m ops.doctor` и `python3 -B -m tests.check_repo`.

| Сессия | Задача | Трек | Цель сессии | Предусловие / вход |
|---|---|---|---|---|
| **Сессия 3** *(следующая)* | [`parsing-engines-quality-and-document-tuning`](parsing-engines-quality-and-document-tuning/README.md) (`T22`) | Документы + движки | Проработка сложных документов, шлифовка Office/PDF/OCR/TSR/Geometry/Assembly, рост точности ONNX-голосов и 100%-точного консенсуса, подключение `MultiTaskCellCriticV2`/`tsr_edges` через `ModelBundleLoader` при `wrong_address == 0` | Завершён PR #2 и синхронизированы проверки |
| **Сопутствующий трек** | [`studio-usability-and-ssr002-triage`](studio-usability-and-ssr002-triage/README.md) (`T24`) | UX Studio + Triage | Полноэкранная таблица документов, горизонтальные фильтры, детальный просмотр, понятный русский UX без жаргона, предпросмотр/открытие Excel и разбор `FAIL` на `EST-PDF-SSR-002` | `ci-ok` зелёный на `057576c` |
| **Сопутствующий трек** | [`ci-quality-gates-greenup`](ci-quality-gates-greenup/README.md) (`T23`) | CI + Supply Chain | Green-up `python-quality` (`ruff`/`mypy`), `pip-audit` CVEs, `RUSTSEC-2026-0724` (`zbus` в `apps/client`), `hadolint DL3008` до 100% зелёного `ci-ok` | Параллельно с `T22` |
| **Сессия 4** | [`hard-case-mining-and-local-model-training`](hard-case-mining-and-local-model-training/README.md) (`T20`) | Данные + дообучение | Завершить ручное утверждение `gold_verified` для `development`-семейств (`check-gold` → `ready: true`) и полную матрицу `benchmarks/ocr/matrix.py` поверх дошлифованных движков `T22` | 57 семейств в `dev-cohort/` собраны; доработка ручного `gold_verified` |
| **Сессия 5** *(отложено)* | [`gpu-hybrid-qualification`](gpu-hybrid-qualification/README.md) (`T14`) | Квалификация GPU / HTTPS | Натурная аттестация `engines/vlm-gpu/` (`PaddleOCR-VL-1.6/1.8` + `Qwen3-VL-4B/8B-Instruct`) на дискретном GPU-узле, живая приёмка `E08` (`USD-8`, `08006`), TCO-замер, кросс-семейность | Внешний GPU-узел и/или живой HTTPS-канал (по решению владельца отложено) |
| **Сессия 6** | [`d15-independent-acceptance`](d15-independent-acceptance/README.md) (`T15`) | Финальная приёмка | Закрытые 60+ семейств по Нейману, 4-канальный `α`, `CR-StratPPI++`/`E-Process`, `release-quality-passport/1`, допуск `E05` | Завершены `T22`, `T20` и `T14` |

## Граф зависимостей

```mermaid
flowchart TD
    T22["T22: parsing-engines-quality-and-document-tuning (Сессия 3)"]
    T23["T23: ci-quality-gates-greenup (сопутствующий трек)"]
    T20["T20: hard-case-mining-and-local-model-training (Сессия 4)"]
    T14["T14: gpu-hybrid-qualification (Сессия 5, отложено)"]
    T15["T15: d15-independent-acceptance (Сессия 6)"]
    T22 --> T20
    T20 --> T15
    T14 --> T15
```

## Открытые задачи (6 задач)

| Задача | Сессия | Зависит от | Ключевой результат |
|---|---|---|---|
| [studio-usability-and-ssr002-triage](studio-usability-and-ssr002-triage/README.md) | Сопутствующий трек *(следующая)* | — | Master–Detail UX `unidock Studio` (полноэкранная таблица + фильтры + детальная страница + понятный русский язык), проверка открытия Excel и разбор `FAIL` на `EST-PDF-SSR-002` |
| [parsing-engines-quality-and-document-tuning](parsing-engines-quality-and-document-tuning/README.md) | 3 *(следующая)* | — | Снижение `missing_blocks`/`critical_mismatches`/`topology_diffs`, рост точности ONNX-голосов и 100%-точного двуголосного консенсуса, интеграция `MultiTaskCellCriticV2` через `ModelBundleLoader` при `wrong_address == 0` |
| [ci-quality-gates-greenup](ci-quality-gates-greenup/README.md) | Сопутствующий трек | — | Полностью зелёный `ci-ok` (`ruff`/`mypy`, `pip-audit`, `zbus` в `apps/client`, `hadolint DL3008`) без ослабления проверок |
| [hard-case-mining-and-local-model-training](hard-case-mining-and-local-model-training/README.md) | 4 | `parsing-engines-quality-and-document-tuning` | Ручное `gold_verified` для `development`-семейств, `check-gold` → `ready: true`, полная матрица `benchmarks/ocr/matrix.py` и `Gradual Offloading` при `wrong_address == 0` |
| [gpu-hybrid-qualification](gpu-hybrid-qualification/README.md) | 5 *(отложено)* | — | Натурная аттестация `engines/vlm-gpu/` (`PaddleOCR-VL-1.6/1.8` + `Qwen3-VL-4B/8B-Instruct`), живая приёмка `E08` (`USD-8`, `08006`), TCO-замер, кросс-семейность |
| [d15-independent-acceptance](d15-independent-acceptance/README.md) | 6 | `hard-case-mining-and-local-model-training`, `gpu-hybrid-qualification` | Закрытые 60+ семейств по Нейману (`25–30%` слепое ядро + кросс-семейный `silver` + приманки), 4-канальный `α`, `CR-StratPPI++`/`E-Process`, `release-quality-passport/1`, допуск `E05` |
