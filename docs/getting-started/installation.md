# Автономная установка unidock

[Документация](../README.md) · [Быстрый запуск](../../README.md) · [Compose](../../deploy/compose.yaml) · [Мост хоста](../../deploy/host.yaml) · [API хоста](../integration/host-api.md) · [Схемы и миграции](../reference/schemas.md) · [Карта команд](../reference/commands.md)

## Сборка и запуск

На Linux x86-64 с зависимостями из [README](../../README.md) выполните из корня проекта

```bash
./ops/build.sh
docker compose -f deploy/compose.yaml up -d --wait
docker compose -f deploy/compose.yaml exec -T app /unidock settings
docker compose -f deploy/compose.yaml exec -T app /unidock ready
```

По умолчанию проект называется `unidock-local`. Для встроенной установки задайте собственное имя проекта через `-p` и то же имя в `FS_PROJECT` у отправителя. Не используйте имя старой установки для пробы новой сборки. Остановка через `stop` сохраняет тома. Старый проект `unidock` исключён из запуска.

[Сборка](../../ops/build.sh) по умолчанию формирует `unidock/application:current` и `unidock/database:current`. Для отдельной пары задайте `FS_IMAGE_TAG` до сборки и сохраните его на время запуска. Тег изменяемый. Перед пересборкой сохраняйте пару образов, ID, Compose и конфигурацию, если нужен откат. Для поставки без реестра используйте `docker image save` и `docker image load`, после загрузки сверьте ID обоих образов. На целевой машине достаточно Docker и Compose. Для сценариев ops нужен Python 3.11+. Выбор сохранённой пары для отдельного опыта выполняется через `FS_IMAGE_TAG`. Установка не скачивает образы.

Сервисы работают с отключённой сетью. База и сокет PostgreSQL приватны. Отдельные тома хранят оригиналы, данные БД, журнал и состояние источника прав. Внешнему клиенту доступен только том IPC и его собственный каталог входов. Веса OCR и тренировочные наборы в образы не включены.

## Настройки оператора

Готовый шаблон всех переменных окружения для подключения внешнего хоста находится в [deploy/host.env.example](../../deploy/host.env.example). Задайте `FS_RUNTIME` перед созданием контейнеров. Команда `settings` показывает параметры процесса с учётом умолчаний. Неизвестные ключи, дублирующиеся поля и выход за границы вызывают отказ. Пример для новой установки

```bash
export FS_RUNTIME='{"host_capacity_bytes":268435456,"reader_attempts":2,"postgres":{"statement_ms":8000,"lock_ms":2000}}'
docker compose -f deploy/compose.yaml up -d --wait
```

| Поле | По умолчанию | Условия |
|---|---|---|
| local_capacity_bytes, host_capacity_bytes | по 16 МиБ при создании | Положительное целое i64. Если пропущено или null, сохраняется установленная квота |
| reader_attempts | 3 | 1–5 |
| queue_poll_ms | 1000 | 25–10000 мс |
| error_backoff_ms | 250 | 25–10000 мс |
| postgres.statement_ms | 5000 | 2–60000 мс |
| postgres.lock_ms | 3000 | От 1 мс до statement_ms исключительно |
| synthesis.cascade_scheme | `"cpu-only"` | `"cpu-only"` \| `"cpu-hybrid-agent"` \| `"gpu-hybrid"` (несовместимые с включёнными движками значения отклоняются) |
| synthesis.pdf_ocr_enabled | `false` | Включать только после приёмки D15 |
| synthesis.deepseek_ocr_enabled | `false` | Запрещён при наличии `"deepseek_ocr_2"` в `disabled_engines` |
| synthesis.disabled_engines | `["deepseek_ocr_2"]` | Идентификаторы жёстко отключённых движков |
| synthesis.ocr_dpi / ocr_max_pages | `300` / `300` | `150..600` DPI / `0..2000` страниц |
| synthesis.max_input_bytes | `MAX` (12 МиБ, 12 582 912 Б) | `1024..MAX` (только сужение лимита) |

Для встраивания в родительский Compose-проект используйте overlay [deploy/embed.yaml](../../deploy/embed.yaml) либо автономный prefixed-профиль [deploy/embed-standalone.yaml](../../deploy/embed-standalone.yaml) (без конфликта имени сервиса `app`) совместно с переменными `FS_POLICY_MODE` (`strict_allowlist` | `host_direct_and_allowlist` | `host_validated_origins`), `FS_ALLOWED_ACLS` (алфавит `^[A-Za-z0-9_-]{1,160}$`, без `:`), `FS_TOOLS_CONFIG_HOST_PATH` и `FS_DISABLED_TOOLS`. Для не-Python хостов предусмотрен read-only sidecar-образ [deploy/Dockerfile.bridge](../../deploy/Dockerfile.bridge) (профиль `bridge`).

