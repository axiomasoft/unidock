#!/usr/bin/env bash
# Autonomous task launcher for unidock supervisor.
# Runs agy Orchestrator (Neon) = Gemini Neon (High) planner + Gemini Helium (High) executor
# inside an isolated git worktree with cgroup memory limits and mechanical post-gates.
#
# Usage:
#   run-task.sh (--task <slug> | --next) [--round 1|2] [--timeout 7200] [--base HEAD]
#               [--mem-high 7G] [--mem-max 9G] [--extra-note "..."]
#               [--force-fresh] [--render-only] [--dry-run]
set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(cd -- "$SCRIPT_DIR/../.." && pwd)
STATE_DIR="${UNIDOCK_SUPERVISOR_STATE_DIR:-$HOME/.local/state/unidock-supervisor}"

TASK=""
USE_NEXT=0
ROUND="1"
TIMEOUT_SEC="7200"
BASE_REF="HEAD"
MEM_HIGH="${UNIDOCK_MEM_HIGH:-7G}"
MEM_MAX="${UNIDOCK_MEM_MAX:-9G}"
EXTRA_NOTE=""
FORCE_FRESH=0
RENDER_ONLY=0
DRY_RUN=0

usage() {
  sed -n '2,9p' "$0" >&2
  exit 2
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --task) TASK="$2"; shift 2 ;;
    --next) USE_NEXT=1; shift ;;
    --round) ROUND="$2"; shift 2 ;;
    --timeout) TIMEOUT_SEC="$2"; shift 2 ;;
    --base) BASE_REF="$2"; shift 2 ;;
    --mem-high) MEM_HIGH="$2"; shift 2 ;;
    --mem-max) MEM_MAX="$2"; shift 2 ;;
    --extra-note) EXTRA_NOTE="$2"; shift 2 ;;
    --force-fresh) FORCE_FRESH=1; shift ;;
    --render-only) RENDER_ONLY=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage ;;
    *) echo "Unknown arg: $1" >&2; usage ;;
  esac
done

if (( USE_NEXT == 1 )); then
  TASK=$(python3 -B "$SCRIPT_DIR/queue.py" next)
  case "$TASK" in
    ALL_DONE|BLOCKED:*|STALLED:*) echo "$TASK"; exit 0 ;;
  esac
fi
[[ -n "$TASK" ]] || usage
if ! [[ "$ROUND" =~ ^[12]$ ]]; then
  echo "MAX_ROUNDS_EXCEEDED: --round must be 1 or 2 (got '$ROUND')" >&2
  exit 2
fi

TASK_JSON=$(python3 -B "$SCRIPT_DIR/queue.py" info "$TASK")
read -r TASK_ORDER TASK_WAVE TASK_PG19 TASK_SPEC TASK_RESEARCH TASK_SKILLS TASK_TOTAL < <(
  python3 - "$TASK_JSON" <<'PYJ'
import json, sys
d = json.loads(sys.argv[1])
print(
    d["order"],
    d["wave"],
    "1" if d["pg19"] else "0",
    d["spec"],
    ",".join(d["research"]),
    ",".join(d["skills"]),
    d["total"],
)
PYJ
)

WT="$STATE_DIR/worktrees/$TASK"
BRANCH="supervisor/$TASK"
TARGET_DIR="$STATE_DIR/cargo-target"
LOG_DIR="$STATE_DIR/logs"
PROMPT_FILE="$LOG_DIR/${TASK}-r${ROUND}-prompt.txt"
STDOUT_FILE="$LOG_DIR/${TASK}-r${ROUND}-stdout.txt"
REPORT_FILE="$LOG_DIR/${TASK}-r${ROUND}-report.md"
META_FILE="$LOG_DIR/${TASK}-r${ROUND}-meta.json"
PREV_META="$LOG_DIR/${TASK}-r1-meta.json"
ORCH_SETTINGS='{"model":"Orchestrator (Neon)","orchestrator":{"planner":"Gemini Neon (High)","executor":"Gemini Helium (High)"}}'

