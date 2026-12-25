# Математика и инварианты

На этой странице собраны все формальные модели, метрики и инварианты, используемые в `unidock` для геометрии PDF/OCR, калибровки уверенности, выравнивания версий, детекции сдвига таблиц и приёмки качества.

## 1. Аффинные преобразования координат PDF/OCR

Каждое распознанное слово и ячейка хранятся в тысячных долях пункта PDF (`pdf_mpt`, точность `0.001 pt`, целочисленное ограничение `|coord| ≤ 10^9`).

Аффинное преобразование задаётся 6-кортежем `(a, b, c, d, e, f)`:

```text
x' = a · x + c · y + e
y' = b · x + d · y + f
```

Цепочка прямого преобразования от страницы PDF к пикселям вырезки и обратного возврата (`adapters/ocr/layout/geometry.py`, `adapters/ocr/layout/page.py`, `adapters/ocr/engines/local.py`):

```text
M_page   = clockwise(size, θ_cw) ∘ device(CropBox, Rotate, UserUnit, dpi)
M_deskew = turn(−α, size, fixed_size) ∘ M_page
M_back   = M_deskew⁻¹
```

где:
- `θ_cw ∈ {0°, 90°, 180°, 270°}` — дискретный поворот ориентации, принимается только если лучший балл ≥ `75` и отрыв от второго ≥ `10`;
- `α` — угол коррекции наклона (`grid.skew`, `BICUBIC`);
- при локальном перечитывании ячейки (`cell_block`/`cell_line`) хранится дополнительная матрица `crop_to_deskew` с коэффициентом масштабирования `ratio ∈ {1, 2}` и отступом `pad ∈ {12, 20}`.

**Инвариант точности (`benchmarks/ocr/ocr_fields.py`):** при независимой проверке каждого слова по сохранённым матрицам ошибка обратного отображения не превышает:

```text
|a·u + c·y + e − px / 1000| < 0.00051 pt
|b·u + d·y + f − py / 1000| < 0.00051 pt
```

## 2. Двухконтурная модель уверенности (`confidence`), `GRC` и математический критик

Прежние эвристические веса (`0.6·min + 0.4·mean`, `+0.08`, `+0.05` и потолки `0.45/0.35/0.55/0.60`) полностью удалены. Пакет `adapters/ocr/cascade/` декомпозирован на связные модули `{scoring,post_calibration,calibration,risk_bounds,drift,grc}.py` (с фасадом совместимости `confidence.py`).

### Контур 1 — 3-слойный оценщик ячейки (`scoring.py`, `post_calibration.py`)

1. **Слой 1 (жёсткое необучаемое вето):** `arithmetic_mismatch` / `unresolved_conflict`, пустые чтения или явное состояние `gap`/`unreadable` принудительно выставляют `veto_escalate = true`, `c = 0.0`, зона `escalate`.
2. **Слой 2 (мета-скорер `lightgbm_trees/1`):** 25 предметно-нейтральных `NaN`-нативных признаков (статистики уверенности слов, согласие с поправкой Киша, дисперсия редактирования, логит `MultiTaskCellCriticV2`, визуальные характеристики кропа, `balance_status`/`balance_degree` без бонуса `+0.05`, непрерывные `table_schema_hamming_dist`, `col_width_drift_pct`, `page_boundary_row_flag` из `adapters/ocr/pipeline/document.py`). Веса хранятся **вне** `adapters/` по `model_sha`; в офлайн-холодном старте до обучения применяется безынфляционная survival-вероятность по слабому звену (`min(w_i)` × выживаемость по структурным признакам и консервативный `min(p, critic_score)`).
3. **Слой 3 (пост-калибратор):** `Beta Calibration` (`a ≥ 0, b ≥ 0`, при `< 500` семейств `development`) либо `Inductive Venn-Abers (IVAP)` LUT (возвращает консервативную нижнюю границу `p0`, при `≥ 500` семейств).
4. **Математический критик и 4-уровневый гибридный верификатор (`adapters/ocr/verifier/`, `crates/verifier-core/`):** вычисления выполняются строго в точной рациональной арифметике `Q` (`i128`/`BigRational` в Rust и `Fraction`/`Decimal` в Python, без `float`) по контрактам `schemas/ocr/v1/math-graph.json` (`math-graph/1`) и `schemas/ocr/v1/math-audit.json` (`math-audit/1`):
   - **Уровень 0 (префильтр M1–M7):** пропуск порядковых номеров и признак `|Δ| ≡ 0 mod 9` (M1), дубль подытогов страницы через ограниченный Subset-Sum (M2), скрытый коэффициент/НДС по `ratio_catalog` (M3), сдвиг масштаба `10^{±3}` с порогом `±5.00` (M4), альтернативная гипотеза ролей колонок (M5), взаимопогашение `+δ/−δ` и низкая алгебраическая наблюдаемость (M6/M7).
   - **Уровень 1 (`HC4-revise` / AC-3 + декомпозиция компонент):** точные прообразы округления `ROUND_HALF_UP`/`HALF_EVEN`, Политика A (попозиционное округление, допуск `0.00` при `scale_unit = 1` и `±5.00` при `scale_unit = 1000`) и Политика B (суммирование неокруглённых, `±⌊N/2⌋·10⁻ᵈ` / `±⌈N/2⌉·10⁻ᵈ`).
   - **Уровень 2 (`QuickXplain` + `HS-Tree Unified MBD`):** изолированный воркер `adapters.ocr.verifier.worker_cli` с квотой `256 МиБ` RSS (манифест `engines/math-solver/`: `OR-Tools CP-SAT v9.15.6755`, `num_workers = 1`, `random_seed = 42`, резервный `SCIP 10.0 Exact`, встроенный офлайн-фолбэк `exact_rational_mbd`).
   - **Уровень 3 (VoI-пробы и неизменность L1):** ранжирование проб $\text{VoI}(v) = \Delta H(v) / \text{cost}_{L3}(v)$ в точном `Decimal`, публикация ответов L3 новым слоем `lib_ir_overlay` без мутации `observed_value` (`applied_to_observed = false`).
   При статусе `exact`/`rounded`/`verified_exact` добавляется только сигнал — **повышение уверенности OCR (`+0.05`) запрещено**.

