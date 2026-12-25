# Антигаллюцинационный `Blind-First` каскад, `VoI-MCKP` и смена GPU-стека VLM

- **Позиция:** Задача 9 (Волна 4 — ML, каскад и математические гарантии)
- **Зависит от:** [local-ml-ocr-and-exact-unlearning](../local-ml-ocr-and-exact-unlearning/README.md), [multipage-stitching-and-pss](../multipage-stitching-and-pss/README.md)
- **Разблокирует:** [global-math-verification-solver](../global-math-verification-solver/README.md), [calibrated-uncertainty-clustered-ltt-drift](../calibrated-uncertainty-clustered-ltt-drift/README.md), [gpu-hybrid-qualification](../gpu-hybrid-qualification/README.md)
- **Источники:** `artifacts/research/25.12.2026/outputs/08.md`, `07.md` §L3, `03.md` §L3

## Цель

Устранить *anchoring bias* и тихий подгон цифр в L3 VLM, переведя `EvidenceBundle` на протокол `Blind-First` (`Contact-Sheet 3×3` / `Two-Scale Same-Turn CPI`, `Observation-First`), заменить постраничный FIFO на глобальный Парето-маршрутизатор `2-Pass VoI-MCKP` поверх `USD8Wallet` (`max_retries=0`), внедрить 3-уровневый аудит тихой подмены модели `RouteIdentityMonitor` и сменить целевой GPU-стек с `DeepSeek-OCR-2` на `PaddleOCR-VL-1.6/1.8 + Qwen3-VL-4B/8B-Instruct`.

## Контекст и сверка с `HEAD`

- **Критическая уязвимость *anchoring bias* на `HEAD`:**
  - `adapters/ocr/cascade/evidence.py::to_provider_packet()` напрямую сериализует `ocr_candidates`, `neighbors` и `conflict_card`!
  - `adapters/providers/transports/cli_live.py::AgyDirectAdapter` пишет в промпте `(optional OCR hints in {task_path})`.
- `adapters/ocr/cascade/cascade.py::route_page()` работает постранично с FIFO (`max_escalations_per_page=16`), без глобального `USD8Wallet` и 20%-ного буфера на кросс-семейный арбитраж.
- `adapters/providers/protocol.py::schema()` использует плоский формат `{target: string|null}` (нет `Observation-First`, мульти-изображений и `media_resolution`).
- **Консенсус `03`/`07`/`08` против `DeepSeek-OCR-2`:** на `HEAD` в `engines/deepseek-ocr/manifest.json` и `adapters/ocr/cascade/cascade.py` (`preferred_gpu_engine = "deepseek_ocr_2"`) штатным GPU VLM выбран `DeepSeek-OCR-2`. Исследования фиксируют петли повторений до `14.6%` страниц и провал точности `90%→20%` при потере языкового контекста — требуется переход на офлайн vLLM-пару `PaddleOCR-VL-1.6/1.8 + Qwen3-VL-4B/8B-Instruct`.
- В `adapters/providers/` уже реализованы: `max_retries=0`, `store=False`, SSRF/DNS-пиннинг, `BillingReconciler`, `VisionCanary`, `MODEL_MISMATCH`/`MODEL_UNVERIFIED` — их нужно сохранить и усилить `RouteIdentityMonitor`.

## Архитектурные решения

### Принято
1. **Протокол `Blind-First` и физическое маскирование:**
   - Полностью запретить сериализацию `ocr_candidates`, `ocr_text`, `expected_sum`, `row_total`, `col_total`, `neighbor_numbers` в wire-payload L3 (схема + runtime-guard `FORBIDDEN_KEYS`).
   - В режиме `Two-Scale` на контекстной полосе (`1120×280`) физически закрашивать нейтральным серым `#E5E7EB` все числовые ячейки, кроме целевой.
   - Ошибка автора оригинала (`source_arithmetic_mismatch`): фиксируется verbatim при `visual_quality == "sharp"` и согласии двух ортогональных слепых читателей (со ссылками `address/1`).
