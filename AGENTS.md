# unidock — законы работы агента (L0)

> **Приоритет и живой код:** живой код на `HEAD` главнее устаревших заметок (расхождения фиксировать явно). Архитектурные решения (`D00–D18`) ведутся в тематических разделах [docs/](docs/README.md) — централизованного `DECISIONS.md` больше нет.

1. **Нейтральное ядро и точность данных:**
   - `0` хост- и доменного хардкода (смет, ТЗ, Agelto, НДС, предметных регулярных выражений и заголовков) в `crates/`, `bins/`, `adapters/`, `ops/`, `tools/`, `migrations/`, `benchmarks/`. Запрещено перекладывать предметные константы из `adapters/` в `benchmarks/` или `tools/` — предметные данные и правила живут только в `extensions/<name>/`.
   - В расчётах только точный `Decimal` (без `float`); строгое различение `0`, `""`, `absent` и `gap`; каждый вывод ссылается на `address/1`.
2. **Архитектура, изоляция и PostgreSQL 19:**
   - Rust 1.99.1 (`unidock` + песочницы `reader-worker` и `pdf-render-worker` под `seccomp` `SECCOMP_RET_KILL_PROCESS` + Landlock без `sqlx`/`tokio`/`reqwest`/`unidock-core`, сети и ФС).
   - PostgreSQL 19 UTF8 через закрытый Unix-сокет (без TCP-портов); префиксы таблиц `lib_`/`wrk_`/`pol_`/`hst_`/`srch_`/`rev_`; неизменяемые миграции `migrations/pg19/001..014` + `SHA256SUMS`.
   - Единственный межпроектный контракт — `D18` через Unix-сокет с закреплёнными SHA-256 схем `v1`.
   - Предметные модули `D12` — только в `extensions/<name>/` (`narrowing_only`, импорт `extensions` из ядра запрещён).
3. **Безопасность, fail-closed и дефолты:**
   - Офлайн по умолчанию (`D00`, `D11`; `Proxyma` и `BrowseHub` исключены); fail-closed при недоступности PDP или отставании журнала (`D04`).
   - `max_retries=0` и резерв до отправки (`D07`, `D14`); удержание `keep`, физическое удаление выключено (`D13`).
   - Штатный PDF/OCR и внешние агенты выключены до приёмки (`D15`, `D16`); строгая изоляция когорт `D15` по целым `family_id`.
4. **Стандарт репозитория и модульность:**
   - В рабочем дереве только актуальное состояние ([docs/architecture/repo-standard.md](docs/architecture/repo-standard.md)); запрещены `reports/`, `integrations/`, `research/`, `plan/`, `experiments/`, `examples/`, `engines/darkline/`, корневой `DECISIONS.md` и номера этапов в именах (`test_stage*`).
   - В `adapters/` и `tools/` чистый Python (без `.json`/`.sql`/`.lock` и `sys.path.insert`).
   - Модули декомпозировать на связные подпакеты (`<= 450–500` строк на файл); открытые задачи вести в [backlog/](backlog/README.md).
5. **Временные файлы хоста (`tmp/` и `ops/scratch.py`):**
   - Выполнять команды из корня проекта. Для временных файлов на хосте использовать **только локальный `tmp/`** (не писать в общий `/tmp`). Разовые команды запускать через `python3 -B ops/scratch.py run КОМАНДА АРГУМЕНТЫ`; для группы команд передать обёртке `bash -c` и использовать выделенный `$TMPDIR`. Дочерние процессы завершать до выхода. Скрипты сборки и стендов подключают обёртку сами.
   - В Python использовать `with Scratch() as folder:` из `ops.scratch`. Для атомарной публикации рядом с результатом допустим локальный временный файл с гарантированной уборкой. Исключать временные данные из Git и Docker; сохранять только нужные результаты и различать их с временными файлами.
   - В начале и конце работы выполнять `python3 -B ops/scratch.py status`. После прерывания убрать оставшиеся каталоги через `python3 -B ops/scratch.py clean` и повторить проверку. Не удалять активные, неизвестные и чужие файлы, общие кэши или рабочие тома. Сообщать о неустранённых остатках. Карта команд: [docs/reference/commands.md](docs/reference/commands.md).
6. **Проверки и скиллы (`.agents/skills/`):**
   - Быстрые офлайн-проверки после правок: `python3 -B -m tests.check_repo`, `python3 -B -m unittest tests.unit.test_package_boundary`, точечные `unittest` / `cargo fmt --all --check` / `cargo clippy --locked --offline -p <crate> --all-targets -- -D warnings` / `cargo test --locked --offline -p <crate>`; полный офлайн-прогон — `./tests/verify.sh`.
   - Скиллы подключать по задаче: `unidock-core-dev` (Rust/PG19/адаптеры ядра), `unidock-extension-dev` (модули `D12` в `extensions/`), `unidock-reviewer` (read-only ревью).