BASE_SHA_FULL=$(git -C "$REPO_ROOT" rev-parse "$BASE_REF")
if (( ROUND == 2 )) && [[ -r "$PREV_META" ]]; then
  BASE_SHA_FULL=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["base_sha"])' "$PREV_META")
fi

mkdir -p "$LOG_DIR" "$STATE_DIR/worktrees"
PROMPT_TMP="$LOG_DIR/.${TASK}-r${ROUND}-prompt.$$.tmp"
trap 'rm -f "$PROMPT_TMP"' EXIT

python3 - "$PROMPT_TMP" \
  "$TASK" "$TASK_ORDER" "$TASK_TOTAL" "$TASK_WAVE" "$TASK_PG19" "$TASK_SPEC" \
  "$TASK_RESEARCH" "$TASK_SKILLS" "$ROUND" "$BASE_SHA_FULL" "$BRANCH" "$WT" \
  "$TARGET_DIR" "$REPORT_FILE" "$PREV_META" "$EXTRA_NOTE" <<'PYP'
import json
import pathlib
import sys

(
    prompt_path,
    task,
    order,
    total,
    wave,
    pg19_s,
    spec,
    research_csv,
    skills_csv,
    round_s,
    base_sha,
    branch,
    wt,
    target_dir,
    report_file,
    prev_meta_path,
    extra_note,
) = sys.argv[1:18]

pg19 = pg19_s == "1"
rnd = int(round_s)
research_refs = ", ".join(
    f"`artifacts/research/25.12.2026/outputs/{n}.md`" for n in research_csv.split(",") if n
)
skills_refs = ", ".join(
    f"`.agents/skills/{s}/SKILL.md`" for s in skills_csv.split(",") if s
)
pg19_block = (
    "PostgreSQL 19 (`pg19=true`): перед коммитом прогони профильные миграции/интеграционные тесты через "
    "`./tests/verify-database.sh` или `tests/cluster.sh` (строго одна чистая инстанция, без утечек контейнеров)."
    if pg19
    else "Без PG19 (`pg19=false`): не запускай PostgreSQL-кластер без прямой необходимости."
)

r2_block = ""
if rnd == 2:
    prev_text = ""
    p = pathlib.Path(prev_meta_path)
    if p.is_file():
        data = json.loads(p.read_text(encoding="utf-8"))
        prev_text = json.dumps(
            {
                "failed_checks": data.get("failed_checks"),
                "failure_tails": data.get("failure_tails"),
                "candidate_sha": data.get("candidate_sha"),
                "dirty_files": data.get("dirty_files"),
                "commits_ahead": data.get("commits_ahead"),
            },
            ensure_ascii=False,
            indent=2,
        )
    r2_block = (
        f"\n## ROUND 2 RECOVERY (worktree сохранён)\n"
        f"Предыдущий прогон завершился с ошибками пост-гейта. НЕ сбрасывай коммиты Round 1.\n"
        f"Исправь первопричину каждой упавшей проверки и добейся чистого коммита:\n```json\n{prev_text}\n```\n"
    )

extra_block = f"\n## Дополнительный контекст\n{extra_note.strip()}\n" if extra_note.strip() else ""

