# 5-уровневый каскад и подключаемые движки

Вместо жёстко зашитых обёрток OCR ядро опирается на единый реестр движков (`adapters/ocr/engines/registry.py`), откалиброванную уверенность (`adapters/ocr/cascade/confidence.py`) и маршрутизатор 5-уровневого каскада (`adapters/ocr/cascade/cascade.py`).

## Архитектура уровней L0–L4

```mermaid
flowchart TD
    L0["Уровень 0 · Физическая опись (hayro-syntax + pdf-render-worker / Office / XLSB / ODS / TXT)"] --> L1["Уровень 1 · Геометрия + TSR + Чтение (PP-OCRv6 / 2-й голос)"]
    L1 --> L2["Уровень 2 · Критик (MultiTaskCellCriticV2 FP32 + 4-уровневый Q/HC4/CP-SAT)"]
    L2 -->|"confidence > λ (Mondrian Cluster-LTT)"| OK["Принять локально (0 внешних вызовов)"]
    L2 -->|"спорный хвост / невязка"| L3["Уровень 3 · Blind-First EvidenceBundle (300–400 DPI PNG) → vlm-gpu / AGY / Codex"]
    L3 --> L4["Уровень 4 · Проверенные исправления (Gradual Offloading)"]
    L4 -.->|"переобучение (вне holdout D15)"| L1
    L4 -.->|"переобучение классификатора"| L2
```

- **Уровень 0:** полная физическая опись без подмены `absent`/`empty` на `0`. Терминальные состояния `EMPTY_RENDER`, `RENDER_FAILED`, `OCR_EMPTY` закрываются явным gap без бессмысленных вызовов моделей.
- **Уровень 1:** детерминированный разбор, обратимая геометрия `crates/doc-geom` (`transform/2`, `deskew ±45°` `LSD+FFT`, `PP-LCNet`, `DLT`+`UVDoc`), 3-канальный TSR (`tsr-grid/1` + `TableDetectionOrchestrator` + `HiGHS MILP`), `PP-OCRv6` (`OpenVINO FP32`/`ORT` через `ModelBundleLoader` и `ManifestOnnxRuntime`) и условный 2-й голос (`PARSeq-RU`/`Tesseract 5.5.5`).
- **Уровень 2:** оценка уверенности ячейки (`cell_confidence`), Нейросеть №2 (`MultiTaskCriticV2Engine`, RGB `48×192×3` + FiLM + 3 головы, FP32), 4-уровневый детерминированный верификатор (`crates/verifier-core` HC4-revise, префильтр M1–M7 в $\mathbb{Q}$, `CP-SAT`/`SCIP 10.0 Exact`, `No Silent Imputation`), `Mondrian Cluster-LTT` (строгое `c > λ`) + `e-CUSUM` и 2-проходный сбор глобальных сносок/модификаторов (`adapters/ocr/pipeline/document.py`).
- **Уровень 3:** передача **только** спорного хвоста в режиме **`Blind-First`** в виде `EvidenceBundle` (PNG 300–400 DPI с маскированием посторонних чисел `#E5E7EB`, нецифровым SoM, **без** `ocr_candidates`, `neighbors` и `conflict_card`). Критик/агент всегда проверяет пиксели, не получая подсказок OCR.
- **Уровень 4 (*Gradual Offloading*):** проверенные исправления (с отдельным разрешением `training_permission`, вне когорт `regression`/`evaluation`/`unknown`) дообучают обе локальные нейросети, постепенно снижая долю эскалаций.

## Три схемы маршрутизации

| Схема (`CascadeScheme`) | Ветка исполнения | Поведение при отсутствии GPU |
|---|---|---|
| `cpu-only` | Уровень 0 → CPU OCR → `MultiTaskCellCriticV2` + `Decimal`/HC4 → явный `gap` (`cpu_only_unresolved`) | Работает без GPU, 0 внешних вызовов |
| `cpu-hybrid-agent` | Уровень 0 → CPU OCR → `MultiTaskCellCriticV2` + `Decimal`/HC4 → спорный хвост в AGY/Codex (при `agent_grant=True`) | Работает без GPU |
| `gpu-hybrid` | Уровень 0 → CPU OCR → Critic v2 + `Decimal` → `vlm_gpu` (`PaddleOCR-VL-1.6/1.8` + `Qwen3-VL-4B/8B-Instruct`) → остаток в AGY/Codex | Возвращает `gpu_unavailable` и штатно продолжает по ветке агента (или явного `gap`) |

## Реестр движков (`EngineRegistry`)