2. **2 стратегии упаковки `EvidenceBundle` + асимметричный padding:**
   - $\Delta_L = \min(0.8h_g, 0.35 d_{\text{left}})$, $\Delta_R = \min(0.6h_g, 0.35 d_{\text{right}})$, $\Delta_{T,B} = \min(0.25h_g, 0.30 d_{\text{row}})$ + обрезка на `2 px` за линией сетки + белая подложка `#FFFFFF` до кратности `32 px` + детектор `border_ink_contact` (полоса `3 px` → принудительно `Two-Scale`). Рендер 6–7 pt таблиц — `400 DPI`; нейросетевой SR запрещён.
   - *Режим 1 — `Contact-Sheet 3×3` (70–80% трафика):* коллаж `1104×576 px`, `5–9` слотов (`320×112` + поля `≥ 48 px`), строго **нецифровой SoM** без омоглифов (`ACDEFGHJKMNPQRTUVWXY`: `AA, AC, ...`; без `0–9` и `B/I/L/O/S/Z`).
   - *Режим 2 — `Two-Scale Same-Turn CPI` (20–30% трафика):* замаскированная контекстная полоса `1120×280` + зум `320×200` (`400 DPI`) **в одном ходе**.
   - `Row`, `Strip` и `Full-Page A4` **запрещены** для точечной сверки цифр (`Full-Page` допустим только на локальном GPU как TSR-fallback).
3. **Схема `Observation-First` (`schemas/ocr/v1/vlm-slot.json`):** порядок полей `slot_id → visual_quality → cell_state → raw_lexeme → uncertainty_reason → decimal_check_str` (строго без JSON `number`/`float`; расхождение `core_parse_decimal(raw_lexeme)` с `decimal_check_str` → `gap (self_inconsistent_vlm)` при `0` ретраях). Кросс-семейный арбитраж запускается только при расхождении с отдельным резервом `USD-8`.
4. **Парето-маршрутизатор `2-Pass VoI-MCKP` (+ `ADP-HT` fallback) и `USD8Wallet`:**
   - Предметно-нейтральный вес критичности: $w_i = (1 + 9.0\,\text{Centrality}_{\text{eq}}(i) + 2.0\,\text{Scale}_{\text{digits}}(i))\cdot\pi_{\text{ext}}(i)$ (`narrowing_only` множитель из `extensions/`).
   - Асимметричные потери: `exact=0`, `L_gap=1`, `L_minor=10`, `L_silent=100`, `L_override=150`.
   - Предполётный целочисленный резерв `USD-8` с округлением вверх (`C_reserve`, с учётом `cache_read_per_1m_usd8`), **80%** лимита документа под основной проход и **20%** буфер под кросс-семейный арбитраж; `max_retries = 0`. Потоковый fallback для 500-стр. PDF — онлайн-pacing `ADP-HT`.
5. **3-уровневый `RouteIdentityMonitor`:**
   - *Уровень 1 (0 доп. вызовов):* JSON Schema + биекция `SoM` + сверка `usage.input_tokens` с патч-калькулятором (`±8%`).
   - *Уровень 2 (пассивный `CUSUM`, $k=0.5, h=5.0$):* 4 канала (`wire_fail`, `token_ratio_drift`, `self_inconsistency`, `ocr_disagree_shift`) + стоп при исчезновении/смене `reported_model`.
   - *Уровень 3 (асинхронный `Visual-KBF` + мартингальный `e-process`, `1.0–1.5%` бюджета):* порог Вилля $E_t \ge 100$ (`α=0.01`) → карантин маршрута через `lib_gate.epoch` / `pol_*` без скрытого переключения.
6. **Целевой локальный GPU vLLM-стек (`engines/vlm-gpu/`, `network_mode: none`):**
   - *L3a (структурный/штамповый VLM):* **`PaddleOCR-VL-1.6/1.8`** (`0.9B`, Apache-2.0, `4–8 ГБ` VRAM с KV и `PP-DocLayoutV3`).
   - *L3b (арбитр `EvidenceBundle`):* **`Qwen3-VL-4B-Instruct`** (`16 ГБ`) или **`Qwen3-VL-8B-Instruct FP8/BF16`** (`24 ГБ` L4, Apache-2.0). Строго **`-Instruct`** (`-Thinking` запрещён!), `max_pixels` fixed, `temperature=0`, `seed=42`, `logprobs=5`, `guided_json`, динамический `max_tokens` + детектор повторов n-грамм.

