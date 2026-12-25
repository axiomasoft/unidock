# Калиброванная уверенность, `Mondrian Cluster-LTT` по `family_id` и `e-CUSUM`

- **Позиция:** Задача 11 (Волна 4 — ML, каскад и математические гарантии)
- **Зависит от:** [local-ml-ocr-and-exact-unlearning](../local-ml-ocr-and-exact-unlearning/README.md), [blind-first-vlm-cascade-and-routing](../blind-first-vlm-cascade-and-routing/README.md), [global-math-verification-solver](../global-math-verification-solver/README.md)
- **Разблокирует:** [domain-modules-v2-isolation-extraction](../domain-modules-v2-isolation-extraction/README.md), [synthetic-chaos-benchmark-and-eval-hardening](../synthetic-chaos-benchmark-and-eval-hardening/README.md), [gpu-hybrid-qualification](../gpu-hybrid-qualification/README.md)
- **Источники:** `artifacts/research/25.12.2026/outputs/10.md`, `07.md`, `08.md`, `12.md`
- **Слот миграции PG 19:** `migrations/pg19/013_pol_calibration_cert.sql`

## Цель

Заменить эвристические веса уверенности (`0.6*min+0.4*mean`, потолки `0.45/0.35/0.55/0.60`, `+0.08`, `+0.05`) и недействительный на кластеризованных сканах ячейковый `ConformalCalibrator` двухконтурной системой: 3-слойный оценщик (`veto` → `LightGBM 4.7.0` → `Beta`/`IVAP`) + `Mondrian Cluster-LTT` по целым `family_id` (строгое `c > λ`, `fail-closed` при нехватке семейств), `GRC` для VLM и онлайн-детектор сдвига `e-CUSUM`.

## Контекст и сверка с `HEAD`

- В `adapters/ocr/cascade/confidence.py` (349 строк — нужно декомпозировать до `≤ 500` строк на модуль!) на `HEAD` дословно присутствуют `0.6*min + 0.4*mean`, `+0.08`, `+0.05` (строки `129–131`), потолки `0.45/0.35/0.55/0.60` и ячейковый `ConformalCalibrator` с нестрогим `c >= lam`.
- **Доказанный провал i.i.d. калибровки:** эффект дизайна достигает `D = 479.5` (`n_eff = 21.8` вместо `10 450`); при `10%` деградированных семейств ячейковый CRC нарушает бюджет `α = 0.02` в `18–62%` калибровок. Условный риск $R^{\text{sel}}(\lambda)$ немонотонен.
- **Обязательное соблюдение `AGENTS.md` L0 #2 и #4:** предложенное в `10.md` имя таблицы `fs.cal_stratum_certificate` нарушает L0 — переименовать в **`fs.pol_stratum_certificate`** (префикс `pol_`). Веса `LightGBM` / `Beta` / `IVAP` и JSON-сертификаты **нельзя** хранить в `adapters/` — только в `pol_*` и/или реестре артефактов (`engines/`) по `model_sha`.
- **60 семейств `evaluation` непригодны для калибровки!** Даже при `0` ошибок `Cluster-LTT 95%` по 60 семействам даёт `4.87% > 2%`. Калибровка ведётся **строго** на отдельном сплите `development`/`eligible_amendment`; недонаполненные страты честно сидят в `fail-closed` (`λ = 1.0`).

## Архитектурные решения

### Принято
1. **Контур 1 — 3-слойный оценщик уверенности (обучение на `development`/`eligible_amendment` в `bwrap`, 1 поток, `GroupKFold(family_id)`):**
   - *Слой 1 (жёсткое необучаемое вето):* `arithmetic_mismatch` или `gap`/`unreadable` → `veto_escalate = True` (`c = 0.0`).
   - *Слой 2 (мета-скорер):* **`LightGBM 4.7.0`** (MIT, `max_depth=3..4`, `min_child_samples>=50`, `binary_logloss`, нативный `NaN`) поверх ~25 признаков (статистики слов, согласие с поправкой Киша, логит `MultiTaskCellCriticV2`, визуальные признаки кропа, `balance_status`/`balance_degree` из [global-math-verification-solver](../global-math-verification-solver/README.md) без `+0.05`, непрерывные `table_schema_hamming_dist`/`col_width_drift_pct`/`page_boundary_row_flag` из `adapters/ocr/pipeline/document.py`).
   - *Слой 3 (пост-калибратор):* **`Beta Calibration`** (`< 500` семейств) → **`Inductive Venn-Abers (IVAP)`** LUT (подавать консервативную нижнюю границу $p_0$).
