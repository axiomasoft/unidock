# Аттестация `gpu-hybrid` и живая приёмка `cpu-hybrid-agent` (`E08`/`E13`)

- **Позиция:** Задача 14 (Волна 6 — финальная аттестация и приёмка)
- **Зависит от:** `core-concurrency-sandbox-verification` (завершена, архив в Git), `local-ml-ocr-and-exact-unlearning` (завершена, архив в Git), `blind-first-vlm-cascade-and-routing` (завершена, архив в Git), `calibrated-uncertainty-clustered-ltt-drift` (завершена, архив в Git)
- **Разблокирует:** `d15-independent-acceptance` (завершена, архив в Git)
- **Источники:** `artifacts/research/25.12.2026/outputs/03.md`, `07.md`, `08.md`, `10.md`, `11.md`, `13.md`

## Цель

Провести натурную аттестацию целевого опционального GPU-профиля (офлайн vLLM-пара **`PaddleOCR-VL-1.6/1.8` + `Qwen3-VL-4B/8B-Instruct`**, взамен отклонённого `DeepSeek-OCR-2`) на дискретном GPU-узле, проверить протоколы `Blind-First` / `GRC` / `RouteIdentityMonitor` и закрыть живую приёмку `E08`/`E13` для прямых адаптеров AGY/Codex и HTTPS-провайдеров (`D00`, `D11`, `D14`).

## Контекст и смена целевого GPU-стека

Конфигурации профилей `deploy/profiles/{cpu-hybrid-agent,gpu-hybrid}.{env,yaml}`, адаптеры `adapters/providers/transports/{cli_live,transport}.py`, `VisionCanary` (`T-05`) и `BillingReconciler` (`USD-8`) реализованы и по умолчанию выключены (`opt-in`).

> **Важное обновление по итогам исследований `03.md`, `07.md`, `08.md`:** `DeepSeek-OCR-2` **не рекомендуется** как основной L3 VLM (зафиксированы петли повторений до `14.6%` страниц и провал точности `90%→20%` при потере языкового контекста). Целевой стек профиля `gpu-hybrid` переносится в манифест `engines/vlm-gpu/` (`blind-first-vlm-cascade-and-routing` (завершена, архив в Git)):
> - **L3a (структурный/табличный/штамповый VLM):** `PaddleOCR-VL-1.6/1.8` (`0.9B`, Apache-2.0, `4–8 ГБ` VRAM с KV и `PP-DocLayoutV3`).
> - **L3b (контекстный арбитр `EvidenceBundle`):** `Qwen3-VL-4B-Instruct` (`16 ГБ` VRAM) или `Qwen3-VL-8B-Instruct FP8/BF16` (`24 ГБ` L4, Apache-2.0; строго **`-Instruct`**, режим `-Thinking` запрещён, `temperature=0`, `seed=42`, `guided_json`, детектор повторений n-грамм).

## Критерии приёмки

- Подтверждённые квоты, политика ZDR (`store=false`) и `max_retries=0` на живых каналах.
- Ноль автоматических вторых отправок при потере ответа / `SQLSTATE 08006` (`DispatchedUnknown` → только сверка) и точная сверка списаний `USD-8`.
- На целевом GPU (`NVIDIA L4 24 ГБ` или `16 ГБ` с `4B`) замерены задержки, память, деградация при `gpu_unavailable`, `GRC` ($K=3..5$), **`0` петель повторов** (порог `< 0.5%` стр.) и **`< 0.5%` тихих числовых галлюцинаций** вне `holdout` D15.
- Пройдены проверки `Blind-First` (`Contact-Sheet 3×3`, `Two-Scale Same-Turn CPI`, `Observation-First`), матрицы 8 угроз и 3-уровневого `RouteIdentityMonitor` (`usage.input_tokens ±8%`, 4-канальный `CUSUM`, `Visual-KBF e-process`).
- Зафиксирован фактический `p_d` / `p_pg` и обновлён расчёт TCO-окупаемости (ориентир `~80k стр./мес` в Сценарии B для `L4 24 ГБ`).
- Подтверждена **кросс-семейная независимость** весов L3 от генератора `silver` и судьи Уровня 2 компаратора для `d15-independent-acceptance` (завершена, архив в Git).

## Чеклист

- [ ] Провести живую приёмку `E08` (потеря ответа, `08006`, таймаут, поздняя квитанция, обрезанный JSON, сверка `USD-8`) на выбранном HTTPS-провайдере.
- [x] Провести живую приёмку `E13` для прямых CLI AGY и Codex (`EvidenceBundle` 300–400 DPI, подтверждение идентичности модели).
- [ ] Подготовить манифест `engines/vlm-gpu/` (`PaddleOCR-VL-1.6/1.8` + `Qwen3-VL-4B/8B-Instruct`, взамен `engines/deepseek-ocr/`) на целевом GPU-узле и выполнить натурный замер `gpu-hybrid` (VRAM, латентность, петли `< 0.5%`, галлюцинации `< 0.5%`, `GRC` `K=3..5`).
- [ ] Подтвердить работу `Blind-First` / `Contact-Sheet 3×3` / `Two-Scale CPI` / `Observation-First` и 8 угроз на живых каналах (и отсутствие OCR-подсказок в `cli_live.py`).
- [ ] Проверить `RouteIdentityMonitor` (`usage.input_tokens ±8%`, 4-канальный `CUSUM`, `Visual-KBF e-process`) и карантин маршрута без скрытого переключения.
- [ ] Замерить фактический `p_d` / `p_pg`, подтвердить расчёт TCO-окупаемости и зафиксировать кросс-семейную независимость L3 от `silver`/арбитража `D15`.
- [x] Подтвердить штатный fallback `gpu_unavailable` без потери данных и без скрытого платного переключения.
- [x] Обновить матрицу профилей в `docs/reference/readiness.md`.

