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
| `learning/` | `requirements.txt` — закреплённые CPU-зависимости изолированного обучения Tesseract LSTM / Keras / LiteRT для `tools/learning/` |
| `deepseek-ocr/` | `manifest.json`, `check_gpu.sh`, `README.md` — манифест опционального GPU-профиля (`DeepSeek-OCR-2`), требования CUDA/VRAM и офлайн-диагностика `gpu_unavailable` (без весов в Git) |

## Опциональные будущие движки

Дополнительные движки подключаются через единый контракт маршрутизатора уверенности без изменения базового CPU-образа `unidock` (см. [5-уровневый каскад и движки](../docs/architecture/cascade-schemes.md)):

- `paddle/` — независимый второй контур CPU OCR;
- `litert/` — лёгкий классификатор уверенности, запятых и дефектов OCR (TensorFlow/Keras → LiteRT на CPU);
- натурный прогон `deepseek-ocr/` требует отдельного дискретного NVIDIA GPU-узла (см. [deepseek-ocr/README.md](deepseek-ocr/README.md)).
