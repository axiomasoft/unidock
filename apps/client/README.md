# unidock Desktop Client (`apps/client`)

Независимый desktop GUI-клиент для сверки эталонов и управления `unidock` на базе Rust + [`DEEIX-AI/cpui`](https://github.com/DEEIX-AI/cpui) (`v0.4.3`, rev `1ae45c625a4f63c00e7c4814a406711393dda7bc`).

## Архитектурные границы

- **Отдельный изолированный Cargo-workspace** (`[workspace]` в `apps/client/Cargo.toml`, собственный `apps/client/Cargo.lock`). Не включён в корневой `Cargo.toml`, поэтому сборка ядра `unidock` и `./tests/verify.sh` не тянут GUI-зависимости.
- Взаимодействует с ядром **только** через нейтральные API `/v1/review/*` и `/v1/control/*` по loopback HTTP (`127.0.0.1` / `localhost` / `[::1]`) или Unix-сокету.
- Прямой доступ к PostgreSQL 19, импорт `extensions/`, доменный хардкод и автоматический перевод в `gold_verified` без явного `reviewer` запрещены.

## Структура модулей

- `src/api/` — чистый stdlib HTTP/1.1 клиент (loopback TCP и Unix-сокет) и типизированные serde-модели по схемам `schemas/host/v1/review-api.json` и `schemas/host/v1/control-api.json`.
- `src/state/` — состояние приложения, математика панорамирования/зума/hit-testing для `bbox`-оверлеев (`viewport.rs`) и фоновый рабочий поток (`worker.rs`), чтобы запросы и декодирование PNG не блокировали UI.
- `src/views/` — экраны:
  - `Review` — список документов с фильтрами (`silver` / `gold_verified` / `disputed`, формат, поиск), Side-by-Side просмотр (PNG + pan/zoom + кликабельные `bbox`-оверлеи слева, блоки, таблицы с `rowspan`/`colspan`, бейджи `0`/`""`/`absent`/`gap`/`hidden`, редактор правок и кнопки `Approve` / `Dispute` с явным `reviewer` справа);
  - `Providers` — просмотр и переключение профилей `tools-config/2` и флагов управления (fail-closed);
  - `Benchmarks` — матрица `local_ocr × agent_profile` и запуск `dry-run`;
  - `Audit` — сводка аудита корпуса (`corpus-synthesis-audit.json`) с быстрым переходом к документу;
  - `Training` — статус `gold_verified`, изоляция когорт по `family_id` и пороги Readiness Gate для `MultiTaskCellCriticV2` / `PP-OCRv6 LoRA` (`tesseract-best` — фиксированный фолбэк).

## Команды

Запуск backend API (в корне репозитория):

```bash
python3 -B -m adapters.host.review --port 8765
```

Сборка, проверки и запуск клиента:

```bash
cd apps/client
cargo fmt --check
cargo clippy --all-targets -- -D warnings
cargo test
cargo run -- --api http://127.0.0.1:8765 --reviewer <your-name>
```

Подключение через Unix-сокет:

```bash
cd apps/client
cargo run -- --socket /path/to/review.sock --reviewer <your-name>
```
