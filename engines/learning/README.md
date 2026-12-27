# Контур локального обучения (`engines/learning/`)

Закреплённые зависимости и контейнерный шаблон для 2-контурного дообучения (`tools/learning/`):

- `requirements-contour-a.txt` — минимальный детерминированный CPU-профиль Контура A (`numpy`, `pillow`, `lightgbm`, `scipy`, `scikit-learn`, `onnxruntime`, `openvino`, `highspy`, `augraphy`, `albumentations`, `jsonschema`; без PyTorch/PEFT/CUDA).
- `requirements-contour-b-gpu.txt` — профиль Контура B для изолированного GPU-дообучения (`torch`, `peft`, `safetensors`, `timm`, `einops`).
- `requirements-cpu.txt` (и синхронный `requirements.txt`) — полный объединённый CPU-профиль (`pkg==ver`) для локальной верификации всех модулей. Устаревшие `tensorflow-cpu`, `keras` и `ai-edge-litert` удалены.
- `setup_cpu_env.sh` — идемпотентный установщик изолированного CPU-окружения в `target/learning/env` (вне Git; поддерживает `--contour-a`, ставит `torch==2.6.0+cpu` через `first-index` без `unsafe-best-match`, использует локальный `tmp/` через `ops/scratch.py`, затем проверяет пины через `python3 -B -m tools.learning check-env`).
- `packages.json` — политика цепочки поставок: обязательный SHA-256 колёс, запрет `.pth`-файлов, запрет `AGPL`/`GPL`/`SSPL`/`BSL`.
- `Dockerfile.train-gpu` — шаблон изолированного GPU-контейнера Контура B (`--network=none`, CDI, `CUBLAS_WORKSPACE_CONFIG=:4096:8`, `CUDNN_DETERMINISTIC=1`, `CTC_BACKWARD_DEVICE=cpu`, свежая LoRA/DoRA от замороженной базы `v0`, `ENTRYPOINT ["python3", "-B", "-m", "tools.learning.train"]`).
- `SHA256SUMS` — контрольные суммы всех файлов каталога.
