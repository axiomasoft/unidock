# Офлайн-манифесты решателей верификации уравнений (`engines/math-solver/`)

Закреплённый офлайн-манифест (`manifest.json`), перечень пакетов (`packages.json`) и контрольные суммы (`SHA256SUMS`) для Уровня 2 гибридного верификатора `math-graph/1` / `math-audit/1`.

Колёса `.whl` **не хранятся в Git** (`in_git: false`). Все внешние решатели работают только в изолированном подпроцессе (`adapters.ocr.verifier.worker_cli`) вне транзакций PG 19 и вне песочницы `reader-worker` в пределах квоты памяти **`256 МиБ` RSS**:

| Пакет | Версия | Лицензия | Назначение |
|---|---:|---|---|
| `ortools` | `9.15.6755` | Apache-2.0 | `CP-SAT` (`num_workers=1`, `random_seed=42`, `interleave_search=false`, `|x| <= 10^15`) |
| `PySCIPOpt` | `5.6.0` | Apache-2.0 | Биндинг к `SCIP 10.0 Exact` + `SoPlex 8.0` + `PaPILO 3.0` (`VIPR v1.1`, `> 10^15`) |

При отсутствии внешних колёс на офлайн-хосте используется встроенный детерминированный решатель `exact_rational_mbd` (чистая арифметика `fractions.Fraction`, `QuickXplain` + `HS-Tree Unified MBD`, ноль `float`, нулевой риск `trickle-flow`).

Отвергнутые решатели (зафиксировано в `manifest.json`): `HiGHS 1.12`, `good_lp 1.16`, `microlp` (float `trickle-flow`), `Z3 QF_NIA` (неразрешимость/таймауты), `Loopy BP` (нет сходимости на 4-циклах).
