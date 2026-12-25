# Локальный ML/OCR стек (`PP-OCRv6`), `MultiTaskCellCriticV2` и `Exact Unlearning`

- **Позиция:** Задача 8 (Волна 4 — ML, каскад и математические гарантии)
- **Зависит от:** [scan-geometry-reversible-pipeline](../scan-geometry-reversible-pipeline/README.md), [hybrid-table-structure-recognition](../hybrid-table-structure-recognition/README.md)
- **Разблокирует:** [blind-first-vlm-cascade-and-routing](../blind-first-vlm-cascade-and-routing/README.md), [calibrated-uncertainty-clustered-ltt-drift](../calibrated-uncertainty-clustered-ltt-drift/README.md), [gpu-hybrid-qualification](../gpu-hybrid-qualification/README.md)
- **Источники:** `artifacts/research/25.12.2026/outputs/07.md`

## Цель

Заменить устаревшую связку `Tesseract lstmtraining` + 1-битная Keras/LiteRT CNN (`32×112×1`) современным локальным стеком CPU/GPU (`PP-OCRv6` поверх `OpenVINO FP32`/`ORT` + условный 2-й голос + `MultiTaskCellCriticV2` RGB `48×192×3`), внедрить 2-контурное дообучение без катастрофического забывания (`LoRA` от `v0` + replay `70–80%`), доменно-нейтральный генератор синтетики, доказательный `Exact Unlearning` (`grant.revoked`) и статгейт Холма–Бонферрони для `Gradual Offloading`.

## Контекст и сверка с `HEAD`