2. **Контур 2 — `Mondrian Cluster-LTT` по целым `family_id`:**
   - Стратификация `(modality, criticality)` (`critical_numeric` $\alpha = 0.02 \to 0.005$ без отката к родительской страте; `non_critical_text` $\alpha = 0.05..0.10$).
   - **Строгое правило автопринятия `c_i > λ`** (НЕ `>=`, гарантирует $L_f(1.0) = 0$).
   - Предметно-нейтральная матрица потерь в точном `Decimal` (`0.00` точное совпадение, `0.05` косметика, `0.30` опечатка в описательном тексте, `1.00` критическая ошибка — цифра/знак/запятая/разряд/единица/`0-""-absent-gap`/`arithmetic_mismatch`).
   - Автономная реализация (~180 строк на `stdlib + numpy`, без `MAPIE`/`netcal`/`scipy` в критическом пути сертификации): границы **`Hoeffding–Bentkus`** + точный **`Clopper–Pearson`** + **`Fixed-Sequence Testing (FST)`** (при `F ≥ 500` и $\hat{R}>0$ опция **`WSR`**), плюс второй барьер на $R^{\text{sel}}$ с контролем покрытия `φ ≥ 0.25..0.50`.
   - **Жёсткие пороги размера `development` (`B=1.0, δ=0.05`, иначе `fail-closed λ = 1.0`):** `Cluster-CRC` `F_min = 49` (`98` при $\hat{R}=0.5\alpha$); `Cluster-LTT` `F_min = 149` (при $S=4$ стратах: `217`, при $S=8$: `252`; для $\alpha=0.005$: `598`/`875`/`1013`).
3. **Black-box калибровка VLM (`GRC`):** сырая вербализованная уверенность запрещена. В `gpu-hybrid`: **`Geometric Risk Control (GRC)`** ($K=3..5$ геометрических видов кропа → поддержка моды $q(I)$ и дисперсия редактирования $\Delta(I)$). В платном `cpu-hybrid-agent` (`max_retries=0`): `EVPV` на рядовом хвосте + предзарезервированный пакет $K=3$ только на критических итогах с `arithmetic_mismatch`.
4. **Онлайн-детектор сдвига `e-CUSUM` (4 безразметочных прокси по `family_id`):** $Z^{\text{arith}}$, $Z^{\text{disagr}}$, $Z^{\text{high-risk}}$, $Z^{\text{char-ent}}$ (`η ∈ {5,15,30}`). 3 ступени: `Green (< 20)` — штатный $\hat{\lambda}$; `Amber (20..200)` — **строго `narrowing_only`** $\max(\hat{\lambda}, \hat{\lambda}^{\text{W-CRC}})$; `Red (≥ 200)` — немедленный `fail-closed λ = 1.0`, `lib_gate.epoch++`, перекалибровка на свежих семействах. Внешний аудит по отложенным меткам `rev_*` — `Confidence Sequences` (`Podkopaev–Ramdas`).

## Объём работ и целевые файлы

