# Локальный GPU vLLM-стек (`engines/vlm-gpu/`)

Офлайн-стек VLM (`network_mode: none`, `enabled_by_default: false`, `max_retries: 0`, `paid_fallback_allowed: false`), заменяющий `DeepSeek-OCR-2` на пару пермиссивных Apache-2.0 моделей:

- **L3a (структурный и штамповый VLM):** `PaddleOCR-VL-1.6/1.8` (`0.9B`, `4–8 ГБ` VRAM с KV-кэшем и `PP-DocLayoutV3`, встроенное распознавание печатей, 109 языков).
- **L3b (слепой арбитр `EvidenceBundle`):** `Qwen3-VL-4B-Instruct` (`16 ГБ` VRAM) или `Qwen3-VL-8B-Instruct` (`24 ГБ` L4 `FP8`/`BF16`). Строго **`-Instruct`** — варианты `-Thinking` запрещены и отклоняются `fail-closed`.

## Параметры декодирования по умолчанию

- `temperature = 0`, `seed = 42`, `logprobs = 5`, `guided_json = true`, `max_pixels` fixed (`1 003 520`).
- Динамический потолок `max_tokens = 15 + 65 * n_slots`.
- Детектор повторений n-грамм (`n=4`, `max_repeats=3`) с переводом сбоя в `ENGINE_UNAVAILABLE` (`vlm_repetition_loop`).
- Веса не хранятся в Git; монтируются read-only с обязательной проверкой `SHA256SUMS`.

## Отвергнутые альтернативы

`DeepSeek-OCR-2`, `MinerU2.5`, `Qwen2.5-VL-3B`, `olmOCR-2-7B`, `SmolDocling`, `Granite-Docling-258M`, `MonkeyOCR-v1`, `Surya-2`, `Marker`.

## Автономная проверка

```bash
chmod +x engines/vlm-gpu/check_gpu.sh
./engines/vlm-gpu/check_gpu.sh
```