Эти настройки не дают права на документ, отправку агенту и обучение. Смена квоты не увеличивает защитные лимиты чтения файла. Для изменения существующих квот остановите входящие поставки и сохраните копию. С теми же привязками и новым `FS_RUNTIME` выполните

```bash
docker compose -f deploy/compose.yaml stop app
docker compose -f deploy/compose.yaml up -d --wait db policy
docker compose -f deploy/compose.yaml run --rm --no-deps init register
docker compose -f deploy/compose.yaml up -d --wait
docker compose -f deploy/compose.yaml exec -T app /unidock storage
```

При ошибке регистрации остановитесь. Обе квоты меняются одной транзакцией под блокировкой писателя. При значении меньше уже выделенного обе сохраняются. Верните прежнюю конфигурацию перед возобновлением.

Если `register` блокирует незавершённый снимок старого ридера, дайте прежнему ридеру завершить сборку. Для окончательной остановки конкретной сборки используйте `/unidock abort-snapshot <snap> [reason]` с правами координатора. Код причины содержит от 1 до 160 латинских букв, цифр, дефисов или подчёркиваний. По умолчанию используется `operator_abort`. Ответ `{"aborted":true}` означает, что снимок перешёл из `building` в `failed`, незавершённые задания закрыты, причина записана в `lib_audit`. Повторный вызов, неизвестный идентификатор и уже запечатанный снимок дают `{"aborted":false}`. Блоки сохраняются, автоматического повтора этой сборки нет.

Команда `storage` для оператора возвращает `storage/1`. В `pools` видны квоты, выделенные и свободные байты, в `originals` количество и размер удерживаемых копий. В `layers` блоки всех слепков, включая исторические и незавершённые, сгруппированы по формату, слою и кодеку. `raw_bytes` и `stored_bytes` описывают полезную нагрузку. В `relations` отдельно показаны таблицы с TOAST и индексы для блоков, адресов и поиска. Показатели пересекаются, складывать их нельзя. Пулы не ограничивают WAL, индексы и весь диск БД. Команда обходит данные, для частой проверки доступности используйте `live`.

## Подключение хоста

До первой установки задайте разные идентификаторы `FS_LOCAL` и `FS_HOST` в формате `uid:gid:source`. Умолчания — `11001:33:local` и `11002:33:host`. При замене синхронизируйте `FS_CLIENT_USER` и `FS_SENDER_USER`. Проверяются учётные данные Unix-сокета. Демонстрационный сервис policy принимает от оператора JSON-массив `FS_ALLOWED_PATHS`. По умолчанию разрешённых путей хоста нет. Пример для изолированного теста с [учебной описью](../../deploy/demo-paths.json)

```bash
export FS_ALLOWED_PATHS="$(cat deploy/demo-paths.json)"
export FS_INPUT=/absolute/path/to/inputs
docker compose -f deploy/compose.yaml up -d --wait
docker compose -f deploy/host.yaml run --rm --no-deps sender send /input/book.xlsx @/input/host.json
docker compose -f deploy/host.yaml run --rm --no-deps sender status /input/book.xlsx @/input/host.json
```

