# Опциональный GPU-движок `deepseek-ocr` (`DeepSeek-OCR-2`)

Каталог содержит декларативный манифест (`manifest.json`), офлайн-диагностику (`check_gpu.sh`), loopback-сервер (`serve.py`) и шаблон GPU-образа (`Dockerfile.gpu`). Веса моделей в Git не хранятся и подключаются внешне с проверкой `SHA256SUMS`.

## Требования к целевому GPU-узлу

| Параметр | Минимум | Рекомендуемо |
|---|---|---|
| Ускоритель | NVIDIA (CUDA) | NVIDIA L4 / A10 / RTX 4090 / A100 |
| CUDA | `12.1` | `12.4+` |
| Compute Capability | `8.0` | `8.6+` |
| VRAM | `16 384 МиБ` | `24 576 МиБ` |
| Docker runtime | `nvidia` | `nvidia` |

## Пошаговый запуск и аттестация на NVIDIA-компьютере

### 1. Проверка железа и Docker runtime

```bash
./engines/deepseek-ocr/check_gpu.sh --require-gpu
```

На интегрированной графике без CUDA (например, `Intel UHD Graphics 770`, `i915`, `0x8086:0xa780`) скрипт возвращает `status: "gpu_unavailable"` и код выхода `2`.

### 2. Подготовка внешних весов с контрольными суммами

Поместите веса модели в локальный каталог вне Git (например, `/srv/models/deepseek-ocr-2`) и зафиксируйте `SHA256SUMS`:

```bash
cd /srv/models/deepseek-ocr-2
sha256sum *.safetensors *.json *.model > SHA256SUMS 2>/dev/null || find . -maxdepth 1 -type f ! -name SHA256SUMS -exec sha256sum {} + | sed 's| \./| |' > SHA256SUMS
```

`serve.py` отказывается запускаться в режиме `gpu_ready` без валидного `SHA256SUMS` и не выполняет сетевых загрузок (`local_files_only=True`).

### 3. Включение инструментов через конфиг

Скопируйте [deploy/tools.example.json](../../deploy/tools.example.json) в локальный `tools.json` (вне Git) и включите только нужные переключатели, либо задайте переменные окружения поверх [deploy/profiles/gpu-hybrid.env](../../deploy/profiles/gpu-hybrid.env):

```bash
export FS_CASCADE_SCHEME=gpu-hybrid
export FS_TOOL_DEEPSEEK_OCR_ENABLED=true
export FS_TOOL_DEEPSEEK_OCR_ENDPOINT=http://127.0.0.1:8091/v1/ocr
export FS_TOOL_DEEPSEEK_OCR_TIMEOUT_S=30
# Все остальные инструменты остаются false до явного включения:
# FS_TOOL_AGY_ENABLED=false FS_TOOL_CODEX_ENABLED=false FS_AGENT_GRANT=false
```

### 4. Запуск loopback-воркера `serve.py`

Вариант А (локальный Python venv с `torch` + `transformers` + `pillow`):

```bash
python3 -B engines/deepseek-ocr/serve.py \
  --host 127.0.0.1 \
  --port 8091 \
  --weights-dir /srv/models/deepseek-ocr-2
```

Вариант Б (Docker с `Dockerfile.gpu` и `network_mode: none`):

```bash
docker build -f engines/deepseek-ocr/Dockerfile.gpu -t unidock/gpu-ocr:current engines/deepseek-ocr
docker run --rm --gpus all --network none --read-only \
  -v /srv/models/deepseek-ocr-2:/weights:ro \
  unidock/gpu-ocr:current
```

Проверка готовности: `curl -s http://127.0.0.1:8091/health` → `"status": "gpu_ready"`.

### 5. Натурная проверка на GPU-узле

```bash
# На CPU-хосте (проверка fallback gpu_unavailable и loopback-протокола):
python3 -Bu -m tests.verify.verify_gpu_hybrid

# На целевом NVIDIA-узле (замер p50/p95, VRAM peak и canary-точности):
FS_TOOL_DEEPSEEK_OCR_ENABLED=true \
  python3 -Bu -m tests.verify.verify_gpu_hybrid --live-gpu
```

Отчёт сохраняется в `target/reports/gpu-hybrid-qualification.json` (вне Git).

## Контракт безопасного отката (`gpu_unavailable`)

- `serve.py` принимает только loopback-адрес (`127.0.0.1` / `::1`); `max_retries: 0`.
- При `gpu_unavailable` маршрутизатор `CascadeRouter` не теряет данные и не выполняет скрытого переключения на платный внешний API: уверенные локальные ячейки остаются в `accept_local`, спорный хвост фиксируется явным пробелом `gap` (`gpu_unavailable`) с сохранённым `EvidenceBundle`.
