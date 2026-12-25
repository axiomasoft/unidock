# Синтетический хаос-корпус, 10 мутантов, усиленный компаратор и паспорт качества

- **Позиция:** Задача 13 (Волна 5 — измерительный контур приёмки)
- **Зависит от:** [pdf-internals-gatekeeper-render-sandbox](../pdf-internals-gatekeeper-render-sandbox/README.md), [spreadsheets-formulas-core-neutrality](../spreadsheets-formulas-core-neutrality/README.md), [calibrated-uncertainty-clustered-ltt-drift](../calibrated-uncertainty-clustered-ltt-drift/README.md), [domain-modules-v2-isolation-extraction](../domain-modules-v2-isolation-extraction/README.md)
- **Разблокирует:** [d15-independent-acceptance](../d15-independent-acceptance/README.md)
- **Источники:** `artifacts/research/25.12.2026/outputs/13.md`, `10.md` (§eval)

## Цель

Устранить измерительные слепые пятна приёмки (`NW F1` в стоп-гейтах, скалярный `Krippendorff α`, отсутствие `swap-A/B` и мутационных тестов, круговое смещение `silver → gold`, наивный i.i.d. `PPI++`, широкие ДИ на малых стратах), создав доменно-нейтральный параметрический хаос-генератор `tools/chaos_gen/`, 10 мутационных тестов валидатора, усиленный двухуровневый компаратор, 4-канальный IAA, `Cluster-Robust StratPPI++` + `Betting E-Process` и подписанный `release-quality-passport/1.json`.

## Контекст и сверка с `HEAD`

- `schemas/eval/v1/protocol.json` содержит старую разбивку `14/8/7/8/8/6/5/4`, блокирующий `min_aligned_f1: 0.92` и `release: false`.
- `tools/eval/stats.py` считает только скалярный `Krippendorff α` с unit-level бутстрэпом (не по `family_id`) и без `CR-StratPPI++` / `Betting E-Process` / `Holm`/`BH`.
- `tools/eval/silver_to_gold.py` (`AgyNeonDraftProvider`) промоутит напрямую в `gold_verified` без чисто слепого ядра, кросс-семейного запрета и приманок.
- `tools/eval/comparator.py` не имеет `Silent-Swap`, `Scale-Normalized Decimal`, `State-Tetrad`, `Author-Error Faithfulness`, `Global Modifier Recall`, DAG порядка чтения и `swap-A/B` на Уровне 2.
- `tools/eval/acceptance.py` держит `NW F1` как блокирующий стоп-гейт (`aligned_f1_below_min`) и не выпускает `release-quality-passport/1.json`.
- **Жёсткие ограничения `AGENTS.md` и `tests/check_repo.py`:** в `tools/` запрещены `.json`/`.sql`/`.lock`, предметная лексика (`ндс`, `руб`, `наименование`, `расцен`, `чел.-ч`, `маш.-ч`, `agelto`), файлы `> 500` строк и plan-коды (`d15`, `e05`, `stage*`) в именах `.py`! Генератор `tools/chaos_gen/` обязан быть **доменно-нейтральным** (предметные пресеты подаются снаружи).

## Архитектурные решения