prompt = f"""Ты автономный исполнитель задачи **`{task}`** (`{order}/{total}`, Волна {wave}, `round={rnd}`).
Режим: **Orchestrator (Neon)** — планировщик `Gemini Neon (High)` полностью исследует живой код и составляет план, исполнитель `Gemini Helium (High)` аккуратно реализует всё без хвостов.

## Контекст запуска
- **Worktree (единственный рабочий каталог):** `{wt}`
- **Ветка для коммитов:** `{branch}` (база `{base_sha}`)
- **Карточка задачи (главный контракт):** `{spec}`
- **Релевантные скиллы (прочитай перед правками):** {skills_refs}
- **Первоисточники исследований (вторичны по отношению к `AGENTS.md` и живому `HEAD`):** {research_refs}
- **Общий тёплый `CARGO_TARGET_DIR`:** `{target_dir}` (НЕ переопределяй `RUSTFLAGS` и `CARGO_TARGET_DIR`)
- {pg19_block}
{r2_block}{extra_block}
## Протокол автономной работы без хвостов (Zero-Tail Protocol)
1. Прочитай `AGENTS.md`, `{spec}` и указанные скиллы. Живой код на `HEAD` главнее устаревших заметок.
2. Заверши **все** выполнимые пункты чеклиста `- [ ]` в `{spec}` чистыми атомарными conventional-коммитами в ветке `{branch}`.
3. **Ноль хвостов и заглушек:** никаких `todo!()`, `unimplemented!()`, пустых обёрток, закомментированных тестов или пропущенных ошибок. Если внешний бинарник, GPU или платный API недоступны на этом офлайн-хосте — реализуй полноценный офлайн-контракт/манифест/адаптер с автотестом и честно зафиксируй внешнее ограничение в разделе `## Фактический итог выполнения` карточки задачи (без поломки сборки).
4. **Неизменные законы `AGENTS.md` (L0):**
   - Нейтральное ядро: `0` доменной лексики (сметы, ТЗ, НДС, руб, Agelto, предметные регулярки) в `crates/`, `bins/`, `adapters/`, `ops/`, `tools/`, `migrations/`, `benchmarks/`.
   - Точный `Decimal` (без `float` для денег/объёмов/итогов); строгие 4 состояния (`0`, `""`, `absent`, `gap`); каждый вывод ссылается на `address/1`.
   - `reader-worker` под `seccomp` без `sqlx`/`tokio`/`reqwest`/`unidock-core`, сети и ФС.
   - Миграции `migrations/pg19/001..010` неизменяемы; новые — строго `011+` с обновлением `migrations/pg19/SHA256SUMS`; разрешены только префиксы `lib_`/`wrk_`/`pol_`/`hst_`/`srch_`/`rev_`.
   - Контракты `D18 v1` (`schemas/v1/address.json`, `schemas/host/v1/*`) заморожены по SHA-256; каталог `schemas/v2/` запрещён; при любых правках схем обновляй `schemas/SHA256SUMS`.
   - В `adapters/` и `tools/` чистый Python (без `.json`/`.sql`/`.lock`, без `sys.path.insert`, файлы `<= 500` строк); в `extensions/` запрещены `re`/`regex`; без plan-кодов (`stage*`, `d15`, `e05`, `g13`) в именах `.py`/`.rs`.
   - Временные файлы хоста — **только** локальный `tmp/` через `ops/scratch.py` (`Scratch()` / `python3 -B ops/scratch.py run ...`), ничего не писать в общий `/tmp`.
5. **Оптимальный цикл сборки и тестов:**
   - Все команды запускай в foreground (без фоновых `&` и `sleep`-поллинга).
   - В цикле отладки используй быстрые `cargo check -p <crate> --tests` и точечные тесты; тяжёлый `cargo clippy --locked --offline -p <touched> --all-targets -- -D warnings` запускай **один раз** на финальном гейте.
6. **Обязательный финальный предкоммитный гейт:**
   - `python3 -B -m tests.check_repo`
   - `python3 -B -m unittest tests.unit.test_package_boundary`
   - `cargo fmt --all --check`
   - scoped `cargo clippy --locked --offline -p <touched_crates> --all-targets -- -D warnings`
   - scoped `cargo test --locked --offline -p <touched_crates>` (и `cargo test --locked --offline -p unidock-reader-worker` / `cargo tree` проверка, если затронут `reader-worker`)
   - точечные `python3 -B -m unittest ...` по затронутым Python-модулям
   - `python3 -B ops/scratch.py status` (строго `clean`)
7. **Фиксация результата и самокоммит:**
   - В `{spec}` отметь выполненные пункты `[x]` и добавь раздел `## Фактический итог выполнения` (список коммитов, пройденных проверок и любых честных внешних ограничений). **Папку `backlog/{task}/` НЕ удаляй**, чтобы не ломать перекрёстные ссылки соседних задач в очереди.
   - Закоммить **все** изменения (код, тесты, схемы/миграции + `SHA256SUMS`, обновлённую `{spec}`) чистыми conventional-коммитами в ветке `{branch}`. `git status --porcelain` обязан быть **пуст**.
8. **Контракт отчёта:** подробный отчёт запиши в `{report_file}`. В финальный stdout выведи **строго <= 8 строк**:
   `STATUS`, `HEAD_SHA`, `COMMITS`, `GATES`, `REPORT_PATH`, `NEXT`.
"""

