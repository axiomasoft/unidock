# Локальный стек `PP-OCRv6` и `MultiTaskCellCriticV2` (`engines/paddle-ocr/`)

Закреплённые офлайн-манифесты, словарь без латинских гомоглифов и контрольные суммы (`SHA256SUMS`) локального CPU OCR и критика №2. Веса моделей в Git не хранятся и монтируются извне с проверкой SHA-256.

## Состав

- `manifest.json` — политика `openvino_fp32` (x86_64) / `onnxruntime_cpu` (ARM64), запрет статического INT8 без профилирования, триггер условного 2-го голоса и fallback на `eslav_PP-OCRv5_mobile_rec`.
- `cyrillic_dict.txt` — кириллический словарь с `−`, `–`, `—`, `,`, `.`, `×`, `²`, `³`, `№`, `∅`, `%`, `±`, `°` и **без латинских гомоглифов**.
- `models/pp_ocrv6_det.json` — детектор `PP-OCRv6_small/medium_det` (Apache-2.0).
- `models/pp_ocrv6_rec_cyrillic.json` — основной распознаватель `metrika-labs/PP-OCRv6_rec_cyrillic` (Apache-2.0, `h=48 px`, полные CTC-логиты `T×V`).
- `models/eslav_pp_ocrv5_mobile_rec.json` — fallback-распознаватель `eslav_PP-OCRv5_mobile_rec` (Apache-2.0, `14 МБ`, при просадке `> 0.5 п.п.` CER на `6 pt`).
- `models/parseq_russian_onnx.json` — условный 2-й голос `PARSeq-Russian ONNX` (Apache-2.0, `~23.8M`).
- `models/multitask_cell_critic_v2.json` — критик №2 `MultiTaskCellCriticV2` (RGB `48×192×3`, 16 мета-признаков, FiLM, 3 головы, FP32, `< 5 мс/кроп`).
- `SHA256SUMS` — контрольные суммы всех файлов каталога.