### Принято (Вариант C — трёхконтурный протокол верификации)
1. **Параметрический синтетический хаос-генератор `tools/chaos_gen/`:** `Single-Source Dual Emitter` на едином `DocIR` (`Decimal`, тетрада `0 | "" | absent | gap`, глобальные модификаторы, `author_error_in_source = true`), детерминированный ключ `SHA-256(master_seed || family_idx || doc_idx)`, **12 независимых осей сложности** (латинский гиперкуб, `200+` семейств/день в CI, ночной профиль до 500 стр.). Стек: `Typst 0.12–0.15` + `pikepdf 10.x` (враждебные PDF: битый `ToUnicode`, `Tr=3`, `OCG`/`OCMD`, белые перекрытия, `Form XObject`) + `PyMuPDF 1.28.2` (только в офлайн-генераторе фикстур, не в рантайме!) + `Augraphy 8.2.6` + **собственный аналитический warp** (`persp ∘ cyl ∘ rot+skew`, 16-вершинный `polygon_mpt`, самоконтроль `< 0.00051 pt`) + `rust_xlsxwriter` (битые кэши формул) + `openpyxl` + `odfpy` (`repeated=1024`) + `python-docx` (`w:ins`/`w:del`/`w:vanish`/`mc:AlternateContent`).
2. **10 обязательных мутационных тестов валидатора и компаратора (`tools/eval/mutations.py`, `M1–M10`):** потеря запятой, потеря минуса, скрытая перестановка цен при равном итоге, удаление сноски масштаба, тихий подгон авторской ошибки (`3×8=25→24`), подмена `absent`/`gap` на `0`/`""`, перестановка 2 строк, утечка `family_id` под новым SHA-256, `CALM` swap + `3×` многословность на Уровне 2, ловушка интервального `Krippendorff α = 1.0`. Выживание любого мутанта (`< 10/10`) → **`FAIL-CLOSED`**.
3. **Суверенитет Уровня 1 и усиленный компаратор (`tools/eval/comparator.py`):** вывод `NW F1` из стоп-гейтов. Блокирующее ядро Уровня 1 — **5-компонентный вектор вето**: (`Key-Bound Exact Decimal`, `Scale-Normalized Exact Decimal`, `Silent-Swap Detector`, `State-Tetrad Exact Match`, `Author-Error Faithfulness`, `Global Modifier Recall`) + **DAG частичного порядка чтения** (`ISDR/GSDR` + `XY-Cut++`: независимые блоки при `set_IoU ≥ 0.85` → `layout_equivalent` без Уровня 2). `GriTS_Top/Loc`, `TEDS-Struct` и `CDM` — диагностика. На Уровне 2 (`< 5%` нечисловой серой зоны): кросс-семейный судья / `PoLL`, `temp = 0`, **обязательный `swap-A/B`** (любой флип → `human_escalation`). Мета-валидация на **`comparator_meta_eval_v1` (50 пар: 15 eq / 15 sem_loss / 20 crit)**.
4. **Разрыв кругового смещения `silver → gold` и 4-канальный IAA:**
   - `Pure Double-Blind Gold Core` (`25–30%` пула, минимум `60` семейств, 2 разметчика с нуля без подсказок VLM и без таймера, стратифицированная выборка страниц для 500-стр. PDF с $\pi_{g,p}$, слепой арбитраж 3-м экспертом).
   - Кросс-семейный `silver` (`70–75%`, `VLM_A ≠ VLM_L3` или детерм. ансамбль) + инъекция **`5–10%` скрытых приманок** (`decoy_catch_rate < 95%` → отбраковка всей партии разметчика).
   - **4-канальный `Krippendorff α`** (нижняя 95% **кластерного бутстрэпа по `family_id`**): `α_role ≥ 0.800`, `α_decimal ≥ 0.900` (дискретное равенство + raw `≥ 97%`), `γ_2D/α_IoU ≥ 0.850`, `α_struct ≥ 0.900`.
5. **Статистический вывод (`CR-StratPPI++` + `Betting E-Process` + Нейман + Gatekeeping):**
   - Запрет наивного i.i.d. `PPI++` (покрытие 95% ДИ падает до `56%` на кластерах). Внедряется **`Cluster-Robust StratPPI++`** (сэндвич по `family_id`, покрытие `94.6%`, экономия разметки `50–66%`; при `n_k < 15` — `Predict-Then-Debias Bootstrap`) + опциональный `Active Statistical Inference` ($\tau \in [0.15, 0.25]$).
   - Перераспределение 60 семейств по Нейману (`-32.7%` дисперсии): `xlsx:6, legacy:6, text_pdf:8, scan:14, mixed:11, word:6, xml:4, container:5` (целевой масштаб `120`: `8/8/16/32/32/8/8/8`).
   - **`Anytime-Valid Betting E-Process`** для $H_0: p_{\text{crit}} \ge 5\%$ по `family_id` ($E_t \ge 20$ достигается за `75–99` семейств вместо `200`).
   - 2-уровневый Gatekeeping: первичное (`M2–M4 vs M1`) — **`Holm–Bonferroni` / `e-Holm` (`FWER ≤ 0.05`)**; вторичное — **`Benjamini–Hochberg` (`FDR q ≤ 0.05`)**.