### Black-box калибровка VLM (`grc.py`)

Сырая вербализованная уверенность VLM отбрасывается (`strip_verbalized_confidence`). Используется **Geometric Risk Control (GRC)** по `K ∈ {3..5}` детерминированным геометрическим видам кропа с агрегацией поддержки моды `q(I)` и нормированной дисперсии редактирования `Δ(I)`. В платном контуре `cpu-hybrid-agent` (`max_retries = 0`): `EVPV` (`K=1`) на рядовом хвосте и предзарезервированный пакет `K=3` только на критических числовых целях с `arithmetic_mismatch`.

## 3. `Mondrian Cluster-LTT`, матрица потерь `Decimal` и `e-CUSUM`

Калибровка выполняется строго по целым `family_id` на изолированном сплите `development`/`eligible_amendment` (проверка `Krippendorff α ≥ 0.800`, 0 пересечений с `evaluation`; 60 семейств `evaluation` дают `CP_UCB ≈ 4.87% > 2%` и непригодны для калибровки).

- **Строгое правило автопринятия:** `c_i > λ` (не `≥`, гарантирует `L_f(1.0) = 0`), точные сравнения `Decimal` без ослабляющего допуска `+1e-15`.
- **Матрица потерь `LOSS_MATRIX_DECIMAL`:** `0.00` (точное совпадение), `0.05` (косметика), `0.30` (опечатка в описательном тексте), `1.00` (критическая ошибка / смешение `0-""-absent-gap` / `arithmetic_mismatch`).
- **Контур 2 (`calibration.py`, `risk_bounds.py`):** стратификация `(modality, criticality)` без отката `critical_numeric` к родительской страте; `ClusterConformalRiskControl` (`F_min = 49` / `98` при `α = 0.02`) и `ClusterLTT` (`Hoeffding–Bentkus`, `Clopper–Pearson`, `WSR` при `F ≥ 500`, `Fixed-Sequence Testing`, второй барьер на $R^{\text{sel}}$ с полом покрытия `φ ≥ 0.25`; `F_min = 149` / `217` / `252` для `α = 0.02` и `598` / `875` / `1013` для `α = 0.005`). Сертификаты сохраняются в `fs.pol_stratum_certificate` (миграция `013_pol_calibration_cert.sql`) по контракту `schemas/ocr/v1/calibration-certificate.json` (`calibration-certificate/1`) и инвалидируются при смене `verifier_sha`.
- **Онлайн-детектор сдвига (`drift.py`):** `FamilyECusumMonitor` (схема Shin–Ramdas по 4 безразметочным прокси `z_arith`, `z_disagr`, `z_high_risk`, `z_char_ent`, `η ∈ {5, 15, 30}`): `Green (< 20)`, `Amber (20..200, narrowing_only max(λ, λ_WCRC))`, `Red (≥ 200, fail-closed λ = 1.0, lib_gate.epoch++)`. Отложенные метки `rev_*` контролируются через `DelayedLabelConfidenceSequence` (Podkopaev–Ramdas).