- `adapters/ocr/engines/worker.py::paddle()` — заглушка (`RuntimeError("paddle_unavailable")`).
- `tools/learning/train.py` учит `tesseract lstmtraining --max_iterations 160 --sequential_training` (деградация редких кириллических букв после ~400 итераций) и 1-битную Keras CNN `32×112×1 → .tflite`.
- `tools/learning/isolate.py` поддерживает только CPU `bwrap`; `registry.py::choose()` требует `c["gpu"] is False`, а `impacted()` ищет по `grant`/`grant_id`, а не по целому `family_id`.
- `tools/learning/offload.py` сравнивает только `pair_accuracy` и `wrong_address` (нет 5 защищённых классов и поправки Холма–Бонферрони).
- `tools/learning/store.py` и `adapters/ocr/engines/tess_profile.py` содержат прямые вызовы `tempfile.TemporaryDirectory` вместо `ops.scratch.Scratch` (L0 #5).
- `engines/learning/requirements.txt` пинит `tensorflow-cpu==2.20.0`, `keras==3.16.0`, `ai-edge-litert==2.0.3`, `onnxruntime==1.23.2` (нет `torch`, `openvino`, `augraphy`, `lightgbm`).

## Архитектурные решения

### Принято
1. **L1 CPU OCR (Apache-2.0 / MIT):**
   - Основной движок: **`PP-OCRv6`** (`PP-OCRv6_small/medium_det` + `metrika-labs/PP-OCRv6_rec_cyrillic`, вход `h = 48 px`, сохранение полных CTC-логитов `T×V`) поверх **`OpenVINO FP32`** на x86 (`RapidOCR`, `1.40–1.44×` к PyTorch, `> 99.6%` посимвольной идентичности) или **`ONNX Runtime CPU`** на ARM64.
   - Специализированный кириллический словарь **без латинских гомоглифов** (`А/A`, `В/B`, `С/C`, `Е/E`, `К/K`, `М/M`, `Н/H`, `О/O`, `Р/P`, `Т/T`, `Х/X`), с `−`, `–`, `,`, `.`, `×`, `²`, `³`, `№`, `∅`, `%` и флагом `mixed_script`.
   - Зафиксированный fallback L1: **`eslav_PP-OCRv5_mobile_rec`** (Apache-2.0, `14 МБ`), если `PP-OCRv6_rec_cyrillic` уступит `> 0.5 п.п.` CER на `6 pt`.
   - Условный 2-й голос (только на низкой марже top-1/top-2 CTC): **`PARSeq-Russian ONNX`** (Apache-2.0, `~23.8M`) или **`Tesseract 5.5.5`** (`--oem 1 --psm 7 -c lstm_choice_mode=2`). **`lstmtraining` полностью удалить из `tools/learning/`**.
2. **Критик №2 (`MultiTaskCellCriticV2`, замена 1-битной CNN):** ONNX/OpenVINO FP32 (`~3–5 МБ`, **`< 5 мс/кроп`** на 1 потоке CPU; статическое INT8 запрещено без профилирования). Входы: RGB-кроп **`48×192×3`** + кандидаты `(y1, y2)` (Char-Emb + depthwise-separable 1D-CNN) + 16 мета-признаков → энкодер `PP-LCNet` / `MobileNetV3-Small` + **FiLM** → 3 головы: (A) калиброванная температурой $T_A$ `p_err`; (B) 8 независимых сигмоид дефектов (`comma_vs_dot`, `missing_minus`, `stamp_occlusion`, `grid_intersection`, `merged_glyphs`, `unit_confusion`, `decimal_risk`, `blur`); (C) Cross-Check Verifier (`p_ok_1`, `p_ok_2`, `P(y1 > y2 | I)`). Лосс: гомоскедастическое взвешивание Kendall–Gal–Cipolla + Focal `γ=2`.
3. **2-контурное дообучение (`tools/learning/`):**
   - *Контур A (CPU `bwrap`, без сети, RO ФС, `OMP_NUM_THREADS=1`):* Критик №2, головы `extensions/`, $T_A$, `Cluster-CRC` → побитовый SHA-256 `.onnx`.
   - *Контур B (изолированный GPU-контейнер `--network=none`, CDI):* свежая **LoRA/DoRA от замороженной базы `v0`** (`r ∈ {8,16}`, `rsLoRA`; последовательная LoRA-on-LoRA запрещена!), `CUBLAS_WORKSPACE_CONFIG=:4096:8`, `cudnn.deterministic=True`, `CTCLoss` backward на CPU или через AR/NRTR-ветвь; критерий — криптографический provenance + двойной прогон с $\Delta\text{CER}_{\text{dev}} \le 0.001$.
   - *Анти-забывание и `Readiness Gate` (Kish `DEFF`, `n_eff ≥ 30`):* replay-буфер `70–80%` синтетика / `20–30%` `eligible_amendment`, cap `m_max = 20` на семью, `L2-SP`, split `80/20` строго по `family_id`, `Canary Non-Forgetting` (200 строк, стоп при росте CER `> 0.2 п.п.`). Минимумы: Критик №2 `≥ 150` реальных из `≥ 15` семейств (`≥ 5000` синтетики); L1 LoRA `≥ 300–500` из `≥ 25–30` семейств; VLM LoRA `≥ 1000–5000` из `≥ 50` семейств.
4. **Доменно-нейтральный генератор синтетики (`tools/learning/`):** по закону L0 #1 **запрещено** хардкодить сметные шифры и лексику в `tools/learning/` — в ядре только нейтральный рендерер табличных/числовых кропов и деградаций (`Typst` + `Pillow/FreeType` + `Augraphy 8.2.6` с `InkBleed 0.1–0.3` + `Albumentations`); предметные словари/шаблоны подаются из `extensions/<name>/`. Шрифты — только OFL/Apache-2.0 (**`osifont` строго исключён**; CI-тест алфавита `А-Яа-яЁё0-9−–—-,.×²³№%∅±°`). Domain Gap Gate на `development`: `DINOv2-small` KID/MMD + `C2ST` (`AUROC < 0.75`, провал `> 0.95`).
5. **Доказательный `Exact Unlearning` (`grant.revoked`):** приближённый unlearning (`GA`, `GD`, `KL`, `NPO`, `SCRUB`, Influence) **запрещён**. При отзыве (`T = 0 с`, `≤ 5 с`): исключение всей `family_id` из `eligible_amendment` → откат потомков в DAG `registry.py` до чистого предка (`v0`), `lib_gate.catalog_epoch++`, очистка производных весов/кэшей `wrk_ocr_staging`/`EvidenceBundle` (архив оригиналов остаётся под D13 `keep`!). Стратегии: изолированные `tenant-LoRA` (`< 1 с`), переобучение с нуля от `v0` (`N < 5 000`), семейный **`SISA`** (`S = 4..8, R = 4`, переобучение `9.38–18.75%`) при `N ≥ 20 000`.
6. **Гейт промоушна `Gradual Offloading` (`shadow → canary → promote`):** поправка **Холма–Бонферрони** по 5 защищённым классам (`comma`, `minus`, `zero`, `unit`, `wrong_address`), `FWER ≤ 0.05`, блокировка выхода из `shadow` до **`n_eff ≥ 200–300`** на каждый класс; `canary` (`5% → 20%` по `hash(family_id) mod 100`) с автооткатом по SHA-256.

### Отвергнуто
- `EasyOCR 1.7.2`, `ABINet`/`ABINet++` (латинский LM портит шифры), `TrOCR`/`cyrillic-trocr` (медленный на CPU), `Tesseract lstmtraining`, 1-битная Keras/LiteRT CNN, приближённый unlearning, `osifont`.

## Объём работ и целевые файлы

- `adapters/ocr/engines/{worker,registry,local,tools_config}.py` — `OpenVINO FP32`/`ORT` раннер для `PP-OCRv6` + `eslav_v5` + 2-й голос (`PARSeq-RU ONNX` / `Tesseract 5.5.5`); замена `LiteRtCriticEngine` на `MultiTaskCriticV2Engine`; перевод `tess_profile.py` на `ops.scratch.Scratch`.
- `tools/learning/{train,infer,features,isolate,registry,pipeline,evaluate,offload,store}.py` — удалить `lstmtraining` и 1-битную CNN; Контур A (`bwrap`) и Контур B (`Dockerfile.train-gpu`, `--network=none`); `Readiness Gate`; replay-буфер; Canary; `Exact Unlearning` по `family_ids` (+ `tenant-LoRA`/`SISA`); Холм–Бонферрони по 5 классам; перевод `store.py` на `ops.scratch.Scratch`.
- `tools/learning/` — доменно-нейтральный генератор синтетики + CI-тест алфавита шрифтов + Domain Gap Gate (`DINOv2-small` KID/MMD + `C2ST`).
- `engines/paddle-ocr/` (новый) — pinned-манифесты и `SHA256SUMS` для `PP-OCRv6`, `eslav_PP-OCRv5_mobile_rec`, `PARSeq-Russian ONNX`.
- `engines/learning/` — разделить/обновить зависимости (`requirements-cpu.txt` с `torch`/`openvino`/`augraphy`/`lightgbm` + `Dockerfile.train-gpu`, проверка `.pth` и SHA-256).

## Критерии приёмки и критерии отказа

- **Критик №2:** `AUROC ≥ 0.85`, `ECE ≤ 0.05`, latency `< 5 мс/кроп` FP32 CPU.
- **L1 OCR:** CER не хуже `eslav_PP-OCRv5_mobile_rec` (отказ при просадке `> 0.5 п.п.` на `6 pt`), `p95 CPU ≤ 2.5 с/стр.`.
- **Unlearning:** отключение всех потомков отозванной `family_id` за `≤ 5 с` (`tenant-LoRA < 1 с`).
- **Воспроизводимость:** побитовый SHA-256 `.onnx` в Контуре A; `ΔCER_dev ≤ 0.001` в Контуре B.
- **Gradual Offloading:** `n_eff ≥ 200–300` на каждый из 5 классов, `FWER ≤ 0.05`.

## Открытые вопросы и риски

- Офлайн-подбор и пиннинг PyTorch/OpenVINO колёс с проверкой цепочки поставок (аудит SHA-256 и `.pth`).
- Разграничение `D13` (`keep` для оригиналов/наблюдений) и очистки производных обучаемых весов/кэшей при `grant.revoked`.
- Накопление `≥ 150` реальных исправлений из `≥ 15` семейств в `development` для старта Критика №2.

## Чеклист

- [x] Удалить `lstmtraining` и 1-битную Keras CNN (`32×112×1`) из `tools/learning/` и заглушку `paddle_unavailable` из `adapters/ocr/engines/worker.py`.
- [x] Создать `engines/paddle-ocr/` (pinned `PP-OCRv6`, `eslav_PP-OCRv5_mobile_rec`, `PARSeq-Russian ONNX`, словарь без латинских гомоглифов) и обновить `engines/learning/`.
- [x] Реализовать `OpenVINO FP32`/`ORT` раннер `PP-OCRv6` с CTC-логитами и условным 2-м голосом в `adapters/ocr/engines/`.
- [x] Реализовать `MultiTaskCellCriticV2` (`48×192×3` RGB + кандидаты + 16 фич + FiLM + 3 головы) и `MultiTaskCriticV2Engine` (`< 5 мс/кроп`).
- [x] Реализовать Контур A (`bwrap` CPU, побитовый SHA-256), Контур B (`--network=none` GPU, свежая LoRA от `v0`, `CTCLoss` на CPU/NRTR), `Readiness Gate`, replay `70–80%` и `Canary Non-Forgetting`.
- [x] Реализовать доменно-нейтральный генератор синтетики (OFL-шрифты без `osifont`, CI-тест алфавита) и Domain Gap Gate (`DINOv2-small` KID/MMD + `C2ST`).
- [x] Обновить `tools/learning/registry.py` под `Exact Unlearning` по `family_id` (`tenant-LoRA`, переобучение от `v0`, `SISA`) и `lib_gate.catalog_epoch++`.
- [x] Внедрить статгейт Холма–Бонферрони по 5 защищённым классам и `shadow → canary → promote` в `tools/learning/offload.py`.
- [x] Перевести `tools/learning/store.py` и `adapters/ocr/engines/tess_profile.py` на `ops.scratch.Scratch`.

## Фактический итог выполнения

- **Коммиты в ветке `supervisor/local-ml-ocr-and-exact-unlearning`:**
  - `5f4bb36` — `feat(engines): add pinned paddle-ocr manifests and upgrade learning dependencies`
  - `cf98943` — `feat(ocr): implement PP-OCRv6 runner, MultiTaskCellCriticV2, and Scratch hygiene`
  - `7fcfd54` — `feat(learning): implement 2-contour training, Readiness Gate, replay buffer, Canary, and Scratch store`
  - `d2538f9` — `feat(learning): add domain-neutral synthetic generator, font alphabet CI gate, and Domain Gap Gate`
  - `5502e2d` — `feat(learning): implement Exact Unlearning by family_id and Holm-Bonferroni Gradual Offloading`
  - *(финальный коммит тестов/доков/бэклога)*
- **Ключевые изменения:**
  - Созданы офлайн-манифесты `engines/paddle-ocr/` (`manifest.json`, `cyrillic_dict.txt` из 105 токенов без латинских гомоглифов, 5 моделей, `SHA256SUMS`); обновлён `engines/learning/` (`requirements-cpu.txt`, `requirements.txt`, `packages.json`, `Dockerfile.train-gpu`, `SHA256SUMS`).
  - В `adapters/ocr/engines/` добавлены `paddle_runner.py` (`PP-OCRv6` `OpenVINO FP32`/`ORT`, полные CTC-логиты, `eslav_PP-OCRv5_mobile_rec` fallback при просадке `> 0.5 п.п.` на `6 pt`, условный 2-й голос `PARSeq-RU`/`Tesseract 5.5.5 --oem 1 --psm 7 -c lstm_choice_mode=2`) и `critic_v2.py` (`MultiTaskCellCriticV2` RGB `48×192×3`, 16 мета-признаков, FiLM, 3 головы с температурой `T_A`, Focal `γ=2`, Kendall–Gal–Cipolla, запрет статического INT8); заглушка `paddle_unavailable` и `LiteRtCriticEngine` заменены, `engines/ocr/method.lock` обновлён (29 записей).
  - В `tools/learning/` удалены `lstmtraining` и 1-битная Keras CNN; реализованы Контур A (`bwrap` CPU, побитовый SHA-256), Контур B (`--network=none` GPU CDI, свежая LoRA от `v0`, запрет LoRA-on-LoRA, `ΔCER_dev ≤ 0.001`), `readiness.py` (Kish `DEFF`, split `80/20` по `family_id`, replay `70–80%`, `m_max=20`, `L2-SP`, Canary 200 строк), `synthetic.py` (нейтральный рендерер + pure-Python `cmap` CI-тест без `osifont` + `InkBleed ∈ [0.1, 0.3]`), `domain_gap.py` (`KID`, RBF `MMD²`, 5-fold `C2ST AUROC`), `unlearning.py` (запрет приближённых методов, семейный `SISA` `S=4..8, R=4`, `tenant-LoRA < 1 с`, `catalog_epoch++`, сохранение оригиналов D13 `keep`), `offload.py` (Холм–Бонферрони по 5 классам при `n_eff ≥ 200`, `FWER ≤ 0.05`, `shadow → canary_5 → canary_20 → promoted` с автооткатом по SHA-256).
  - Из `tools/learning/store.py`, `adapters/ocr/engines/worker.py` и `adapters/ocr/engines/tess_profile.py` полностью удалены прямые вызовы `tempfile`, всё переведено на `ops.scratch.Scratch`.
- **Пройденные проверки:** `python3 -B -m tests.check_repo`, `python3 -B -m unittest tests.unit.test_package_boundary`, `cargo fmt --all --check`, 75/75 офлайн `unittest` (включая новые `test_paddle_and_critic_v2.py`, `test_local_ml_training_and_synthetic.py`, `test_exact_unlearning_and_offload.py`), `python3 -B ops/scratch.py status`.
- **Честные внешние ограничения офлайн-хоста:** в этой среде отсутствуют дискретный NVIDIA GPU, установленные колёса `torch`/`openvino`/`onnxruntime`/`augraphy`/`albumentations`/`lightgbm`/`rapidocr-onnxruntime`, бинарники `tesseract`/`typst` и внешние веса `PP-OCRv6`/`eslav_v5`/`PARSeq-RU`/`DINOv2-small` (не хранятся в Git). Все контракты, манифесты, `SHA256SUMS`, аудит `.whl` и детерминированные pure-Python/Pillow FP32 эталонные реализации работают офлайн, fail-closed возвращают явные статусы `RUNTIME_UNAVAILABLE` / `WEIGHTS_UNAVAILABLE` при отсутствии внешних зависимостей и покрыты автотестами.