6. **Подписанный Паспорт качества релиза (`release-quality-passport/1.json`):** `tools/eval/emit_passport.py`, офлайн-аттестация `in-toto Statement v1 / SLSA v1.2` + `CycloneDX ML-BOM / Croissant`, 7 обязательных блоков (`provenance`, `cohort_isolation_proof`, `chaos_and_mutation_gate`, `comparator_meta_eval`, `annotation_iaa_audit`, `disaggregated_metrics_and_ci`, `known_blind_spots`).

## Объём работ и целевые файлы

- `tools/chaos_gen/` (новый доменно-нейтральный подпакет, файлы `≤ 500` строк) — `DocIR`, генераторы 12 осей, аналитический warp `< 0.00051 pt`.
- `tools/eval/{iaa,ppi,eprocess,gatekeeping,mutations,emit_passport}.py` (новые, без plan-кодов в именах, каждый `≤ 500` строк) + рефакторинг `tools/eval/{stats,stats_math,comparator,silver_to_gold,acceptance}.py`.
- `schemas/eval/v1/protocol.json` (перераспределение Неймана, 4-канальные пороги IAA), `schemas/eval/v1/reference-snapshot.json` (`polygon_mpt`, `value_state`, `scale_factor`, `author_error_in_source`, `global_modifiers`, `strict_order_edges`), `schemas/eval/v1/release-quality-passport.json` (новый) + обновить `schemas/SHA256SUMS`.
- `tests/unit/{test_eval_acceptance,test_reference_snapshots}.py`, `tests/verify-eval.sh`, `.github/workflows/{ci,deep-checks}.yml`.

## Критерии приёмки

- `validator_mutation_score == 10/10`; `inverse_warp_error < 0.00051 pt`.
- `comparator_meta_eval_v1` (50 пар): `FNR_crit == 0%` (`20/20`), `PC ≥ 0.95`, `CALM RR ≥ 0.95`, `α_gray ≥ 0.85`.
- `NW F1` выведен из блокирующих стоп-гейтов; `0` пересечений `family_id`.
- `release-quality-passport/1.json` генерируется и проверяется офлайн-верификатором подписи.
- `test_package_boundary` и `check_repo` зелёные (0 доменной лексики и `.json`/`.sql` в `tools/`).

## Открытые вопросы и риски

- Эмпирическая калибровка `ICC`, `ρ` на пилоте из первых `15–20` слепых семейств (если `ρ < 0.50`, слепой бюджет расширяется до `100–120`).
- `sim-to-real gap` синтетического warp/`Augraphy` vs реальные фото (целевой разрыв `≤ 15 п.п.`).
- Политика сертификации малых детерминированных страт (`xml:4`, `container:5`).

## Чеклист

- [x] Реализовать доменно-нейтральный генератор `tools/chaos_gen/` (12 осей, `Single-Source Dual Emitter`, аналитический warp `< 0.00051 pt`, без `.json` и сметной лексики в `tools/`).
- [x] Реализовать 10 мутационных тестов валидатора и компаратора в `tools/eval/mutations.py` (`M1–M10`, `< 10/10 → FAIL-CLOSED`).
- [x] Усилить `tools/eval/comparator.py` (5-компонентный вектор вето, DAG порядка чтения, `swap-A/B`, кросс-семейный Уровень 2) и добавить 50-парный `comparator_meta_eval_v1`.
- [x] Добавить `tools/eval/{iaa,ppi,eprocess,gatekeeping}.py` (4-канальный `Krippendorff α` с кластерным бутстрэпом, `CR-StratPPI++`, `Predict-Then-Debias Bootstrap`, `Active Statistical Inference`, `Betting E-Process`, `Holm`/`BH`).
- [x] Обновить `tools/eval/silver_to_gold.py` (`Pure Double-Blind Gold Core 25–30%`, кросс-семейный `silver`, инъекция `5–10%` приманок с порогом `decoy_catch_rate ≥ 95%`).
- [x] Обновить `schemas/eval/v1/{protocol,reference-snapshot}.json`, добавить `schemas/eval/v1/release-quality-passport.json` и обновить `schemas/SHA256SUMS`.
- [x] Реализовать `tools/eval/emit_passport.py`, вывести `NW F1` из стоп-гейтов `acceptance.py`, подключить ежедневный хаос-прогон и мутантов в `.github/workflows/{ci,deep-checks}.yml`.

## Фактический итог выполнения