## Фактические результаты локально-проверенной части

- **Живой прогон `E13` (`target/reports/e13-live.json`):**
  - **`CodexDirectAdapter` (`codex-cli 0.180.0`, `gpt-5.6-luna`, 400 DPI, изолированный `CODEX_HOME` с одним `auth.json`):** `status=OK`, точное совпадение `{"value": "8910,25 CX400"}` (`exact_match=true`), `calls_used=1`, `max_retries=0`, `latency_ms=21357`; при квоте (`QUOTA_EXCEEDED`) и таймауте (`TIMEOUT`) уверенная локальная ячейка сохранена, спорный `EvidenceBundle` переведён в явный `gap`.
  - **`AgyDirectAdapter` (`agy 1.6.4`, `gemini-helium-low`, 300 DPI):** `status=OK`, точное совпадение `{"value": "4567,89 AG300"}` (`exact_match=true`, исправлено уточнением промпта без вложенного JSON), `calls_used=1`, `max_retries=0`, `latency_ms=19416`, квота и таймаут переведены в `gap` без потери данных.
  - **Идентичность модели:** ни `agy 1.6.4 --output-format json`, ни `codex-cli 0.180.0 exec --json` не возвращают self-reported поле `model` в wire-ответе. В `cli_live.py` это фиксируется честно (`model_identity_source="cli_arg_only"`, `model_verified=false`); при наличии `reported_model` расхождение блокируется как `MODEL_MISMATCH`, а при `require_reported_model=True` отсутствие поля блокируется как `MODEL_UNVERIFIED`.
- **Локальная GPU, готовый пакет и конфиг (`engines/vlm-gpu/`, `adapters/ocr/engines/tools_config.py`):**
  - Единый fail-closed конфиг `ToolsConfig` (`deploy/tools.example.json` / `FS_TOOLS_CONFIG` / `FS_TOOL_*_ENABLED` в `deploy/profiles/*.{env,yaml}`): каждый инструмент включается/выключается отдельно, по умолчанию всё внешнее/GPU выключено.
  - Подготовлен и согласован целевой пакет `engines/vlm-gpu/{manifest.json,SHA256SUMS,check_gpu.sh,serve.py,Dockerfile.gpu,README.md}` (`PaddleOCR-VL-1.6/1.8` + `Qwen3-VL-4B/8B-Instruct`, NVIDIA `CUDA ≥ 12.1`, `compute_cap ≥ 8.0`, `VRAM ≥ 16 ГиБ`, loopback-only, запрет `-Thinking`, детектор повторений n-грамм, проверка `SHA256SUMS` весов, `max_retries=0`) и раннер `tests/verify/verify_gpu_hybrid.py` (CPU-fallback/probe по умолчанию и fail-closed `--live-gpu`). Устаревший `engines/deepseek-ocr/` остаётся выключенным для обратной совместимости.
  - Диагностика хоста (`Intel Corporation Raptor Lake-S GT1 [UHD Graphics 770]`, `i915`, `0x8086:0xa780`) детерминированно возвращает `status="gpu_unavailable"`; fallback при `agent_grant=false` дал `escalations_sent=0`, `hidden_paid_switch=false` и сохранённый `EvidenceBundle`.
- **Офлайн-контракты и раннер `E08`:** `tests/verify/verify_https_providers.py` (local TLS по умолчанию; `--live --provider ...` только при явном opt-in и ключе), `tests.unit.test_provider_transports` и `tests.integration.providers` пройдены (`store=false`, `max_retries=0`, `DispatchedUnknown` → только сверка, SSRF/DNS-пиннинг, `VisionCanary`, `USD-8` `BillingReconciler`). Живой платный HTTPS не вызывался.
- **Оставшиеся внешние гейты:** живой платный HTTPS-провайдер для `E08` (`--live`) и дискретный NVIDIA GPU-узел для замера `engines/vlm-gpu/` (`--live-gpu`).
- **Решение владельца (2026-12-27):** дискретный GPU (`gpu-hybrid`) и платные HTTPS-провайдеры (`E08`) сейчас не используются и не проверяются; вся заготовка (`engines/vlm-gpu/`, `tests/verify/verify_gpu_hybrid.py`, `tests/verify/verify_https_providers.py`, `deploy/profiles/gpu-hybrid.*`, fail-closed дефолты `ToolsConfig`) сохраняется в репозитории выключенной по умолчанию.
