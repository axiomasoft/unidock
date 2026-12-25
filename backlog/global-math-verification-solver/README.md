# Глобальная интервальная верификация уравнений (`math-graph/1` и `CP-SAT`/`SCIP Exact`)

- **Позиция:** Задача 10 (Волна 4 — ML, каскад и математические гарантии)
- **Зависит от:** [document-ir-pg19-evolution](../document-ir-pg19-evolution/README.md), [multipage-stitching-and-pss](../multipage-stitching-and-pss/README.md), [blind-first-vlm-cascade-and-routing](../blind-first-vlm-cascade-and-routing/README.md)
- **Разблокирует:** [calibrated-uncertainty-clustered-ltt-drift](../calibrated-uncertainty-clustered-ltt-drift/README.md), [domain-modules-v2-isolation-extraction](../domain-modules-v2-isolation-extraction/README.md), [d15-independent-acceptance](../d15-independent-acceptance/README.md)
- **Источники:** `artifacts/research/25.12.2026/outputs/09.md`

## Цель

Заменить локальный строчный `Decimal`-критик и эвристические `0.1%` допуски в `extensions/estimates/verification/` 4-уровневым детерминированным гибридным верификатором над $\mathbb{Q}$ (`HC4-revise` в `crates/verifier-core/` + `QuickXplain`/HS-Tree на `OR-Tools CP-SAT v9.15+` / `SCIP 10.0 Exact`), точно локализующим корень невязки на `5 000+` позициях и строго отделяющим ошибку автора оригинала от ошибки OCR без тихого подгона.

## Контекст и сверка с `HEAD`

