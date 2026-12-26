# unidock Desktop Client (`apps/client`)

Независимый desktop GUI-клиент для сверки эталонов и управления `unidock` на базе Rust + [`DEEIX-AI/cpui`](https://github.com/DEEIX-AI/cpui) (`v0.4.3`, rev `1ae45c625a4f63c00e7c4814a406711393dda7bc`).

## Архитектурные границы

- **Отдельный изолированный Cargo-workspace** (`[workspace]` в `apps/client/Cargo.toml`, собственный `apps/client/Cargo.lock`). Не включён в корневой `Cargo.toml`, поэтому сборка ядра `unidock` и `./tests/verify.sh` не тянут GUI-зависимости.
- Взаимодействует с ядром **только** через нейтральные API `/v1/review/*` и `/v1/control/*` по loopback HTTP (`127.0.0.1` / `localhost` / `[::1]`) или Unix-сокету.
- Прямой доступ к PostgreSQL 19, импорт `extensions/`, доменный хардкод и автоматический перевод в `gold_verified` без явного `reviewer` запрещены.

## Структура модулей

- `src/api/` — чистый stdlib HTTP/1.1 клиент (loopback TCP и Unix-сокет, вкл. скачивание оригинала `GET /v1/review/documents/{id}/original`) и типизированные serde-модели по схемам `schemas/host/v1/review-api.json` и `schemas/host/v1/control-api.json`.
- `src/original_opener.rs` — безопасное сохранение скачанного оригинала строго в локальный `tmp/` проекта (отказ от `/tmp` и `/var/tmp`, режим `0600`) и запуск системного просмотрщика Linux (`xdg-open`).
- `src/state/` — состояние приложения (`mod.rs`), обработка событий рабочего потока (`events.rs`), математика панорамирования/зума/hit-testing для `bbox`-оверлеев (`viewport.rs`) и фоновый рабочий поток (`worker.rs`), чтобы запросы и декодирование PNG не блокировали UI.
- `src/views/` — русскоязычные экраны (с автоматическим подбором системных шрифтов кириллицы через `cyrillic_font_set()`):
  - **«Сверка эталонов»** (открыта по умолчанию) — верхний прогресс-бар `Эталоны gold: X / N (PDF: Y / M)`, поле имени ревьюера, быстрые чипы-фильтры (`Все`, `PDF`, `Ждут проверки (silver)`, `Эталоны (gold)`, `Спорные (disputed)`), поиск и бейджи статуса/аудита; по центру — рендер страницы (`150/200/300 DPI`), зум/панорамирование, кликабельные `bbox`-рамки, карточка метаданных для офисных форматов и кнопка **«Открыть оригинал»** (для любого формата); справа — сводка последнего аудита, переключатель **«Читаемый вид»** (блоки и прокручиваемые таблицы с `rowspan`/`colspan`, бейджами `0`/`""`/`absent`/`gap`/`hidden`) / **«Редактирование»** (инлайн-правка и «Сохранить правку») и закреплённая снизу панель решения (**«Утвердить эталон (gold_verified)»**, **«Отметить спорным (disputed)»**, **«Вернуть в silver»**, **«Следующий непроверенный →»**);
  - **«Провайдеры»** — просмотр и переключение профилей `tools-config/2` и флагов управления (fail-closed);
  - **«Бенчмарки»** — матрица `local_ocr × agent_profile` и запуск `dry-run`;
  - **«Аудит корпуса»** — сводка аудита корпуса (`corpus-synthesis-audit.json`) с быстрым переходом к документу;
  - **«Обучение»** — статус `gold_verified`, изоляция когорт по `family_id` и пороги Readiness Gate для `MultiTaskCellCriticV2` / `PP-OCRv6 LoRA` (`tesseract-best` — фиксированный фолбэк);
  - `hotkeys.rs` — горячие клавиши (`Alt+↑/↓` документ, `PageUp/PageDown` страница, `Ctrl+=/Ctrl+-/Ctrl+0` масштаб, `B` вкл/выкл `bbox`).

## Команды

Однокомандный запуск на Linux (рекомендуемый способ — поднимает API на loopback, хранит временные файлы в локальном `tmp/`, запускает release-клиент и корректно останавливает сервер при закрытии окна):

```bash
./ops/studio.sh --reviewer <your-name>
./ops/studio.sh --check
```

Сборка и проверки клиента (внутри `apps/client`):

```bash
cd apps/client
cargo fmt --check
cargo clippy --all-targets -- -D warnings
cargo test
cargo build --release
```

Ручной запуск backend API и клиента (по TCP loopback или Unix-сокету):

```bash
python3 -B -m adapters.host.review --port 8765
cd apps/client && cargo run -- --api http://127.0.0.1:8765 --reviewer <your-name>
cd apps/client && cargo run -- --socket /path/to/review.sock --reviewer <your-name>
```
