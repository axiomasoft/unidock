# Независимая приёмка D15 (60+ семейств) и открытие штатного PDF/OCR (E05)

- **Позиция:** Задача 15 (Волна 6 — финальная аттестация и приёмка)
- **Зависит от:** [multipage-stitching-and-pss](../multipage-stitching-and-pss/README.md), [global-math-verification-solver](../global-math-verification-solver/README.md), [domain-modules-v2-isolation-extraction](../domain-modules-v2-isolation-extraction/README.md), [synthetic-chaos-benchmark-and-eval-hardening](../synthetic-chaos-benchmark-and-eval-hardening/README.md), [gpu-hybrid-qualification](../gpu-hybrid-qualification/README.md)
- **Разблокирует:** снятие флага закрытия штатного PDF/OCR по умолчанию
- **Источники:** `artifacts/research/25.12.2026/outputs/13.md`, `10.md`

## Цель

Провести независимую закрытую оценку на 60+ новых семействах документов по обновлённому протоколу [docs/internals/evaluation-protocol.md](../../docs/internals/evaluation-protocol.md), выпустить подписанный Паспорт качества релиза (`release-quality-passport/1.json`) и закрыть условия допуска `E05`/`D15`, блокирующие включение штатного PDF/OCR по умолчанию.

## Контекст

Базовые статгейты (`tools/eval/stats.py`), эталонные слепки (`schemas/eval/v1/reference-snapshot.json`), компаратор (`tools/eval/comparator.py`) и стенд (`tests/integration/sql/benchmark.sql`) проверены на синтетике. Перед живой приёмкой должны быть завершены доработки измерительного контура в [synthetic-chaos-benchmark-and-eval-hardening](../synthetic-chaos-benchmark-and-eval-hardening/README.md).

> **Критическое правило изоляции когорт (`10.md` + `13.md`):** закрытый сплит `evaluation` (60+ семейств) **никогда** не используется для подбора порогов калибровки `Cluster-LTT` (для них нужен отдельный сплит `development` размером `F ≥ 149–252` семейств на страту — см. [calibrated-uncertainty-clustered-ltt-drift](../calibrated-uncertainty-clustered-ltt-drift/README.md)).

## Критерии приёмки

- **Оптимальная разбивка по Нейману (60+ семейств, без пересечений с 71 входом регрессии и сплитом `development`):** `xlsx: 6`, `legacy: 6`, `text_pdf: 8`, `scan: 14`, `mixed: 11`, `word: 6`, `xml: 4`, `container: 5` (пилот на первых `15–20` слепых семьях для замера `ICC`/`ρ`; при `ρ < 0.50` — расширение до `100–120` семейств; при последовательной сертификации `Betting E-Process` — остановка на `75–99` семьях без p-hacking).
- **Разрыв кругового смещения `silver → gold`:** `25–30%` пула — чисто слепое двойное золотое ядро (`Pure Double-Blind Gold Core`, 2 разметчика без подсказок VLM и без таймера, слепой арбитраж 3-м экспертом); `70–75%` — кросс-семейный `silver` (`VLM_A ≠ VLM_L3` или детерм. ансамбль); `5–10%` скрытых приманок (`decoy_catch_rate ≥ 95%`).
- **4-канальный `Krippendorff α` (нижняя 95% кластерного бутстрэпа по `family_id`):** `α_role ≥ 0.800`, `α_decimal ≥ 0.900` (дискретное равенство + raw `≥ 97%` до арбитража), `γ_2D/α_IoU ≥ 0.850`, `α_struct ≥ 0.900`.
- **Эталоны `reference-snapshot/1` (вне Git + `SHA256SUMS`)** и **10/10 пройденных мутантов валидатора** (`M1–M10`).
- **Суверенитет Уровня 1 и мета-аудит компаратора:** 5-компонентный вектор вето + DAG порядка чтения (`NW F1` выведен из стоп-гейтов); 50-парный `comparator_meta_eval_v1` (`FNR_crit == 0%`, `PC ≥ 0.95`, `CALM RR ≥ 0.95`, `α_gray ≥ 0.85`); `swap-A/B` на Уровне 2.
- **Статистический вывод:** `Cluster-Robust StratPPI++` (или `Predict-Then-Debias Bootstrap` при `n_k < 15`), `Anytime-Valid Betting E-Process` ($E_t \ge 20$ на $H_0: p_{\text{crit}} \ge 5\%$), 2-уровневый Gatekeeping (`Holm–Bonferroni` FWER `≤ 0.05` + `BH` FDR `q ≤ 0.05`), `0` ложных подтверждений критичных чисел, `0` `pending`/`unknown`, доказанная идентичность участников.
- **Подписанный Паспорт качества релиза (`release-quality-passport/1.json`):** 7 обязательных блоков, офлайн-аттестация `in-toto/SLSA v1.2` + `CycloneDX ML-BOM`.

## Чеклист

- [ ] Сформировать закрытый манифест 60+ новых семейств по перераспределённой матрице Неймана (`6/6/8/14/11/6/4/5`) вне Git и подтвердить `0` пересечений `family_id` с регрессией и `development`.
- [ ] Провести пилот на первых `15–20` слепых семьях для оценки `ICC`, `ρ` и принять решение о бюджете (`60` vs `100–120` или остановка по `Betting E-Process`).
- [ ] Сформировать `Pure Double-Blind Gold Core (25–30%)` + кросс-семейный `silver` (`VLM_A ≠ VLM_L3`) + `5–10%` приманок (`decoy_catch_rate ≥ 95%`); подтвердить все 4 канала `Krippendorff α`.
- [ ] Подготовить полные эталоны `reference-snapshot/1` (вне Git + `SHA256SUMS`) с проверкой 5-компонентным вектором вето и DAG порядка чтения.
- [ ] Пройти `10/10` мутационных тестов валидатора и 50-парный `comparator_meta_eval_v1` с `swap-A/B`.
- [ ] Прогнать полную парную матрицу `источники × маршруты × повторы` (`M1–M4`) через `tools/eval/study.py` и `tests/integration/postgres.py`.
- [ ] Рассчитать `Cluster-Robust StratPPI++`, `Betting E-Process`, `Holm–Bonferroni`/`BH`, подтвердить отсутствие смешения с калибровочным сплитом `development`.
- [ ] Выпустить и верифицировать подписанный `release-quality-passport/1.json` (`tools/eval/emit_passport.py`); зафиксировать решение о допуске или ограничениях штатного PDF/OCR в `docs/reference/readiness.md`.

## Готовый CLI приёмки

После сбора реальной закрытой выборки (60+ семейств), слепой разметки людей и доработок [synthetic-chaos-benchmark-and-eval-hardening](../synthetic-chaos-benchmark-and-eval-hardening/README.md) используйте `tools/eval/acceptance.py` и `tools/eval/emit_passport.py`:

```bash
python3 -B -m tools.eval.acceptance validate-manifest /abs/path/manifest.json
python3 -B -m tools.eval.acceptance check-annotations /abs/path/ratings.json
python3 -B -m tools.eval.acceptance promote-archive /abs/path/silver /abs/path/gold --boxes /abs/path/boxes.json
python3 -B -m tools.eval.acceptance evaluate-gates /abs/path/records.json /abs/path/ratings.json --out target/reports/d15-verdict.json
python3 -B -m tools.eval.emit_passport target/reports/d15-verdict.json --out target/reports/release-quality-passport.json
```
