# Контур локального обучения (`engines/learning/`)

Закреплённые зависимости и контейнерный шаблон для 2-контурного дообучения (`tools/learning/`):

- `requirements-cpu.txt` (и синхронный `requirements.txt`) — строгие пины `pkg==ver` современного CPU-стека (`torch`, `openvino`, `onnxruntime`, `rapidocr-onnxruntime`, `highspy`, `jsonschema`, `augraphy`, `albumentations`, `lightgbm`, `peft`, `safetensors`, `timm`). Устаревшие `tensorflow-cpu`, `keras` и `ai-edge-litert` удалены.
- `setup_cpu_env.sh` — идемпотентный установщик изолированного CPU-окружения в `target/learning/env` (вне Git; ставит `torch==2.6.0+cpu` без ~2.5 ГБ CUDA-колёс, использует локальный `tmp/` через `ops/scratch.py`, затем проверяет пины через `python3 -B -m tools.learning check-env`).
- `packages.json` — политика цепочки поставок: обязательный SHA-256 колёс, запрет `.pth`-файлов, запрет `AGPL`/`GPL`/`SSPL`/`BSL`.
- `Dockerfile.train-gpu` — шаблон изолированного GPU-контейнера Контура B (`--network=none`, CDI, `CUBLAS_WORKSPACE_CONFIG=:4096:8`, `CUDNN_DETERMINISTIC=1`, `CTC_BACKWARD_DEVICE=cpu`, свежая LoRA/DoRA от замороженной базы `v0`).
- `SHA256SUMS` — контрольные суммы всех файлов каталога.