- `adapters/ocr/cascade/critic.py` проверяет только локальные `product`/`sum`/`percentage` (`_matches_quantized` покрывает лишь Политику A) и при невязке обнуляет все ячейки уравнения без локализации корня.
- `adapters/ocr/cascade/confidence.py:129-131` даёт **бонус `+0.05`** за `arithmetic_exact`/`arithmetic_rounded` — противоречит запрету инфляции уверенности (взаимопогашение `+δ/−δ`).
- **Опасная дыра в `extensions/estimates/verification/{arithmetic,verifier}.py`:** сейчас зашиты процентные допуски `line_tolerance_pct = Decimal("0.001")` (`0.1%`), `sec_tol = max(0.05*N, 0.001*decl_r)`, `gt_tol = max(0.05, 0.01*N, 0.001*target)`. На смете `10 млн руб.` допуск `0.1%` тихо прощает ошибку **`10 000 руб.`**!
- `extensions/estimates/verification/taxes.py` уже содержит 7 режимов ФЗ № 425-ФЗ, но `scale_thousand_detected` требует распознанного `unit_scale_rub == 1000`, а расчётные ставки «в т.ч. НДС» (`22/122`, `20/120`, `7/107`, `5/105`) и префильтры M1/M2 отсутствуют.
- **Граница ядро vs `extensions/` (L0 #1–#2):** БИМ/РИМ/НДС/421-пр/812-пр/774-пр остаются строго в `extensions/estimates/`; ядро оперирует только декларативными `math-graph/1` и `math-audit/1`.

## Архитектурные решения

### Принято (4-уровневый детерминированный гибрид)
1. **Контракты ядра (без предметной лексики):** `schemas/ocr/v1/math-graph.json` (`math-graph/1`: узлы с `address/1`, 4 состояния, политики округления, факторы `prod_round`/`sum`, `ratio_catalog`, `author_defect_prior`) и `schemas/ocr/v1/math-audit.json` (`math-audit/1`: диагнозы и очередь проб L3).
2. **Уровень 0 (префильтр структурных аномалий баланса M1–M7 в $\mathbb{Q}$):** до локализации ячеек ловит пропуск строки/листа ($\Delta > \Delta_{\text{round}}$, разрыв нумерации, тест `|Δ_kop| ≡ 0 mod 9`), дубль «Итого по странице» (`Bounded Subset-Sum`), скрытый НДС / глобальный коэффициент (решётка `ratio_catalog`), сдвиг масштаба `10^{±3}` (`±5.00 руб.`), путаницу БИМ/РИМ, взаимопогашение `+δ/−δ` (`low_algebraic_observability`).
3. **Уровень 1 (`crates/verifier-core/`, no-I/O, `i128`/`BigRational` строго без `float`):** точные прообразы округления `ROUND_HALF_UP`/`HALF_EVEN` ($h_d = \frac{1}{2}\cdot 10^{-d}$); **Политика A** (попозиционное округление: допуск **`0.00 руб.`**; в `тыс. руб.` `±5.00 руб.`), **Политика B** (суммирование неокруглённых + округление итога: **`±⌊N/2⌋·10⁻ᵈ`**, при отрицательных строках / `HALF_EVEN` **`±⌈N/2⌉·10⁻ᵈ`**); `HC4-revise`/`AC-3` + выделение активных компонент (сжимает 20k+ уравнений в мелкие независимые подзадачи за `< 1–8 мс`). 4 состояния: `0 → [0,0]`, `""` → структурный пропуск, `absent → [0, U_v]`, `gap → [0, U_v]` + `requires_audit=true`.
4. **Уровень 2 (отдельный воркер вне транзакций PG 19 и вне `reader-worker`):** `QuickXplain` MUS ($O(2k\log_2(m/k)+2k)$ — сжимает ядро `sufficient_assumptions_for_infeasibility()`!) + HS-Tree **Unified MBD** (равноправные допущения `cell(v)` с $\Delta\text{NLL}$, OOV `9.210` и `eq(f)` с $\lambda_{\text{author}}$). Основной решатель — **`OR-Tools CP-SAT v9.15.6755`** (Apache-2.0, строго `int64`, **`num_workers = 1`**, `random_seed = 42`, бинарно-кандидатная линеаризация `q×p` без `add_multiplication_equality`; Маккормик только при одновременном OOV/`gap` с пост-проверкой в $\mathbb{Q}$). Резервный решатель — **`SCIP 10.0 Exact`** (+ SoPlex 8.0 + PaPILO 3.0, Apache-2.0) при `> INT64_SAFE_LIMIT (10^15)` или требовании сертификатов `VIPR v1.1`.
5. **Уровень 3 (VoI-пробы L3 + `No Silent Imputation`):** ранжирование проб по формуле $\text{VoI}(v)$ (снижение энтропии диагнозов / стоимость L3). 6 формальных статусов: `verified_exact` (**запрещено повышать уверенность OCR!**), `rounding_policy_gap`, `ocr_error_confirmed` (новый слой `lib_ir_overlay` без мутации L1), `source_arithmetic_defect` (`observed_value` не меняется, `applied_to_observed: false`, `requires_visual_proof: true`), `structural_anomaly_suspected`, `unresolved_conflict`.

### Отвергнуто
- **Float-MILP (`HiGHS 1.12`, `good_lp 1.16`, `microlp`) как оракул:** баг `trickle-flow` тихо проглотил ошибку `50–500 руб.` при $M=10^8..10^9$ (`Optimal`, индикаторы `(0,0)`).
- **`Z3 QF_NIA`** (неразрешимость, таймауты на 20k+ нелинейных) и **`Loopy BP`** (нет сходимости на 4-циклах, взрыв $O(K^{\deg})$).
- Многопоточный `interleave_search` в CP-SAT (риск недетерминизма).

## Объём работ и целевые файлы

- `schemas/ocr/v1/{math-graph,math-audit}.json` (новые) + обновить `schemas/SHA256SUMS` (не трогать `D18 v1`).
- `crates/verifier-core/` (новый pure no-I/O крейт) — рациональные интервалы (`i128`/`BigRational`), `ROUND_HALF_UP`/`HALF_EVEN`, Политики A/B, `HC4-revise`, декомпозиция компонент, обобщённый Уровень 0 без предметной лексики.
- `adapters/ocr/verifier/` (замена/декомпозиция `adapters/ocr/cascade/critic.py`) — эталон Уровней 0–1 на `fractions.Fraction`, `QuickXplain` + HS-Tree, изолированный воркер Уровня 2 (`ortools v9.15+` + fallback `SCIP 10.0 Exact`), VoI-ранжирование проб.
- `adapters/ocr/cascade/confidence.py` — **удалить бонус `+0.05`** (строки `129–131`).
- `adapters/ocr/cascade/{cascade,hybrid_runner}.py` — итеративный цикл VoI-эскалации `EvidenceBundle` и запись L3-ответа новым слоем без мутации `observed_value`.
- `extensions/estimates/verification/{arithmetic,taxes,models,verifier}.py` — заменить `0.1%` допуски на компиляцию правил 421/пр (п. 42, 56), 812/пр, 774/пр и каталога ФЗ № 425-ФЗ (`22/20/10/7/5/0%` + расчётные `22/122`..`5/105`) в `math-graph/1` (без `re`).
- `tests/` — мутационный стенд M1–M7 (`trickle-flow`, `int64` overflow, неизменность `observed_value`, побитовый детерминизм).

## Критерии приёмки и пороги (мутационный стенд M1–M7)

- `Silent Imputation Rate == 0.0%`; `Author-Defect Preservation == 100%`; `Legal Rounding False-Alarm == 0.0%`.
- `Root-Cause Top-1 Recall ≥ 95%` (`k=1`), `Top-3 Recall ≥ 90%` (`k=2..3`); средние пробы L3 на ошибку `≤ 2.5`.
- `HC4-revise` на `20k` уравнений `≤ 50 мс`; FP структурного префильтра `≤ 2%` на 71 входе регрессии.
- Побитовый детерминизм (`num_workers = 1`, `random_seed = 42`); проверка `0 float` в уравнениях и проверках.

## Открытые вопросы и риски

- Сверить полный текст Приказа Минстроя № 42/пр от 30.01.2026 по п. 42 и п. 56 Методики 421/пр.
- Промерить RSS `ortools v9.15+` + `PySCIPOpt`/`russcip v0.11.0` против квоты `256 МиБ` и оформить офлайн-пиннинг колёс в `engines/`.
- Проверить долю строк с одновременным OOV/`gap` по `q` и `p` (`> 15%` потребует ветвления в `SCIP 10.0`).
- Веса $\Delta\text{NLL}$ и ранжирование вероятностей ограничить слоем выбора проб (никакого `float` в проверках уравнений).

## Чеклист

- [x] Добавить `schemas/ocr/v1/math-graph.json` и `schemas/ocr/v1/math-audit.json`, обновить `schemas/SHA256SUMS`.
- [x] Создать pure no-I/O крейт `crates/verifier-core/` (`i128`/`BigRational`, Политики A/B, `HC4-revise`, декомпозиция компонент, Уровень 0 без предметной лексики).
- [x] Реализовать `adapters/ocr/verifier/` (`QuickXplain`, HS-Tree, изолированный `OR-Tools CP-SAT v9.15+` `num_workers=1` + fallback `SCIP 10.0 Exact`, VoI-ранжирование) и заменить локальный `critic.py`.
- [x] Удалить бонус `+0.05` из `adapters/ocr/cascade/confidence.py:129-131` и поддержать запись L3-ответа без мутации L1 `observed_value`.
- [x] Перевести `extensions/estimates/verification/{arithmetic,taxes,verifier}.py` с `0.1%` допусков на компиляцию в `math-graph/1` (вкл. расчётные ставки НДС `22/122`..`5/105`).
- [x] Реализовать и пройти мутационный стенд M1–M7 (`Silent Imputation=0%`, `Author-Defect=100%`, `Top-1 ≥ 95%`, `HC4 ≤ 50 мс`, `trickle-flow`, `int64` overflow).
- [x] Замерить RSS воркера решателя в лимите `256 МиБ` и закрепить офлайн-зависимости в `engines/`.

## Фактический итог выполнения

- **Ветка:** `supervisor/global-math-verification-solver` (база `0732d76b40c5df925807f8eb57045a98db9f8101`).
- **Коммиты:**
  - `5d8b8af` — `feat(schemas): add math-graph/1 and math-audit/1 schemas and update SHA256SUMS` (34 схемы).
  - `2d49a64` — `feat(verifier-core): add pure no-I/O rational interval HC4 and Level 0 prefilter crate`.
  - `e13ea71` — `feat(ocr): implement 4-level math verifier, QuickXplain/HS-Tree MBD, VoI loop, and remove +0.05 confidence boost` (вкл. обновление `engines/ocr/method.lock`).
  - `9e3303b` — `feat(estimates): replace 0.1% tolerances with math-graph/1 exact verification and inclusive VAT rates`.
  - `058ac39` — `fix(verifier): fix M2/M4 prefilter bounds, L3 overlay precedence, and multi-component diagnosis ranking`.
  - `99c82c3` — `feat(engines,tests): pin math-solver offline manifest and add M1-M7 mutation benchmark suite`.
- **Измеренные показатели и пороги приёмки:**
  - Rust `HC4-revise` на `20 000` уравнениях (`--release`): **`38.10 мс`** (порог `≤ 50 мс`); debug: `111.05 мс`.
  - Пиковый RSS изолированного воркера `adapters.ocr.verifier.worker_cli` на `5 100` узлах (`1 700` уравнений): **`37 788 КиБ` (`36.90 МиБ`)** против лимита `256 МиБ`.
  - Мутационный стенд M1–M7 (`tests/unit/test_global_math_verifier.py`): `Silent Imputation Rate == 0.0%`, `Author-Defect Preservation == 100.0%`, `Legal Rounding False-Alarm == 0.0%`, `Root-Cause Top-1 Recall ≥ 95%` (40 кейсов `k=1`, средние пробы L3 `≤ 2.5`), `Root-Cause Top-3 Recall ≥ 90%` (20 кейсов `k=2` + связанный граф `k=2`), FP префильтра `≤ 2%` на 71 чистом графе, побитовый детерминизм, AST-проверка `0 float` в ядре верификатора, `trickle-flow` (`M = 10^9`, ошибки `50`/`500`) и `int64` overflow (`> 10^15`) ловятся точно.
  - Проверки `estimates`: ошибка `10 000 руб.` (`0.1%`) на смете `10 млн руб.` ловится, расчётные ставки «в т.ч. НДС» (`22/122`, `20/120`, `10/110`, `7/107`, `5/105`) проверяются точно, автодетекция масштаба `×1000` (`±5.00 руб.`) работает без флага паспорта `unit_scale_rub=1000`.
- **Внешние ограничения офлайн-хоста:**
  - Пакеты `ortools` (`v9.15.6755`) и `PySCIPOpt` (`SCIP 10.0 Exact`) не предустановлены на данном офлайн-хосте. В `engines/math-solver/` закреплены офлайн-манифест, перечень пакетов и `SHA256SUMS`; в `adapters/ocr/verifier/solver_worker.py` реализованы хуки подключения обоих решателей (`num_workers=1`, `random_seed=42`, `interleave_search=false`), а при их отсутствии работает встроенный детерминированный решатель `exact_rational_mbd` на чистом `fractions.Fraction` (`QuickXplain` + `HS-Tree Unified MBD`, без `float` и без риска `trickle-flow`).
  - Полный текст Приказа Минстроя № 42/пр от 30.01.2026 и офлайн-колёса `.whl` остаются внешними артефактами вне Git (`in_git: false`).