### Отвергнуто
- `DeepSeek-OCR-2` как основной L3; `MinerU2.5` (порог лицензии/AGPL/OOM на 16 ГБ); `Qwen2.5-VL-3B` (некоммерческая лицензия); `olmOCR-2-7B` (нет RU); `SmolDocling`/`Granite-Docling-258M` (нет RU); `MonkeyOCR v1` (CC BY-NC-SA); `Surya 2`/`Marker` (OpenRAIL-M).

## Объём работ и целевые файлы

- `adapters/ocr/cascade/evidence.py` — `Blind-First`, `FORBIDDEN_KEYS`, упаковщики `Contact-Sheet 3×3` (нецифровой SoM) и `Two-Scale Same-Turn CPI` (`#E5E7EB`), асимметричный padding, `border_ink_contact`.
- `adapters/ocr/cascade/{cascade,hybrid_runner}.py` — `2-Pass VoI-MCKP`, `ADP-HT` fallback, `USD8Wallet` (80%/20%), `source_arithmetic_mismatch`.
- `adapters/providers/transports/cli_live.py` — убрать OCR-подсказки из промптов `AgyDirectAdapter`/`CodexDirectAdapter`.
- `adapters/providers/{protocol,billing}.py` + новый `adapters/providers/identity_monitor.py` — `Observation-First`, мульти-изображения, `media_resolution`, `cache_read_per_1m_usd8`, патч-калькулятор `±8%`, биекция `SoM`, 4-канальный `CUSUM`, `Visual-KBF e-process`.
- `schemas/ocr/v1/vlm-slot.json` (новый) + обновить `schemas/SHA256SUMS`.
- `engines/vlm-gpu/` (новый) — манифест vLLM (`PaddleOCR-VL-1.6/1.8` + `Qwen3-VL-4B/8B-Instruct`, `SHA256SUMS`, `network_mode: none`); обновить `adapters/ocr/engines/{registry,tools_config}.py` и `deploy/profiles/gpu-hybrid.{yaml,env}` (дефолт `enabled=false`!).

## Критерии приёмки (матрица 8 угроз)

- Утечка запрещённых ключей в wire-payload = `0` (падение CI при нарушении).
- `SDF ≤ 1.0%` (иначе отключение `Contact-Sheet`).
- Подгон `25 → 24`: `0%` на `sharp` (`≤ 2%` на шумных); перестановка строки `≤ 0.2%`.
- Потеря знака `−`: `0.0%` на чистых (`≤ 0.5%` на шумных); сдвиг порядка `10^k ≤ 0.1%`.
- Фабрикация на пустых/шуме `≤ 1.0%`; недетектированный `clipped_edge ≤ 0.5%`.
- Детекция `100%` подмены модели за `≤ 1` батч (`≤ 120` проб), `20%` разбавления за `≤ 5` батчей.

## Открытые вопросы и риски

- Точный расчёт `p_d` (доли спорных ячеек) после внедрения задач Волны 3 — напрямую определяет точку окупаемости `NVIDIA L4` (`~80k` vs `~487k стр./мес`).
- Наблюдение за `Granite Docling V2` (`500M`/`2B`, Apache-2.0) и `MonkeyOCR v2` как возможными альтернативами.
- Лицензионная совместимость и офлайн-сборка vLLM-образа.

## Чеклист

- [x] Удалить сериализацию `ocr_candidates`/`neighbors`/`conflict_card` из `adapters/ocr/cascade/evidence.py` и OCR-подсказки из `adapters/providers/transports/cli_live.py`; добавить runtime-guard `FORBIDDEN_KEYS`.
- [x] Реализовать упаковщики `Contact-Sheet 3×3` (нецифровой SoM) и `Two-Scale Same-Turn CPI` (маскирование `#E5E7EB`, асимметричный padding, `border_ink_contact`).
- [x] Добавить `schemas/ocr/v1/vlm-slot.json` (`Observation-First`, без JSON `number`) и обновить `schemas/SHA256SUMS`, `adapters/providers/protocol.py` и `billing.py` (`cache_read_per_1m_usd8`).
- [x] Реализовать `2-Pass VoI-MCKP` (+ `ADP-HT` fallback) и `USD8Wallet` (80%/20%, `max_retries=0`) в `adapters/ocr/cascade/{cascade,hybrid_runner}.py`.
- [x] Реализовать `RouteIdentityMonitor` (биекция `SoM`, `input_tokens ±8%`, 4-канальный `CUSUM`, `Visual-KBF e-process` + карантин маршрута).
- [x] Создать `engines/vlm-gpu/` (`PaddleOCR-VL-1.6/1.8` + `Qwen3-VL-4B/8B-Instruct`), обновить `registry.py`, `tools_config.py` и `deploy/profiles/gpu-hybrid.*` с сохранением дефолта `enabled=false`.
- [x] Пройти автотесты матрицы 8 угроз (вкл. `0` утечек ключей, `SDF ≤ 1.0%`, `0%` подгона `25→24`, детекцию подмены за `≤ 1` батч).