## 4. Выравнивание адресов между версиями (`IoNew` и `set_IoU`)

При смене весов OCR старые и новые боксы слов/ячеек могут совпадать (1:1), расщепляться (1:N) или сливаться (N:1). В `adapters/ocr/layout/alignment.py` определены:

```text
Area(R)        = max(0, x1 − x0) · max(0, y1 − y0)
IoU(A, B)      = Area(A ∩ B) / Area(A ∪ B)
IoNew(A, B)    = Area(A ∩ B) / Area(B)
set_IoU(S, T)  = Area((⋃_{a ∈ S} a) ∩ (⋃_{b ∈ T} b)) / Area((⋃_{a ∈ S} a) ∪ (⋃_{b ∈ T} b))
```

`set_IoU` вычисляется **точно** разбиением плоскости на непересекающуюся координатную сетку по уникальным `x` и `y` координатам всех прямоугольников `S ∪ T` — без аппроксимаций и внешних библиотек. Результат сохраняется в таблицу `fs.lib_link` с отношением `alignment_link` (1:1), `alignment_split` (1:N) или `alignment_merge` (N:1) и `certainty ∈ [0, 1]`.

## 5. Детектор сдвига схемы таблицы (Hamming drift)

Каждая строка таблицы отображается в вектор грубых типов колонок `σ(r) = (t_1, …, t_k)`, где `t_j ∈ {empty, index, integer, decimal, unit, formula, text}` (`adapters/ocr/pipeline/document.py`).

Для эталонной сигнатуры `b` (мода по первым `baseline_rows` строкам) и текущей строки `s` вычисляется нормированное расстояние Хэмминга с учётом изменения ширины:

```text
m      = max(|b|, |s|)
d_H(b, s) = (1 / m) · Σ_{i=1}^m 1[b_i ≠ s_i]
```

(недостающие колонки кодируются маркером `<missing>`). Если `d_H(b, s) ≥ threshold` (по умолчанию `0.45`), создаётся `DriftAlert` с причиной `column_count_shift` или `column_type_drift`.

## 6. Инкрементальный DAG-пересчёт с *early cutoff*

В `adapters/ocr/pipeline/incremental.py` для каждого узла `v` хранится пара `(input_sha(v), output_digest(v))`:

- если `input_sha(v)` совпадает с Rev 1, зависимости `deps(v)` не менялись и ни один предок не изменил `output_digest` → узел переиспользуется (`reused`, 0 вычислений);
- если вход изменился, узел пересчитывается (`recomputed`); если при этом новый `output_digest(v)` **совпал** с Rev 1 → срабатывает **early cutoff** (`cutoff`), и все нижележащие агрегаты не пересчитываются.

## 7. Статистика кодировок TXT и метрики приёмки (`D15`)

- **Определение кодировки TXT (`crates/readers/src/office/encoding.rs`):** после проверки BOM, строгого UTF-8 и эвристики UTF-16LE/BE без BOM однобайтные кодировки `windows-1251`, `IBM866` и `KOI8-R` оцениваются линейной моделью по частотам русских букв (отдельные веса строчных и заглавных), частым русским биграммам и штрафам за смешение регистра внутри слова (главный дискриминатор `windows-1251` vs `KOI8-R`) и за символы псевдографики `\u2500..\u259f` (дискриминатор `windows-1251` vs `IBM866`).
- **Gradual Offloading (`tools/learning/offload.py`):**
  ```text
  accuracy_delta      = acc_tuned − acc_base
  offload_reduction_pp = (esc_rate_base − esc_rate_tuned) × 100
  admitted            = (wrong_address_tuned ≤ 0) ∧ (accuracy_delta ≥ 0)
  ```
- **Критерии независимой приёмки D15:** 60 независимых семейств (диапазон 50–100), согласованность разметчиков **Krippendorff α ≥ 0.800** (нижняя граница 95% ДИ), **cluster bootstrap по `family_id`**, верхние доверительные границы **Clopper-Pearson** для редких критичных ошибок и **Needleman-Wunsch aligned F1**. Подробнее: [Оценка и приёмка (D10/D15)](evaluation-protocol.md).