| Адаптер | Уровень (`EngineTier`) | GPU | Назначение |
|---|---|---|---|
| `TesseractEngine` | `cpu_ocr` | Нет | Изолированный запуск Tesseract 5 LSTM |
| `PaddleEngine` | `cpu_ocr` | Нет | **`PP-OCRv6`** (`OpenVINO FP32`/`ORT`, CTC-логиты, `eslav_PP-OCRv5_mobile_rec` fallback, условный 2-й голос `PARSeq-RU`/`Tesseract 5.5.5`) |
| `MultiTaskCriticV2Engine` | `local_critic` | Нет | FP32 критик уверенности и 8 дефектов (`48×192×3` RGB + 16 мета-признаков + FiLM + 3 головы, `< 5 мс/кроп`) |
| `VlmGpuEngine` | `gpu_vlm` | Да | Целевой офлайн vLLM-стек (`PaddleOCR-VL-1.6/1.8` L3a + `Qwen3-VL-4B/8B-Instruct` L3b, `max_retries=0`, безопасный `GPU_UNAVAILABLE`, запрет `-Thinking`, детектор повторений n-грамм) |
| `DeepSeekGpuEngine` | `gpu_vlm` | Да | Устаревший opt-in адаптер (не регистрируется в `default_registry`, оставлен для совместимости) |

Реестр запрещает дублирование `engine_id` без `replace=True` и тихую подмену незарегистрированным движком.

## `EvidenceBundle` и `ConflictCard`

Каждая спорная ячейка получает детерминированный `ConflictCard` (`card_id`, `address`, `kind`, `candidates`, `confidence`, `signals`, `recommended_action`). Для визуальной эскалации формируется `EvidenceBundle` (`adapters/ocr/cascade/evidence.py`):

- `png_bytes` + `png_sha` — вырезка 300–400 DPI с отступом (≤ 2 МиБ) и маскированием соседних чисел `#E5E7EB`;
- `address` и `pdf_mpt` — точная геометрия на странице;
- `slot_map` / нецифровой SoM — адресация ячеек без передачи `ocr_candidates`, `neighbors` и `conflict_card` (`FORBIDDEN_KEYS` вызывают `AnchorLeakError`);
- `to_provider_packet(target_id)` — готовый `Blind-First` `Packet` для `adapters/providers/`.

## Фактические результаты сводного прогона (`18.8`)

Прогон `benchmarks/ocr/ocr_summary.py` по всем 13 PDF регрессионного корпуса (34/34 страниц `OK`, 109 целевых полей, **0 неверных адресов**, **0 ложных предложений на 8 не-сметных PDF**):

| Режим | Pair | Value | Wrong | Missing | Неверные адреса | Внешние вызовы |
|---|---:|---:|---:|---:|---:|---:|
| `code` | 0 | 0 | 0 | 109 | 0 | 0 |
| `ocr` | 1 | 0 | 0 | 108 | 0 | 0 |
| `prepared` | 42 | 0 | 9 | 58 | 0 | 0 |
| `combined` | 42 | 0 | 9 | 58 | 0 | 0 |
| `retry` | **46** | 0 | 5 | 58 | 0 | 0 |
| `agy` *(живой, 300 DPI)* | **50** | 0 | 2 | 57 | 0 | 6 |

- Арифметика: ССР-8 `7/7` и `19/19` (`consistent`), ССР `consistent`, COM grand `consistent`.
- Классы ошибок в `retry` → `agy`: `comma` `0 → 0`, `sign` `0 → 0`, `zero` `0 → 0`, `unit` `2 → 1`, `frame` `4 → 1`.
- Недоступные режимы зафиксированы явно: `gpu`/`vlm` (`gpu_unavailable`), `paddle` (`paddle_unavailable`), `llm` (`not_configured`), `codex` (`not_measured`), `tuned` (`synthetic_only`).
- Штатное включение PDF/OCR по умолчанию остаётся закрытым до независимой выборки D15 ([backlog/d15-independent-acceptance](../../backlog/d15-independent-acceptance/README.md)).

## Боевой гибридный контур, транспорты и биллинг

