# Бэклог задач unidock

[Документация](../docs/README.md) · [Сводка готовности](../docs/reference/readiness.md) · [Стандарт структуры](../docs/architecture/repo-standard.md)

Каждая открытая задача ведётся в отдельном каталоге `backlog/{slug}/` (`kebab-case`) с обязательным файлом `README.md` (цель, контекст, архитектурные решения, объём работ, критерии приёмки и чеклист `- [ ]`). После завершения и проверки задача удаляется (история сохраняется в Git).

> **Завершённые волны (1–5), `T19`, `T21`, `T17`, `T18` и `T16`:** все 13 инженерных задач (`core-concurrency-sandbox-verification`, `document-ir-pg19-evolution`, `pdf-internals-gatekeeper-render-sandbox`, `spreadsheets-formulas-core-neutrality`, `scan-geometry-reversible-pipeline`, `hybrid-table-structure-recognition`, `multipage-stitching-and-pss`, `local-ml-ocr-and-exact-unlearning`, `blind-first-vlm-cascade-and-routing`, `global-math-verification-solver`, `calibrated-uncertainty-clustered-ltt-drift`, `domain-modules-v2-isolation-extraction`, `synthetic-chaos-benchmark-and-eval-hardening`), а также `local-ocr-convergence-and-training` (`T19`), `core-architecture-and-extensibility-audit` (`T21`), `host-integration-protocol-hardening` (`T17`), `estimates-extension-parity` (`T18`) и `e14-physical-deletion-signoff` (`T16` — `quint` 7/7, `sudo ./ops/verify_dm_flakey.sh`, DR/crypto-shredding и операционная подпись владельца `D13` от `2026-12-27`, fail-closed дефолт `keep` сохранён) выполнены, прошли проверки и удалены из рабочего дерева (полная история — в Git).

## Порядок выполнения по сессиям

Перед стартом любой сессии проверьте состояние окружения: `python3 -B -m ops.doctor` и `python3 -B -m tests.check_repo`.

| Сессия | Задача | Трек | Цель сессии | Предусловие / вход |
|---|---|---|---|---|
| **Сессия 3** *(следующая)* | [`hard-case-mining-and-local-model-training`](hard-case-mining-and-local-model-training/README.md) (`T20`) | Данные + дообучение | Сбор ≥ 15 (рек. 30) новых сложных семейств в `target/learning/dev-cohort/` (изолированно от 66 семейств валидации), разметка + `gold_verified` до `check-gold` → `ready: true`, дообучение `MultiTaskCellCriticV2` / `tsr_edges` (Контур A CPU `bwrap`, `Gradual Offloading`, `wrong_address == 0`) | ≥ 15 новых семейств в `dev-cohort/` + ручное утверждение `gold_verified` |
| **Сессия 4** | [`gpu-hybrid-qualification`](gpu-hybrid-qualification/README.md) (`T14`) | Квалификация GPU / HTTPS | Натурная аттестация `engines/vlm-gpu/` (`PaddleOCR-VL-1.6/1.8` + `Qwen3-VL-4B/8B-Instruct`) на дискретном GPU-узле, живая приёмка `E08` (`USD-8`, `08006`), TCO-замер, кросс-семейность | Внешний GPU-узел и/или живой HTTPS-канал |
| **Сессия 5** | [`d15-independent-acceptance`](d15-independent-acceptance/README.md) (`T15`) | Финальная приёмка | Закрытые 60+ семейств по Нейману, 4-канальный `α`, `CR-StratPPI++`/`E-Process`, `release-quality-passport/1`, допуск `E05` | Завершены `T20` и `T14` |

## Граф зависимостей

```mermaid
flowchart TD
    T20["T20: hard-case-mining-and-local-model-training (Сессия 3)"]
    T14["T14: gpu-hybrid-qualification (Сессия 4)"]
    T15["T15: d15-independent-acceptance (Сессия 5)"]
    T20 --> T15
    T14 --> T15
```

## Открытые задачи (3 задачи)

| Задача | Сессия | Зависит от | Ключевой результат |
|---|---|---|---|
| [hard-case-mining-and-local-model-training](hard-case-mining-and-local-model-training/README.md) | 3 | — *(следующая; нужны данные `dev-cohort/`)* | Сбор ≥ 15 (рек. 30) новых сложных семейств в `target/learning/dev-cohort/`, `check-gold` → `ready: true`, дообучение Контура A (`bwrap`) и `Gradual Offloading` при `wrong_address == 0` |
| [gpu-hybrid-qualification](gpu-hybrid-qualification/README.md) | 4 | — | Натурная аттестация `engines/vlm-gpu/` (`PaddleOCR-VL-1.6/1.8` + `Qwen3-VL-4B/8B-Instruct`), живая приёмка `E08` (`USD-8`, `08006`), TCO-замер, кросс-семейность |
| [d15-independent-acceptance](d15-independent-acceptance/README.md) | 5 | `hard-case-mining-and-local-model-training`, `gpu-hybrid-qualification` | Закрытые 60+ семейств по Нейману (`25–30%` слепое ядро + кросс-семейный `silver` + приманки), 4-канальный `α`, `CR-StratPPI++`/`E-Process`, `release-quality-passport/1`, допуск `E05` |
