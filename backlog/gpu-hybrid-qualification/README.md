# Аттестация `gpu-hybrid` и живая приёмка `cpu-hybrid-agent` (`E08`/`E13`)

## Цель

Провести натурную аттестацию опционального GPU-профиля (`DeepSeek-OCR-2` / локальные VLM) на целевом оборудовании и закрыть живую приёмку `E08`/`E13` для прямых адаптеров AGY/Codex и HTTPS-провайдеров (`D00`, `D11`, `D14`).

## Контекст

Конфигурации профилей `deploy/profiles/{cpu-hybrid-agent,gpu-hybrid}.{env,yaml}`, адаптеры `adapters/providers/transports/{cli_live,transport}.py`, `VisionCanary` (`T-05`) и `BillingReconciler` (`USD-8`) реализованы и по умолчанию выключены (`opt-in`). Без натурных прогонов профили остаются в статусе экспериментального/каркасного.

## Критерии приёмки

- Подтверждённые квоты, политика ZDR (`store=false`) и `max_retries=0` на живых каналах.
- Ноль автоматических вторых отправок при потере ответа (`DispatchedUnknown` → только сверка) и точная сверка списаний `USD-8`.
- На целевом GPU замерены задержки, память, деградация при `gpu_unavailable` и качество на разрешённом контрольном наборе вне `holdout` D15.

## Чеклист

- [ ] Провести живую приёмку `E08` (потеря ответа, таймаут, поздняя квитанция, обрезанный JSON, сверка `USD-8`) на выбранном HTTPS-провайдере.
- [x] Провести живую приёмку `E13` для прямых CLI AGY и Codex (`EvidenceBundle` 300–400 DPI, подтверждение идентичности модели).
- [ ] Подготовить манифест `engines/deepseek-ocr/` на целевом GPU-узле и выполнить натурный замер `gpu-hybrid`.
- [x] Подтвердить штатный fallback `gpu_unavailable` без потери данных и без скрытого платного переключения.
- [x] Обновить матрицу профилей в `docs/reference/readiness.md`.

## Фактические результаты локально-проверенной части

- **Живой прогон `E13` (`target/reports/e13-live.json`):**
  - **`CodexDirectAdapter` (`codex-cli 0.180.0`, `gpt-5.6-luna`, 400 DPI, изолированный `CODEX_HOME` с одним `auth.json`):** `status=OK`, точное совпадение `{"value": "8910,25 CX400"}` (`exact_match=true`), `calls_used=1`, `max_retries=0`, `latency_ms=21357`; при квоте (`QUOTA_EXCEEDED`) и таймауте (`TIMEOUT`) уверенная локальная ячейка сохранена, спорный `EvidenceBundle` переведён в явный `gap`.
  - **`AgyDirectAdapter` (`agy 1.6.4`, `gemini-helium-low`, 300 DPI):** `status=OK`, точное совпадение `{"value": "4567,89 AG300"}` (`exact_match=true`, исправлено уточнением промпта без вложенного JSON), `calls_used=1`, `max_retries=0`, `latency_ms=19416`, квота и таймаут переведены в `gap` без потери данных.
  - **Идентичность модели:** ни `agy 1.6.4 --output-format json`, ни `codex-cli 0.180.0 exec --json` не возвращают self-reported поле `model` в wire-ответе. В `cli_live.py` это фиксируется честно (`model_identity_source="cli_arg_only"`, `model_verified=false`); при наличии `reported_model` расхождение блокируется как `MODEL_MISMATCH`, а при `require_reported_model=True` отсутствие поля блокируется как `MODEL_UNVERIFIED`.
- **Локальная GPU, готовый пакет и конфиг (`engines/deepseek-ocr/`, `adapters/ocr/engines/tools_config.py`):**
  - Единый fail-closed конфиг `ToolsConfig` (`deploy/tools.example.json` / `FS_TOOLS_CONFIG` / `FS_TOOL_*_ENABLED` в `deploy/profiles/*.{env,yaml}`): каждый инструмент включается/выключается отдельно, по умолчанию всё внешнее/GPU выключено.
  - Подготовлены `engines/deepseek-ocr/{manifest.json,check_gpu.sh,serve.py,Dockerfile.gpu,README.md}` (требования NVIDIA `CUDA ≥ 12.1`, `compute_cap ≥ 8.0`, `VRAM ≥ 16 ГиБ`, loopback-only, проверка `SHA256SUMS` весов, `max_retries=0`) и раннер `tests/verify/verify_gpu_hybrid.py` (CPU-fallback/probe и `--live-gpu`).
  - Диагностика хоста (`Intel Corporation Raptor Lake-S GT1 [UHD Graphics 770]`, `i915`, `0x8086:0xa780`) детерминированно возвращает `status="gpu_unavailable"`; fallback при `agent_grant=false` дал `escalations_sent=0`, `hidden_paid_switch=false` и сохранённый `EvidenceBundle`.
- **Офлайн-контракты и раннер `E08`:** `tests/verify/verify_https_providers.py` (local TLS по умолчанию; `--live --provider ...` только при явном opt-in и ключе), `tests.unit.test_provider_transports` и `tests.integration.providers` пройдены (`store=false`, `max_retries=0`, `DispatchedUnknown` → только сверка, SSRF/DNS-пиннинг, `VisionCanary`, `USD-8` `BillingReconciler`). Живой платный HTTPS не вызывался.
- **Оставшиеся внешние гейты:** живой платный HTTPS-провайдер для `E08` (`--live`) и дискретный NVIDIA GPU-узел для замера `gpu-hybrid` (`--live-gpu`).