pathlib.Path(prompt_path).write_text(prompt, encoding="utf-8")
PYP

if (( RENDER_ONLY == 1 )); then
  cat "$PROMPT_TMP"
  exit 0
fi

if (( DRY_RUN == 1 )); then
  cat <<SUMMARY
[DRY-RUN] run-task.sh
  TASK      : $TASK ($TASK_ORDER/$TASK_TOTAL, W$TASK_WAVE, pg19=$TASK_PG19, round=$ROUND)
  SPEC      : $TASK_SPEC
  RESEARCH  : $TASK_RESEARCH
  SKILLS    : $TASK_SKILLS
  MODEL     : gemini-pro-orchestrator-neon (planner=Gemini Neon High, executor=Gemini Helium High)
  BASE      : ${BASE_SHA_FULL:0:12}
  WORKTREE  : $WT (branch=$BRANCH)
  TARGET    : $TARGET_DIR
  MEMORY    : MemoryHigh=$MEM_HIGH MemoryMax=$MEM_MAX TIMEOUT=${TIMEOUT_SEC}s
  REPORT    : $REPORT_FILE
  META      : $META_FILE
SUMMARY
  exit 0
fi

# Serialize workers on the shared warm cargo target.
exec 9>"$STATE_DIR/.worker.lock"
if ! flock -n 9; then
  echo "WORKER_BUSY: another supervisor worker holds $STATE_DIR/.worker.lock" >&2
  exit 3
fi

"$SCRIPT_DIR/disk-guard.sh" --prune
# shellcheck source=/dev/null
source "$SCRIPT_DIR/cargo-env.sh"
export CARGO_TARGET_DIR="$TARGET_DIR"
export UNIDOCK_SUPERVISOR_STATE_DIR="$STATE_DIR"

if (( ROUND == 1 )); then
  if [[ -d "$WT" ]] && (( FORCE_FRESH == 0 )); then
    echo "WORKTREE_EXISTS: $WT already exists (use --round 2 or --force-fresh)" >&2
    exit 1
  fi
  git -C "$REPO_ROOT" worktree remove --force "$WT" 2>/dev/null || true
  git -C "$REPO_ROOT" branch -D "$BRANCH" 2>/dev/null || true
  git -C "$REPO_ROOT" worktree add -b "$BRANCH" "$WT" "$BASE_SHA_FULL"
else
  [[ -d "$WT" ]] || { echo "ROUND2_ABORT: worktree $WT missing" >&2; exit 1; }
fi

cp -f "$PROMPT_TMP" "$PROMPT_FILE"
PROMPT_TEXT=$(cat "$PROMPT_FILE")
python3 -B "$SCRIPT_DIR/queue.py" mark "$TASK" --status running --round "$ROUND" >/dev/null

echo "▶ [$TASK_ORDER/$TASK_TOTAL] START $TASK (R$ROUND, W$TASK_WAVE, pg19=$TASK_PG19, base=${BASE_SHA_FULL:0:12})"
set +e
(
  cd -- "$WT"
  systemd-run --user --scope -p "MemoryHigh=${MEM_HIGH}" -p "MemoryMax=${MEM_MAX}" \
    nice -n 15 ionice -c 3 \
    python3 -B ops/scratch.py run \
    agy --model gemini-pro-orchestrator-neon \
        --settings "$ORCH_SETTINGS" \
        --mode accept-edits \
        --dangerously-skip-permissions \
        --print-timeout "${TIMEOUT_SEC}s" \
        -p "$PROMPT_TEXT" > "$STDOUT_FILE" 2>&1
)
AGY_RC=$?
set -e

