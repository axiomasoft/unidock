# Бэклог задач unidock

[Документация](../docs/README.md) · [Сводка готовности](../docs/reference/readiness.md) · [Стандарт структуры](../docs/architecture/repo-standard.md)

Каждая открытая задача ведётся в отдельном каталоге `backlog/{slug}/` (`kebab-case`) с обязательным файлом `README.md` (цель, контекст, архитектурные решения, объём работ, критерии приёмки и чеклист `- [ ]`). После завершения и проверки задача удаляется (история сохраняется в Git).

> **Завершённые волны (1–5) и Сессия 1 (`T19`):** все 13 инженерных задач (`core-concurrency-sandbox-verification`, `document-ir-pg19-evolution`, `pdf-internals-gatekeeper-render-sandbox`, `spreadsheets-formulas-core-neutrality`, `scan-geometry-reversible-pipeline`, `hybrid-table-structure-recognition`, `multipage-stitching-and-pss`, `local-ml-ocr-and-exact-unlearning`, `blind-first-vlm-cascade-and-routing`, `global-math-verification-solver`, `calibrated-uncertainty-clustered-ltt-drift`, `domain-modules-v2-isolation-extraction`, `synthetic-chaos-benchmark-and-eval-hardening`) и `local-ocr-convergence-and-training` (`T19`) выполнены, прошли аудит архитектуры и границ пакетов и удалены из рабочего дерева (полная история — в Git).

## Порядок выполнения по сессиям

Перед стартом любой сессии проверьте состояние окружения: `python3 -B -m ops.doctor` и `python3 -B -m tests.check_repo`.

| Сессия | Задача | Трек | Цель сессии | Предусловие / вход |
|---|---|---|---|---|
| **Сессия 2** *(следующая, наивысший приоритет)* | [`core-architecture-and-extensibility-audit`](core-architecture-and-extensibility-audit/README.md) (`T21`) | Архитектура ядра | Полный рефакторинг по аудиту `Gemini Neon (XHigh)` + закрытие 4 регрессий `iter7`: синхронизация контракта Python ↔ Rust OCR, замыкание `method.lock`, `adapters/common/`, реестры (`GridFilterPipeline`, `SymbolProbeRegistry`, `RetryTriggerRegistry`, `ReadingArbiter`, `SealPipeline`), перенос сборки из `benchmarks/`, фикс `scoring.py`/`matrix.py`/`dev_cohort.py` и 7 AST-ворот | Аудит `Gemini Neon (XHigh)` + `iter7` |
| **Сессия 3** | [`hard-case-mining-and-local-model-training`](hard-case-mining-and-local-model-training/README.md) (`T20`) | Данные + дообучение | Сбор ≥ 15 (рек. 30) новых сложных семейств в `target/learning/dev-cohort/` (изолированно от 66 семейств валидации), разметка + `gold_verified` до `check-gold` → `ready: true`, дообучение `MultiTaskCellCriticV2` / `tsr_edges` (Контур A CPU `bwrap`, `Gradual Offloading`, `wrong_address == 0`) | `T21` + новые файлы в `dev-cohort/` |
| **Сессия 4** *(параллельно при приоритете хоста)* | [`host-integration-protocol-hardening`](host-integration-protocol-hardening/README.md) (`T17`) | Интеграция внешнего хоста | Единый лимит `12 МиБ`/handshake `UnixSocketTransport`, алфавит `acl`, prefixed Compose/read-only bridge, атомарный `revoke`+`reconcile`, построчные `address/1` в `snapshot_bridge.py`, `pyproject.toml`, DR-скрипты и docs | Независимо от `T20` |
| **Сессия 5** | [`estimates-extension-parity`](estimates-extension-parity/README.md) (`T18`) | Расширение `extensions/estimates/` | `source_sheet_name`, Smeta.ru, автодиспетчер `parsers/*`, lossless `unidock_to_attached_v2`, ГГЭ XML (8 семейств + омоглифы), GSFX, МДС 81-35, `PositionManifest`, полный 4-уровневый верификатор и перестановка сканов | Завершена `T17` |
| **Сессия 6** | [`gpu-hybrid-qualification`](gpu-hybrid-qualification/README.md) (`T14`) | Квалификация GPU / HTTPS | Натурная аттестация `engines/vlm-gpu/` (`PaddleOCR-VL-1.6/1.8` + `Qwen3-VL-4B/8B-Instruct`) на дискретном GPU-узле, живая приёмка `E08` (`USD-8`, `08006`), TCO-замер, кросс-семейность | Внешний GPU-узел и/или живой HTTPS-канал |
| **Сессия 7** | [`d15-independent-acceptance`](d15-independent-acceptance/README.md) (`T15`) + [`e14-physical-deletion-signoff`](e14-physical-deletion-signoff/README.md) (`T16`) | Финальная приёмка | Закрытые 60+ семейств по Нейману, 4-канальный `α`, `CR-StratPPI++`/`E-Process`, `release-quality-passport/1`, допуск `E05`; операционное подписание `D13`/`E14` (`HoldAlwaysBlocksDelete`, PITR-якорь, DEK) | Завершены `T20` и `T14` (для `T15`); `T16` независима |