Перед отправкой хост сохраняет у себя `host.json` по [схеме](../../schemas/host/v1/host-ingest.json) и [D18](../integration/host-api.md#передача-d18-и-wire-v1). Указываются ключ поставки, внешняя версия, точный путь вхождения, ACL, размер и SHA-256 файла. Пример составления и потери ответа есть в [проверке](../../tests/verify/verify_docker.py). Сохраняйте файл до сверки квитанции. После потери ответа сначала запросите статус по прежней команде. Сохранённой команды достаточно и после удаления входного файла. Короткий ключ разрешён только прямому клиенту. Для атомарного отзыва с автоматической реконсиляцией барьера выполните `/unidock revoke host/document/17/51` (или `revoke-atomic`) в контейнере `app` — остальные документы остаются доступными без перехода в `Error::Journal`. Двухшаговый вызов `/unidock revoke ...` в контейнере `policy` + `/unidock reconcile` в `app` сохранён для совместимости.

Хост читает [страницы и адреса через host.read](../integration/host-api.md) по принятой квитанции. Для проверки снаружи контейнера оператор может передать полный JSON запроса в `docker compose -f deploy/host.yaml run --rm -T --no-deps sender host-read <request.json>`. Клиент внутри контейнера обращается только к Unix-сокету. Не передавайте хосту Docker-сокет, доступ к SQL, томам установки или ключи политики.

Поиск и инспекцию выполняет доверенный оператор через app. Команда `snapshot REV` показывает состояние, для получения адреса укажите также ячейку и часть, например `snapshot REV F3 sheet1`.

## Обновление, резервная копия и проверка

[Установщик](../../crates/pg/build.rs) собирает единый план для тестов и Docker. Новая миграция добавляется следующим файлом `NNN_name.sql` в [каталог](../../migrations/pg19) без внешней транзакции и команд psql. После проверки допишите строку SHA-256 в конец SHA256SUMS. Существующие байты неизменны. Создание БД и ролей выполняется отдельно. Прежде чем открыть сокет, установщик под блокировкой сверяет историю с началом каталога и применяет недостающие шаги, права и записи истории одной транзакцией. Приложение проверяет историю без прав владельца схемы.

Для холодной копии остановите внешних отправителей. По умолчанию `ops.volumes save` формирует **манифест v2** (`version: 2`) и вместе с четырьмя томами и описью SHA-256 (`witness` + `witness_sha256`) экспортирует архивы обоих Docker-образов в `<backup>/images/*.tar` с точными `image_id`, размерами и контрольными суммами (`docker save`). При необходимости сохранить старый формат без архивов образов (манифест v1) передайте `--no-images`. При использовании нестандартного `FS_IMAGE_TAG` передавайте тот же `FS_IMAGE_TAG` и при `restore`. Храните копию как оригиналы. Используйте доверенную копию и свободное имя проекта. Если локальный тег уже указывает на другой образ, восстановление остановится до загрузки архивов. На время восстановления исключите параллельное изменение тегов.

Перед выдачей доступа на чистом узле получите актуальный файл свидетеля независимо от копии и укажите путь к нему в `FS_WITNESS_FILE`. Свидетель из самого манифеста позволяет проверить целостность копии, но не выявляет последующие отзывы. Без актуального свидетеля проводите только изолированное учение.

```bash
backup="$HOME/unidock-copy-$(date +%Y%m%d-%H%M%S)"
python3 -B -m ops.volumes save unidock-local "$backup"
python3 -B -m ops.volumes restore unidock-check "$backup"
# Восстановление на чистом узле (без живого исходного проекта и локальных образов):
# 1) проверяются безопасные пути в images/, отсутствие симлинков, размеры и SHA-256 архивов образов и томов;
# 2) отсутствующие образы загружаются через docker load -i, после чего сверяется точный image_id;
# 3) проверяются witness/denials и запускается verify-store / ready.
python3 -B -m ops.volumes restore unidock-cold "$backup" --standalone --witness-file "${FS_WITNESS_FILE:?}"
docker compose -p unidock-cold -f deploy/compose.yaml exec -T app /unidock verify-store
docker compose -p unidock-cold -f deploy/compose.yaml stop
```

Чтение архивных копий v1 (без `version` или с `version: 1` и без `image_archives`) сохраняется для обратной совместимости и требует точного совпадения `image_id` уже установленных локальных образов. Для регулярного DR-учения на отдельном проекте используйте `python3 -B -m ops.dr_check --cold-restore "$backup" --witness-file "${FS_WITNESS_FILE:?}"` — фиксируйте результат проверки `checksum_failures == 0`, `amcheck_ok == true`, `verify_store_ok == true` и отказ при устаревшем свидетельстве.

Репетируйте обновление на копии. С новой парой образов выполните порядок остановки и регистрации из раздела настроек, сверьте старые адреса, запреты и индекс. При откате восстановите отдельную копию до обновления на прежней паре образов. До выдачи сверяйте журналы, дельту операций и актуальные запреты. Обратных SQL-миграций нет. Локальная проверка без `--standalone` требует доступного источника.

`./tests/verify-database.sh` проверяет установку и очередь. `python3 -Bu -m tests.verify.verify_docker` использует одноразовые проекты. Для дополнительной проверки перехода задайте `FS_UPGRADE_FROM` с тегом заранее сохранённой пары образов. Старые образы для обычного прогона не требуются.

## Локальная среда ML/TSR (CPU) и диагностика (`ops.doctor`)

Для точного глобального решателя таблиц (`highspy` MILP), инференса ONNX/OpenVINO (`onnxruntime`, `openvino`, `rapidocr-onnxruntime`) и обучения Контура A CPU (`torch==2.6.0+cpu`, `lightgbm`, `augraphy`, `albumentations`, `numpy`, `scipy`, `jsonschema`) подготовьте изолированное окружение в `target/learning/env` (вне Git, без ~2.5 ГБ CUDA-колёс):

```bash
./engines/learning/setup_cpu_env.sh
python3 -B -m ops.doctor
python3 -B -m tools.learning check-env
```

Скрипт использует `uv` (при наличии) или `python3 -m venv`, временные файлы направляет строго в локальный `tmp/` через `ops/scratch.py`, и закрепляет 47 пакетов из `engines/learning/requirements-cpu.txt` (офлайн-режим работы ядра после установки сохраняется). `ops.doctor` выполняет read-only проверку тулчейна, воркеров, Tesseract, всех пинов и live-проб `highspy`/`onnxruntime`/`openvino`/`torch`, а также `deploy/tools.example.json` (fail-closed) и чистоты `tmp/` (для машинного формата добавьте `--json`, для строгих предупреждений — `--strict`).
