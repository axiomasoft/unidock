# Автономный супервизор очереди `unidock`

Лёгкий контур последовательного выполнения 13 инженерных задач (волны 1–5 из `backlog/README.md`) с экономией контекста:

- **Супервизор:** `Gemini Helium (Low)` (`agy --model gemini-helium-low`) — только вызывает `queue.py`, `run-task.sh` и `merge-task.sh`, не читает код и длинные логи.
- **Исполнитель каждой задачи:** `agy` **Orchestrator (Neon)** (`Gemini Neon (High)` планировщик + `Gemini Helium (High)` исполнитель) в изолированном git worktree с cgroup-лимитами памяти (`MemoryHigh=7G`, `MemoryMax=9G`), общим тёплым `CARGO_TARGET_DIR`, механическими пост-гейтами, Zero-Tail Protocol и самокоммитом.
- **Исключены из авто-очереди (внешние гейты Волны 6):** `gpu-hybrid-qualification`, `d15-independent-acceptance`, `e14-physical-deletion-signoff`.

## Файлы комплекта

| Файл | Назначение |
|---|---|
| `queue.py` | Жёсткая очередь 1..13 с зависимостями, `preflight`, `list`, `next`, `info`, `mark`, `retire-task` |
| `cargo-env.sh` | Общий профиль Cargo (`CARGO_INCREMENTAL=0`, `DEBUG=0`, `OFFLINE=true`, авто-детект `lld`) |
| `disk-guard.sh` | Контроль свободного места (`MIN=15G`, `SOFT=25G`), уборка мёртвых `unidock-` контейнеров и дедупликация `debug/deps` |
| `run-task.sh` | Запуск воркера в worktree под `systemd-run` + `ops/scratch.py` + механические пост-гейты (R1 и R2) |
| `merge-task.sh` | Безопасная интеграция проверенной ветки `supervisor/<slug>` в `main`, очистка worktree и запись в `PROGRESS.md` |
| `SUPERVISOR-PROMPT.md` | Готовый `/goal`-промпт для сессии `Gemini Helium (Low)` |

## Основные команды

```bash
# Проверка окружения, инструментов, диска, git status и всех 13 карточек
python3 -B ops/supervisor/queue.py preflight

# Просмотр полной очереди и прогресса
python3 -B ops/supervisor/queue.py list

# Следующая доступная задача
python3 -B ops/supervisor/queue.py next --json

# Dry-run и просмотр генерируемого промпта исполнителя
ops/supervisor/run-task.sh --next --dry-run
ops/supervisor/run-task.sh --next --render-only

# Безопасное удаление завершённой карточки backlog с переписыванием входящих ссылок
python3 -B ops/supervisor/queue.py retire-task <slug>
```

## Запуск автономного цикла

1. Убедитесь, что `main` чист и `python3 -B ops/supervisor/queue.py preflight` возвращает `"ok": true`.
2. Запустите `agy --model gemini-helium-low` из корня репозитория.
3. Скопируйте `/goal`-промпт из `ops/supervisor/SUPERVISOR-PROMPT.md`.

## Состояние и логи

Все рабочие каталоги супервизора хранятся вне репозитория и вне общего `/tmp` в `${UNIDOCK_SUPERVISOR_STATE_DIR:-$HOME/.local/state/unidock-supervisor}`:

- `state.json` — статусы задач и SHA коммитов.
- `PROGRESS.md` — компактный журнал завершённых задач.
- `logs/` — промпты, `stdout`, отчёты, `*-meta.json` и логи пост-гейтов.
- `worktrees/` — изолированный worktree активной задачи.
- `cargo-target/` — общий тёплый кэш Cargo.

## Переменные окружения

- `UNIDOCK_SUPERVISOR_STATE_DIR` — каталог состояния (по умолчанию `$HOME/.local/state/unidock-supervisor`).
- `UNIDOCK_MEM_HIGH` / `UNIDOCK_MEM_MAX` — лимиты cgroup для воркера (по умолчанию `7G` / `9G`).
- `UNIDOCK_DISK_MIN_GB` / `UNIDOCK_DISK_SOFT_GB` — пороги `disk-guard.sh` (по умолчанию `15` / `25`).
- `CARGO_BUILD_JOBS`, `RAYON_NUM_THREADS`, `RUST_TEST_THREADS` — лимиты параллельности в `cargo-env.sh`.