## Граф зависимостей

```mermaid
flowchart TD
    T21["T21: core-architecture-and-extensibility-audit (Сессия 2)"]
    T20["T20: hard-case-mining-and-local-model-training (Сессия 3)"]
    T17["T17: host-integration-protocol-hardening (Сессия 4)"]
    T18["T18: estimates-extension-parity (Сессия 5)"]
    T14["T14: gpu-hybrid-qualification (Сессия 6)"]
    T15["T15: d15-independent-acceptance (Сессия 7)"]
    T16["T16: e14-physical-deletion-signoff (Сессия 7)"]
    T21 --> T20
    T20 --> T15
    T14 --> T15
    T17 --> T18
```

## Открытые задачи (7 задач)

| Задача | Сессия | Зависит от | Ключевой результат |
|---|---|---|---|
| [core-architecture-and-extensibility-audit](core-architecture-and-extensibility-audit/README.md) | 2 | — *(следующая)* | Синхронизация контракта Python ↔ Rust OCR, замыкание `method.lock`, `adapters/common/`, реестровая расширяемость (`GridFilterPipeline`, `SymbolProbeRegistry`, `RetryTriggerRegistry`, `ReadingArbiter`, `SealPipeline`), перенос сборки из `benchmarks/`, закрытие 4 регрессий `iter7` и 7 AST-ворот |
| [hard-case-mining-and-local-model-training](hard-case-mining-and-local-model-training/README.md) | 3 | `core-architecture-and-extensibility-audit` | Сбор ≥ 15 (рек. 30) новых сложных семейств в `target/learning/dev-cohort/`, `check-gold` → `ready: true`, дообучение Контура A (`bwrap`) и `Gradual Offloading` при `wrong_address == 0` |
| [host-integration-protocol-hardening](host-integration-protocol-hardening/README.md) | 4 | — | Лимит `12 МиБ`/handshake `UnixSocketTransport`, алфавит `acl`, атомарный `revoke`+`reconcile`, prefixed Compose/read-only bridge, построчные `address/1` в `snapshot_bridge.py`, `pyproject.toml`, DR-скрипты и docs |
| [estimates-extension-parity](estimates-extension-parity/README.md) | 5 | `host-integration-protocol-hardening` | `source_sheet_name`, Smeta.ru, автодиспетчер `parsers/*`, lossless `unidock_to_attached_v2`, ГГЭ XML (8 семейств + омоглифы), GSFX, МДС 81-35, `PositionManifest`, полный 4-уровневый верификатор и перестановка сканов |
| [gpu-hybrid-qualification](gpu-hybrid-qualification/README.md) | 6 | — | Натурная аттестация `engines/vlm-gpu/` (`PaddleOCR-VL-1.6/1.8` + `Qwen3-VL-4B/8B-Instruct`), живая приёмка `E08` (`USD-8`, `08006`), TCO-замер, кросс-семейность |
| [d15-independent-acceptance](d15-independent-acceptance/README.md) | 7 | `hard-case-mining-and-local-model-training`, `gpu-hybrid-qualification` | Закрытые 60+ семейств по Нейману (`25–30%` слепое ядро + кросс-семейный `silver` + приманки), 4-канальный `α`, `CR-StratPPI++`/`E-Process`, `release-quality-passport/1`, допуск `E05` |
| [e14-physical-deletion-signoff](e14-physical-deletion-signoff/README.md) | 7 | — | Финальное операционное подписание `D13`/`E14` после проверки PITR-якоря, `LazyFS`/`dm-flakey`, DEK-согласованности `lib_ir_raster_ref` и `HoldAlwaysBlocksDelete` |
