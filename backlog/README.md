# Бэклог задач unidock

[Документация](../docs/README.md) · [Сводка готовности](../docs/reference/readiness.md) · [Стандарт структуры](../docs/architecture/repo-standard.md)

Каждая открытая задача ведётся в отдельном каталоге `backlog/{slug}/` (`kebab-case`) с обязательным файлом `README.md` (цель, контекст, архитектурные решения, объём работ, критерии приёмки и чеклист `- [ ]`). После завершения и проверки задача удаляется (история сохраняется в Git).

> **Завершённые волны (1–5), `T19`, `T21`, `T17`, `T18`, `T16`, `T22`, `T24`, `T25`, `T26` и `T23`:** все 13 инженерных задач, а также `local-ocr-convergence-and-training` (`T19`), `core-architecture-and-extensibility-audit` (`T21`), `host-integration-protocol-hardening` (`T17`), `estimates-extension-parity` (`T18`), `e14-physical-deletion-signoff` (`T16`), `parsing-engines-quality-and-document-tuning` (`T22`), `studio-usability-and-ssr002-triage` (`T24`), `snapshot-lifecycle-gc-and-scale-telemetry` (`T25`), `learning-bundle-backup-and-migration` (`T26`) и `ci-quality-gates-greenup` (`T23`) выполнены, прошли проверки и удалены из рабочего дерева (полная история — в Git).

## Порядок выполнения по сессиям

Перед стартом любой сессии проверьте состояние окружения: `python3 -B -m ops.doctor` и `python3 -B -m tests.check_repo`.

| Сессия | Задача | Трек | Цель сессии | Предусловие / вход |
|---|---|---|---|---|
| **Сессия 4** *(следующая)* | [`hard-case-mining-and-local-model-training`](hard-case-mining-and-local-model-training/README.md) (`T20`) | Данные + дообучение | Завершить ручное утверждение `gold_verified` для `development`-семейств (`check-gold` → `ready: true`) и финальный `Gradual Offloading` поверх дошлифованных движков | 57 семейств в `dev-cohort/` собраны; `Domain Gap Gate`: `PASS` (`c2st_auroc=0.731/0.748`) |
| **Сессия 5** *(отложено)* | [`gpu-hybrid-qualification`](gpu-hybrid-qualification/README.md) (`T14`) | Квалификация GPU / HTTPS | Натурная аттестация `engines/vlm-gpu/` (`PaddleOCR-VL-1.6/1.8` + `Qwen3-VL-4B/8B-Instruct`) на дискретном GPU-узле, живая приёмка `E08` (`USD-8`, `08006`), TCO-замер, кросс-семейность | Внешний GPU-узел и/или живой HTTPS-канал (по решению владельца отложено) |
| **Сессия 6** | [`d15-independent-acceptance`](d15-independent-acceptance/README.md) (`T15`) | Финальная приёмка | Закрытые 60+ семейств по Нейману, 4-канальный `α`, `CR-StratPPI++`/`E-Process`, `release-quality-passport/1`, допуск `E05` | Завершены `T20` и `T14` |

## Граф зависимостей

```mermaid
flowchart TD
    T20["T20: hard-case-mining-and-local-model-training (Сессия 4)"]
    T14["T14: gpu-hybrid-qualification (Сессия 5, отложено)"]
    T15["T15: d15-independent-acceptance (Сессия 6)"]
    T20 --> T15
    T14 --> T15
```

## Открытые задачи (3 задачи)

| Задача | Сессия | Зависит от | Ключевой результат |
|---|---|---|---|
| [hard-case-mining-and-local-model-training](hard-case-mining-and-local-model-training/README.md) | 4 *(следующая)* | — | Ручное `gold_verified` для `development`-семейств, `check-gold` → `ready: true`, `Domain Gap Gate: PASS` и `Gradual Offloading` при `wrong_address == 0` |
| [gpu-hybrid-qualification](gpu-hybrid-qualification/README.md) | 5 *(отложено)* | — | Натурная аттестация `engines/vlm-gpu/` (`PaddleOCR-VL-1.6/1.8` + `Qwen3-VL-4B/8B-Instruct`), живая приёмка `E08` (`USD-8`, `08006`), TCO-замер, кросс-семейность |
| [d15-independent-acceptance](d15-independent-acceptance/README.md) | 6 | `hard-case-mining-and-local-model-training`, `gpu-hybrid-qualification` | Закрытые 60+ семейств по Нейману (`25–30%` слепое ядро + кросс-семейный `silver` + приманки), 4-канальный `α`, `CR-StratPPI++`/`E-Process`, `release-quality-passport/1`, допуск `E05` |