- **Единый конфиг-слой провайдеров (`adapters/providers/`, `tools-config/2`)**: `AgentFacade`, `AgentRouter`, `TaskRegistry`, `MediaArtifact` и драйверы `drivers/{agy,codex,http_vlm,local_gpu}` (включая стабилизированный `CodexDriver` с JSONL-разбором и `gpt-6.1-terra`, а также `agy-helium`/`agy-neon`) поверх единого шаблона `deploy/tools.example.json` (все профили и `agent_grant` выключены fail-closed по умолчанию). Прямые вызовы CLI/VLM-провайдеров вне `adapters/providers/` запрещены и проверяются AST-гардами в `tests/unit/test_package_boundary.py`.
- **Прямые адаптеры CLI (`adapters/providers/transports/cli_live.py`)**: `AgyDirectAdapter` и `CodexDirectAdapter` поверх единого `DirectCliConfig` (по умолчанию выключены, без посредника/AgentHub), изолированный запуск в `Scratch()` с таймаутами, убийством группы процессов, квотой запусков и передачей только ограниченного `EvidenceBundle`.
- **Исполнитель каскада (`adapters/ocr/cascade/hybrid_runner.py`)**: `HybridCascadeExecutor` вызывает `CascadeRouter.route_page`, направляет только решения `escalate_agent` в подключённый CLI-адаптер, изолирует отказы в явные `gap` и возвращает телеметрию попыток.
- **Gradual Offloading (`tools/learning/`) и матрица бенчмарков (`benchmarks/ocr/matrix.py`)**: единый CLI `python3 -B -m tools.learning {list-models,check-env,check-gold,export,train,evaluate,revoke,cycle}` связывает проверку воспроизводимости (`engines/learning/requirements-cpu.txt`, `engines/learning/requirements-contour-a.txt`, `engines/paddle-ocr/SHA256SUMS`, `bwrap`, аудит `.whl`), обязательный гейт подтверждённых человеком слепков (`gold_verified`, `check-gold`), экспорт проверенных исправлений (`development`/`synthetic`), 2-контурное обучение через `TrainerRegistry`/`TrainingSpec v1` (`MultiTaskCellCriticV2` в Контуре A CPU `bwrap` с побитовым SHA-256 и свежая LoRA от `v0` в Контуре B GPU `--network=none`), `Readiness Gate` (Kish `DEFF`, `n_eff ≥ 30`), `Exact Unlearning` по `family_id` (`catalog_epoch++`, `tenant-LoRA`/`v0`/`SISA`) и статгейт Холма–Бонферрони по 5 защищённым классам (`n_eff ≥ 200`, `FWER ≤ 0.05`, `shadow → canary_5 → canary_20 → promoted`). Матрица `benchmarks/ocr/matrix.py` (`tesseract-best` — фиксированный фолбэк, `PP-OCRv6` — опциональный локальный OCR) сравнивает комбинации `local_ocr × agent_profile` и также закрыта `filter_approved_gold()`. Штатное включение PDF/OCR по умолчанию по-прежнему закрыто до независимой приёмки D15.
- **SSRF-безопасный HTTP (`crates/io/src/portal.rs`)**: `DirectPolicy` (по умолчанию `enabled = false`), проверка allowlist доменов, DNS-пиннинг IP через `resolve_to_addrs`, блокировка loopback, RFC 1918, CGNAT, link-local (`169.254.169.254`), ULA, IPv4-mapped IPv6 и NAT64, обязательный `Accept-Encoding: identity`.
- **Единый конфиг включения/выключения каждого инструмента (`adapters/ocr/engines/tools_config.py`)**: `ToolsConfig` задаёт явный `enabled: bool` (все внешние/GPU/опциональные инструменты по умолчанию `false`) через `deploy/tools.example.json` (`FS_TOOLS_CONFIG`) и переменные `FS_TOOL_*_ENABLED` в `deploy/profiles/*.{env,yaml}`; отключение любого движка немедленно возвращает `DISABLED` без сетевых и платных вызовов.
- **Blind-First `EvidenceBundle`, `Contact-Sheet 3×3` и `Two-Scale Same-Turn CPI`** (`adapters/ocr/cascade/{evidence,packing}.py`): запрет сериализации `ocr_candidates`/`neighbors`/`conflict_card` (`FORBIDDEN_KEYS`), нецифровой SoM (`ACDEFGHJKMNPQRTUVWXY`), маскирование посторонних чисел `#E5E7EB`, асимметричный padding и детектор `border_ink_contact`.
- **Схема `Observation-First`** (`schemas/ocr/v1/vlm-slot.json`): порядок `slot_id → visual_quality → cell_state → raw_lexeme → uncertainty_reason → decimal_check_str`, без JSON `number`/`float`; расхождения отбраковываются в `gap (self_inconsistent_vlm)`.
- **`2-Pass VoI-MCKP`, `ADP-HT` и `USD8Wallet`** (`adapters/ocr/cascade/routing.py`, `adapters/providers/billing.py`): глобальное планирование эскалаций с буфером 80% / 20% (арбитраж), потоковый fallback для длинных PDF и протокол `source_arithmetic_mismatch`.
- **3-уровневый `RouteIdentityMonitor`** (`adapters/providers/identity_monitor.py`): биекция SoM, патч-калькулятор токенов `±8%`, 4-канальный `CUSUM` и асинхронный `Visual-KBF` + мартингальный `e-process` (карантин через `lib_gate.epoch` / `pol_*`).
- **HTTPS-транспорты моделей и учёт `USD-8` (`adapters/providers/transports/transport.py`, `billing.py`)**: `OpenAIResponsesTransport` (`store=False`), `AnthropicTransport`, `CompatibleVllmTransport` (`max_retries=0`, DNS-пиннинг, без редиректов), `VisionCanary` (`T-05`) и `BillingReconciler` (точная целочисленная арифметика `USD-8`, заморозка резервов при неопределённости, неизвестная цена остаётся `None`, отделение контрольных проб от рабочих заданий).
