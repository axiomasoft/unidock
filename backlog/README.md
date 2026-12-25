# Бэклог задач unidock

[Документация](../docs/README.md) · [Сводка готовности](../docs/reference/readiness.md) · [Стандарт структуры](../docs/architecture/repo-standard.md)

Каждая открытая задача ведётся в отдельном каталоге `backlog/{slug}/` (`kebab-case`) с обязательным файлом `README.md` (цель, контекст, архитектурные решения, объём работ, критерии приёмки и чеклист `- [ ]`). После завершения и проверки задача удаляется (история сохраняется в Git).

> **Завершённые волны (1–5):** все 13 инженерных задач (`core-concurrency-sandbox-verification`, `document-ir-pg19-evolution`, `pdf-internals-gatekeeper-render-sandbox`, `spreadsheets-formulas-core-neutrality`, `scan-geometry-reversible-pipeline`, `hybrid-table-structure-recognition`, `multipage-stitching-and-pss`, `local-ml-ocr-and-exact-unlearning`, `blind-first-vlm-cascade-and-routing`, `global-math-verification-solver`, `calibrated-uncertainty-clustered-ltt-drift`, `domain-modules-v2-isolation-extraction`, `synthetic-chaos-benchmark-and-eval-hardening`) выполнены, прошли аудит архитектуры и границ пакетов и удалены из рабочего дерева (полная история — в Git).

## Граф оставшихся задач (волна 6 — квалификация и приёмка)

```mermaid
flowchart TD
    T14["gpu-hybrid-qualification"]
    T15["d15-independent-acceptance"]
    T16["e14-physical-deletion-signoff"]
    T14 --> T15
```

## Открытые задачи (3 задачи)

| Задача | Волна | Зависит от | Ключевой результат |
|---|---|---|---|
| [gpu-hybrid-qualification](gpu-hybrid-qualification/README.md) | 6 | — | Натурная аттестация `engines/vlm-gpu/` (`PaddleOCR-VL-1.6/1.8` + `Qwen3-VL-4B/8B-Instruct`), живая приёмка `E08` (`USD-8`, `08006`), TCO-замер, кросс-семейность |
| [d15-independent-acceptance](d15-independent-acceptance/README.md) | 6 | `gpu-hybrid-qualification` | Закрытые 60+ семейств по Нейману (`25–30%` слепое ядро + кросс-семейный `silver` + приманки), 4-канальный `α`, `CR-StratPPI++`/`E-Process`, `release-quality-passport/1`, допуск `E05` |
| [e14-physical-deletion-signoff](e14-physical-deletion-signoff/README.md) | 6 | — | Финальное операционное подписание `D13`/`E14` после проверки PITR-якоря, `LazyFS`/`dm-flakey`, DEK-согласованности `lib_ir_raster_ref` и `HoldAlwaysBlocksDelete` |