- Декомпозиция `adapters/ocr/cascade/confidence.py` → `adapters/ocr/cascade/{scoring,calibration,drift,grc}.py` (`≤ 500` строк каждый; удалить эвристики `0.6*min+0.4*mean`, `+0.08`, `+0.05`, потолки `0.45/0.35/0.55/0.60`, нестрогий `>=`); обновить `cascade.py` и `hybrid_runner.py` под 3-зонную маршрутизацию и словарь сертификатов по стратам.
- `adapters/ocr/pipeline/document.py` — экспортировать непрерывные `table_schema_hamming_dist`, `col_width_drift_pct`, `page_boundary_row_flag`.
- `migrations/pg19/013_pol_calibration_cert.sql` + `migrations/pg19/SHA256SUMS` — таблица **`fs.pol_stratum_certificate`** (`pol_version`, `lib_gate.epoch`, fail-closed `CHECK`, `GRANT` для `fs_coordinator`).
- `schemas/ocr/v1/calibration-certificate.json` (новый) + обновить `schemas/SHA256SUMS`.
- `tools/eval/calibration_metrics.py` (новый, без plan-кодов в имени!) + интеграция в `tools/eval/stats.py` — `smECE`, `ACE`, `MCE@tail`, `Brier (REL−RES+UNC)`, `NLL` (вес `1/F`), `AUGRC`, `Worst-Stratum Cov@α`, `hoeffding_bentkus_ucb`, `Pre-Calibration Power Check`.
- Скрипт обучения мета-скорера и сертификации порогов в `tools/learning/` (проверка изоляции `family_id` от `evaluation`, веса вне `adapters/`).

## Критерии приёмки

- Детерминированный контрпример кластеризации (10 семейств, 1 плохое) переводится `Cluster-CRC`/`Cluster-LTT` в `fail-closed λ = 1.0`.
- Строго консервативное сравнение `risk <= alpha` без ослабляющей погрешности `float` (`+1e-15`); потеря $\ell(y, \hat{y})$ для чисел — точный `Decimal`.
- Все `development`-выборки проверяются на `Krippendorff α ≥ 0.800` и отсутствие пересечений `family_id` с `evaluation`.
- `e-CUSUM` на тесте (`μ_0=0.01`, порог `200`): ложные тревоги `< 1%` на `200` семействах; детекция скачка брака `2%/3%/5%/10%` со средней задержкой `~31/16/9/5` семейств.
- `pol_stratum_certificate` инвалидируется при изменении `global-math-verification-solver` или переключении `Red`.

## Открытые вопросы и риски

- Переходный режим `Cluster-CRC` (`F_min=49`) vs строгий `fail-closed` до набора `149–252` семейств для `Cluster-LTT`.
- Нечисловые ТЗ без контрольных сумм (ослабленный `Z_arith` требует периодического ручного аудита).
- Офлайн-пиннинг `LightGBM 4.7.0` и `scikit-learn` (детерминизм в `bwrap`, `RSS ≤ 256 МиБ`).

## Чеклист

- [ ] Создать `migrations/pg19/013_pol_calibration_cert.sql` (`fs.pol_stratum_certificate` с префиксом `pol_`, привязка к `lib_gate.epoch` и `pol_version`) и обновить `migrations/pg19/SHA256SUMS`.
- [ ] Добавить `schemas/ocr/v1/calibration-certificate.json` и обновить `schemas/SHA256SUMS`.
- [ ] Разбить `adapters/ocr/cascade/confidence.py` на `{scoring,calibration,drift,grc}.py`, удалив все эвристические веса, потолки и бонус `+0.05`.
- [ ] Экспортировать непрерывные признаки дрейфа схемы из `adapters/ocr/pipeline/document.py`.
- [ ] Реализовать `ClusterConformalRiskControl`, `ClusterLTT` (HB/CP + FST, строгое `c > λ`, второй барьер на $R^{\text{sel}}$), `GRC` и `FamilyECusumMonitor` (`Green`/`Amber`/`Red`).
- [ ] Перевести `cascade.py` и `hybrid_runner.py` на 3-зонную маршрутизацию по стратам `(modality, criticality)` и пакеты `GRC` (`K=3`, `0` ретраев).
- [ ] Добавить `tools/eval/calibration_metrics.py` (`smECE`, `ACE`, `MCE@tail`, `Brier`, `NLL`, `AUGRC`, `Worst-Stratum Cov@α`, `Pre-Calibration Power Check`).
- [ ] Настроить обучение `LightGBM 4.7.0` + `Beta`/`IVAP` в `bwrap` (`GroupKFold(family_id)`, веса вне `adapters/` по `model_sha`) и пройти тест кластерного контрпримера и `e-CUSUM`.