- **Ветка:** `supervisor/synthetic-chaos-benchmark-and-eval-hardening` (база `bfef810ded79eb75d9e8c00320592c7668e5b993`).
- **Коммиты реализации:**
  - `ebcdff0` — `feat(schemas): update eval v1 protocol/snapshot schemas and add release-quality-passport`
  - `d334f23` — `feat(chaos-gen): add domain-neutral 12-axis Single-Source Dual Emitter with analytical warp`
  - `4d97304` — `feat(eval): add 4-channel IAA, CR-StratPPI++, Betting E-Process, and 2-level gatekeeping`
  - `225bc10` — `feat(eval): harden comparator with 5-component veto, reading-order DAG, swap-A/B, and 50-pair meta-eval`
  - `2c5a55c` — `feat(eval): harden silver-to-gold with blind gold core, cross-family silver, and decoy audit`
  - `8472768` — `feat(eval): add 10 validator/comparator mutations, passport emitter, and acceptance/CI wiring`
  - `ef90713` — `test(eval): add comprehensive unit tests for chaos generator, mutations, stats, comparator, and passport`
- **Пройденные проверки:**
  - `python3 -B -m tests.check_repo` → OK (`backlog: 16 tasks`, `hygiene: OK, baseline: 4, migrations: 14, schemas: 37 (core: 19)`, `markdown: 51, local links: 347, errors: []`).
  - `sha256sum --quiet -c schemas/SHA256SUMS` → OK (37/37).
  - `cargo fmt --all --check` → OK (Rust-крейты не изменялись).
  - `python3 -B -m unittest tests.unit.test_package_boundary tests.unit.test_ci_contract tests.unit.test_eval_acceptance tests.unit.test_reference_snapshots tests.unit.test_release_gates tests.unit.test_chaos_gen tests.unit.test_eval_hardening tests.unit.test_calibrated_uncertainty_ltt_drift` → `Ran 62 tests ... OK`.
  - `python3 -B -m tools.eval.mutations` → `score_label: "10/10"`, `passed: true`, `fail_closed: false`.
  - `python3 -B -m tools.eval.comparator_meta` → `pairs_total: 50`, `crit_caught: 20/20`, `fnr_crit: 0.0`, `pc: 1.0`, `calm_rr: 1.0`, `alpha_gray: 1.0`, `passed: true`.
  - `python3 -B -m tools.chaos_gen --profile ci-daily --count 200 --verify-only` → `families: 200`, 8 форматов, `max_inverse_warp_error_pt: 2.5421149729252077e-13` (`< 0.00051 pt`), `ok: true`.
  - `python3 -B -m tools.eval.stats` → `gates_ok: true`, `n_families: 60`, `cp_upper_one_sided_0_60: 0.048703`.
  - `tools.eval.emit_passport` CLI (`--verify` и `--verify-file`) → `ok: true` (офлайн-подпись и верификация Ed25519 + JSON Schema Draft 2020-12).
  - `Betting E-Process`: чистый поток достигает `E_t >= 20` на семействе `78` (в окне `75–99`); эмпирическая ошибка I рода под `H0: p=0.05` — `7/400 = 0.0175`.
- **Честные внешние ограничения офлайн-хоста:** пакеты `typst`, `pikepdf`, `fitz` (PyMuPDF), `augraphy`, `rust_xlsxwriter`, `openpyxl`, `odfpy`, `python-docx`, `numpy`, `scipy` отсутствуют в офлайн-окружении (`gs`, `PIL 10.2.0`, `cryptography 41.0.7`, `jsonschema 4.26.0` доступны). Реализованы полностью функциональные чистые Python/Pillow-эмиттеры (валидные PDF 1.7 с ловушками `ToUnicode`/`Tr=3`/`OCG`/`OCMD`/белым перекрытием/`Form XObject`/растровыми сканами, XLSX со stale formula cache и скрытым листом, ODS с `table:number-columns-repeated="1024"`, DOCX с `w:ins`/`w:del`/`w:vanish`/`mc:AlternateContent`, XML, вложенные ZIP) и хуки детекции `probe_pdf_backends()` / `probe_office_backends()`. Реальная закрытая приёмка `D15` на 60+ реальных семействах с двойной слепой разметкой остаётся предметом задачи `d15-independent-acceptance`.
