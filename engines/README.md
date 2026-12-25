# Подключаемые движки (`engines/`)

Здесь хранятся **только закреплённые манифесты, контрольные суммы (lock-файлы), зависимости и скрипты подготовки** подключаемых движков. Внешние исходники, веса моделей и ссылки на локальные каталоги `../../target/...` сюда не помещаются.

## Текущий состав

| Каталог | Назначение |
|---|---|
| `tesseract/` | CPU OCR и контрольные зависимости Poppler: `best.lock` (текущий профиль Tesseract), `control.lock` (Poppler + Tesseract 5.3.4), `tesseract.lock` (deb-пакеты контрольной среды), `build.sh` (подготовка закреплённого окружения) |
| `ocr/` | `method.lock` — закреплённый SHA-256 манифест конвейера CPU OCR (`adapters/ocr/`) и профилей Tesseract |
| `geometry/` | `manifest.json`, `models/*.json`, `SHA256SUMS`, [README.md](geometry/README.md) — закреплённые ONNX-манифесты конвейера геометрии сканов (`transform/2`) и детерминированный контракт `onnxruntime 1.32.0` (без весов в Git) |
| `tsr/` | `manifest.json`, `models/*.json`, `SHA256SUMS`, [README.md](tsr/README.md) — закреплённые ONNX-манифесты гибридного распознавания структуры таблиц (`tsr-grid/1`) и контракт `HiGHS MILP` / `dcel_fallback` (без весов в Git) |
| `stitching/` | `manifest.json`, `packages.json`, `models/*.json`, `SHA256SUMS`, [README.md](stitching/README.md) — закреплённые офлайн-манифесты межстраничной сборки, горизонтальной склейки и PSS (SHA-256 колёс, запрет `.pth`, лицензионный фильтр против AGPL) |
| `paddle-ocr/` | `manifest.json`, `cyrillic_dict.txt`, `models/*.json`, `SHA256SUMS`, [README.md](paddle-ocr/README.md) — закреплённые офлайн-манифесты `PP-OCRv6` (`OpenVINO FP32`/`ORT`), `eslav_PP-OCRv5_mobile_rec`, `PARSeq-Russian ONNX`, `MultiTaskCellCriticV2` и кириллического словаря без латинских гомоглифов (без весов в Git) |
| `learning/` | `requirements-cpu.txt`, `requirements.txt`, `packages.json`, `Dockerfile.train-gpu`, `SHA256SUMS`, [README.md](learning/README.md) — закреплённые зависимости Контура A (`bwrap` CPU: `torch`/`openvino`/`augraphy`/`lightgbm`) и шаблон Контура B (`--network=none` GPU LoRA от `v0`) |
| `math-solver/` | `manifest.json`, `packages.json`, `SHA256SUMS`, [README.md](math-solver/README.md) — закреплённые офлайн-манифесты `OR-Tools CP-SAT v9.15.6755` (`num_workers=1`, `random_seed=42`) и `SCIP 10.0 Exact` (`SoPlex 8.0`, `PaPILO 3.0`, `VIPR v1.1`, квота `256 МиБ` RSS) + встроенный `exact_rational_mbd` |
| `vlm-gpu/` | `manifest.json`, `models/*.json`, `serve.py`, `Dockerfile.gpu`, `check_gpu.sh`, `SHA256SUMS`, [README.md](vlm-gpu/README.md) — целевой офлайн vLLM GPU-стек (`PaddleOCR-VL-1.6/1.8` + `Qwen3-VL-4B/8B-Instruct`, `network_mode: none`, `enabled_by_default: false`, без `-Thinking` и весов в Git) |
| `deepseek-ocr/` | `manifest.json`, `serve.py`, `Dockerfile.gpu`, `check_gpu.sh`, `README.md` — устаревший опциональный GPU-профиль (`DeepSeek-OCR-2`, выведен из активного плана и оставлен выключенным для обратной совместимости) |

## Примечание о подключении GPU-узла

Дополнительные движки подключаются через единый контракт маршрутизатора уверенности без изменения базового CPU-образа `unidock` (см. [5-уровневый каскад и движки](../docs/architecture/cascade-schemes.md)):

- `paddle-ocr/` — уже интегрированный контур CPU OCR (`PP-OCRv6` / `MultiTaskCellCriticV2` FP32; устаревшая 1-битная Keras/LiteRT CNN удалена);
- `vlm-gpu/` — целевой офлайн GPU-стек (`PaddleOCR-VL-1.6/1.8` + `Qwen3-VL-4B/8B-Instruct`), заменивший `deepseek-ocr/`; натурный прогон требует отдельного дискретного NVIDIA GPU-узла (см. [vlm-gpu/README.md](vlm-gpu/README.md)).