# Mechanical post-gates inside the worktree.
POST_HEAD=$(git -C "$WT" rev-parse HEAD)
COMMITS_AHEAD=$(git -C "$WT" rev-list --count "${BASE_SHA_FULL}..${POST_HEAD}")
DIRTY_FILES=$(git -C "$WT" status --porcelain | wc -l | tr -d ' ')

CHECK_LOG_DIR="$LOG_DIR/checks-${TASK}-r${ROUND}"
rm -rf "$CHECK_LOG_DIR"
mkdir -p "$CHECK_LOG_DIR"

FAILED_CHECKS=()
check_step() {
  local name="$1"
  shift
  if ! (cd -- "$WT" && "$@" > "$CHECK_LOG_DIR/${name}.log" 2>&1); then
    FAILED_CHECKS+=("$name")
  fi
}

if (( COMMITS_AHEAD == 0 )); then
  FAILED_CHECKS+=("no_commits_ahead")
fi
if (( DIRTY_FILES > 0 )); then
  FAILED_CHECKS+=("dirty_worktree")
  git -C "$WT" status --porcelain > "$CHECK_LOG_DIR/dirty_worktree.log" 2>&1 || true
fi
check_step "check_repo" python3 -B -m tests.check_repo
check_step "test_package_boundary" python3 -B -m unittest tests.unit.test_package_boundary
check_step "cargo_fmt" cargo fmt --all --check
check_step "scratch_status" python3 -B ops/scratch.py status

POST_GATE_OK=0
if (( ${#FAILED_CHECKS[@]} == 0 )); then
  POST_GATE_OK=1
fi

FAILED_CSV=""
if (( ${#FAILED_CHECKS[@]} > 0 )); then
  FAILED_CSV=$(IFS=','; echo "${FAILED_CHECKS[*]}")
fi

python3 - "$META_FILE" "$TASK" "$ROUND" "$BASE_SHA_FULL" "$POST_HEAD" \
  "$COMMITS_AHEAD" "$DIRTY_FILES" "$AGY_RC" "$POST_GATE_OK" "$FAILED_CSV" "$CHECK_LOG_DIR" "$REPORT_FILE" "$STDOUT_FILE" <<'PYM'
import json
import pathlib
import sys
import time

(
    meta_path,
    task,
    round_s,
    base_sha,
    post_head,
    commits_s,
    dirty_s,
    agy_rc_s,
    ok_s,
    failed_csv,
    check_dir,
    report_file,
    stdout_file,
) = sys.argv[1:14]

failed = [x for x in failed_csv.split(",") if x]
tails = {}
cdir = pathlib.Path(check_dir)
for name in failed:
    log_p = cdir / f"{name}.log"
    if log_p.is_file():
        lines = log_p.read_text(encoding="utf-8", errors="replace").splitlines()
        tails[name] = "\n".join(lines[-25:])

meta = {
    "task": task,
    "round": int(round_s),
    "base_sha": base_sha,
    "candidate_sha": post_head,
    "commits_ahead": int(commits_s),
    "dirty_files": int(dirty_s),
    "agy_exit": int(agy_rc_s),
    "post_gate_ok": ok_s == "1",
    "failed_checks": failed,
    "failure_tails": tails,
    "report_file": report_file,
    "stdout_file": stdout_file,
    "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
}
pathlib.Path(meta_path).write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PYM

if (( POST_GATE_OK == 1 )); then
  python3 -B "$SCRIPT_DIR/queue.py" mark "$TASK" --status candidate --sha "$POST_HEAD" --round "$ROUND" >/dev/null
  echo "■ [$TASK] R$ROUND AGY_EXIT=$AGY_RC POST_GATE=OK commits=$COMMITS_AHEAD dirty=$DIRTY_FILES sha=${POST_HEAD:0:12} meta=$META_FILE"
  exit 0
else
  echo "■ [$TASK] R$ROUND AGY_EXIT=$AGY_RC POST_GATE=FAIL failed=$FAILED_CSV commits=$COMMITS_AHEAD dirty=$DIRTY_FILES sha=${POST_HEAD:0:12} meta=$META_FILE"
  exit 1
fi