## Фактический итог выполнения

- **Ветка:** `supervisor/blind-first-vlm-cascade-and-routing` (база `0ef5cca65b881d946b73390c2951b6cb35e9b9d6`).
- **Коммиты:**
  - `bb0d50c` — `feat(schemas,providers): add Observation-First vlm-slot schema, multi-image protocol codecs, and USD8Wallet billing`
  - `4c2d293` — `feat(ocr,providers): enforce Blind-First EvidenceBundle, FORBIDDEN_KEYS guard, Contact-Sheet 3x3, and Two-Scale CPI`
  - `869d24c` — `feat(providers): implement 3-level RouteIdentityMonitor (wire/SoM/tokens, 4-channel CUSUM, Visual-KBF e-process)`
  - `0d9fa5a` — `feat(cascade): implement 2-Pass VoI-MCKP, ADP-HT fallback, USD8Wallet routing, and source_arithmetic_mismatch`
  - `93e453d` — `feat(engines,deploy): migrate GPU VLM stack to offline vLLM PaddleOCR-VL + Qwen3-VL-Instruct (default disabled)`
  - `5fee0b0` — `test(ocr,providers): add 8-threat Blind-First VLM cascade, VoI-MCKP, RouteIdentityMonitor, and vlm-gpu tests`
- **Проверки (все зелёные):**
  - `python3 -B -m tests.check_repo`: `backlog: 16 tasks`, `hygiene: OK, baseline: 4, migrations: 12, schemas: 32 (core: 19)`, `markdown: 50, local links: 346, errors: []`.
  - `python3 -B -m unittest tests.unit.test_package_boundary`: `12/12 OK` (включая `method.lock`, D18 v1 SHA-256, нейтральность ядра, лимит `<= 500` строк).
  - `cargo fmt --all --check`: `OK` (Rust-крейты не изменялись; `clippy`/`cargo test` не требовались).
  - `python3 -B -m unittest tests.unit.test_blind_first_vlm_cascade tests.unit.test_ocr_cascade tests.unit.test_hybrid_cli tests.unit.test_provider_transports tests.unit.test_tools_config tests.unit.test_ocr_learning_and_doc tests.unit.test_tsr_hybrid_suite tests.unit.test_paddle_and_critic_v2 tests.unit.test_ci_contract tests.unit.test_security_audit`: `70/70 OK`.
  - `python3 -B ops/scratch.py status`: exit `0` (`active fs-o0gdfyck` — рабочий каталог обёртки супервизора, `0` stale/unmanaged).
- **Внешние ограничения офлайн-хоста:** дискретный NVIDIA GPU (`L4 24 GiB`), образ vLLM и внешние веса `PaddleOCR-VL-1.6/1.8` / `Qwen3-VL-4B/8B-Instruct` отсутствуют в офлайн-среде; реализованы и покрыты автотестами полный офлайн-манифест (`engines/vlm-gpu/`, `SHA256SUMS`, `network_mode: none`, `enabled_by_default: false`), loopback-only `serve.py` probe и жёсткие отказы (`-Thinking`, `vlm_repetition_loop`, `GPU_UNAVAILABLE`). Натурная квалификация на NVIDIA GPU остаётся в задаче `gpu-hybrid-qualification`.
- **Ключевые контракты:** `engines/ocr/method.lock`, `migrations/pg19/*`, `schemas/v1/address.json`, `schemas/host/v1/*` не изменялись.
