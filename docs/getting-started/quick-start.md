# Быстрый старт

## 1. Проверка окружения и тестов репозитория

Все временные файлы хоста ведутся строго внутри локального `tmp/` через `ops/scratch.py`:

```bash
python3 -B ops/scratch.py status
python3 -B -m tests.check_repo
python3 -B -m unittest discover -s tests -p 'test_*.py'
```

## 2. Сборка и запуск контейнеров

Сборка образов и запуск стенда описаны в [Установке и эксплуатации](installation.md). Базовый поток:

```bash
ops/build.sh
docker compose -f deploy/compose.yaml up -d --wait
```

База данных PostgreSQL 19 слушает только закрытый Unix-сокет внутри Docker-комплекта — наружные TCP-порты не публикуются.

## 3. Пакетный прогон документов

Передача каталога документов по протоколу [D18](../integration/host-api.md) с квитанцией, постраничным чтением и отчётом об остатке:

```bash
python3 -B -m ops.batch --project <имя_проекта> --directory /path/to/docs --out target/reports/batch
```

Подробности формата выдачи и идемпотентного повтора — в [Пакетной обработке](../integration/batch.md).

## 4. Выбор схемы OCR-каскада

В Python-адаптерах каскада (`adapters/ocr/cascade/cascade.py`) схема выбирается политикой:

```python
from adapters.ocr.cascade.cascade import CascadePolicy, CascadeRouter, CascadeScheme
from adapters.ocr.engines.registry import default_registry

registry = default_registry(gpu_available=False)
router = CascadeRouter()

# Вариант 1: только локальный CPU (0 внешних вызовов)
policy_cpu = CascadePolicy(scheme=CascadeScheme.CPU_ONLY, threshold=0.85)

# Вариант 2: CPU + точечная эскалация спорного хвоста в AGY
policy_hybrid = CascadePolicy(
    scheme=CascadeScheme.CPU_HYBRID_AGENT,
    threshold=0.85,
    agent_grant=True,
    preferred_agent="agy",
    evidence_dpi=300,
)

# Вариант 3: CPU + опциональный GPU (`vlm_gpu`: PaddleOCR-VL-1.6/1.8 + Qwen3-VL-4B/8B-Instruct) + fallback в AGY при gpu_unavailable
policy_gpu = CascadePolicy(
    scheme=CascadeScheme.GPU_HYBRID,
    gpu_available=False,
    agent_grant=True,
)
```

Подробнее о всех уровнях L0–L4 и `EvidenceBundle` — в [5-уровневом каскаде и движках](../architecture/cascade-schemes.md).

## 5. Локальный просмотр этой документации (VitePress)

```bash
npm install
npm run docs:dev      # режим разработки с live reload
npm run docs:build    # статическая сборка в docs/.vitepress/dist
npm run docs:preview  # предпросмотр собранного сайта
```

Каталоги `node_modules/`, `docs/.vitepress/cache/` и `docs/.vitepress/dist/` исключены из Git и Docker-контекста.
