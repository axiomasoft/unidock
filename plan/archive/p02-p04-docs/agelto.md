# Архив · Карта интеграции с Agelto

> Исторический материал. Прежние поручения и варианты заменены [действующими решениями](../DECISIONS.md). Текущий этап указан в [плане](../plan/README.md).

[Бриф](../README.md) · [Предлагаемая структура](architecture.md) · [Проверенные результаты](evidence.md)

## Точка отсчёта

Первый потребитель — [axiomasoft/agelto](https://github.com/axiomasoft/agelto). Карта составлена по локальной ветке `main` на 23.12.2026. Часть изменений не отправлена в GitHub. Все пути ниже относительны корню Agelto соответствующей версии. Не считать, что установленный образ, рабочая БД и удалённый репозиторий содержат эту реализацию.

| Версия | Зачем посмотреть |
|---|---|
| `ab92307e018615e031ec2dfd7edf89e14e49425e` | Начало текущего цикла проверки надёжности |
| `d94c82de8aa6bfe6aadc756cda506a8004062c9e` | Блоки XLSX, корпус, результаты по областям и повтор после дампа |
| `da00f01a04b3d5df06bfc48278404f8bc7863fa7` | Возобновление записи, защита частичного PDF, независимая публикация |
| `c53d184c42328c2a0548008759ef99ba872770f5` | Закрытые представления, доступ через архив, поиск значения по действующей версии |

В Agelto перед изучением рабочего окружения прочитать `AGENTS.md`, `.agents/guidelines.md`, `docs/dev/runbooks/live-development.md`, `backlog/p0-eis-handoff.md` и `backlog/p0-document-session.md`. Открытые вопросы находятся в `backlog/p0-universal-document-pipeline.md` и `backlog/p0-universal-document-corpus.md`. Проектирование fasynthes не закрывает эти задачи автоматически.

## Путь файла

В Agelto этап listing обнаруживает закупку. Detail получает карточку, статусы и ссылки. Documents получает файл, готовит представление, определяет области, извлекает данные и публикует результаты. Для fasynthes точка входа — переданный поток, уже сохранённая версия или поручение получить файл. Правила обхода ЕИС и выбор закупок остаются у Agelto.

В таблице под «сервисами» имеется в виду `app/Services/Procurement/`, под «репозиториями» — `app/Repositories/Procurement/`. Имена классов служат ориентирами для чтения кода. Решение о переносе каждого класса предстоит принять отдельно.

| Область | Что уже есть в Agelto | Что проверить для fasynthes |
|---|---|---|
| Семейство пакетов | `docker/scripts/vendor_manifest.py`, корневой `composer.json`, `app/Providers/BrowseHubServiceProvider.php`, `ProxymaServiceProvider.php` | Сравнить независимое ядро, мосты и адаптеры хоста. Определить способ выпуска и совместимость версий. Не подключать зависимость на стадии брифа |
| Получение | Сервисы `BrowseHub/AgeltoBrowseHubTasks`, `AgeltoBlobArtifactStorage`, `Proxyma/Caller/CallerOutbound` и действующие ограничения исходящих запросов | Принять уже скачанный объект без второго HTTP-запроса. Для новых публичных источников предусмотреть обычный HTTP. В Agelto соблюдать заданный транспорт, паузы и разрешённые адреса |
| Оригинал и версия | Сервис `Document/BlobStore`, репозитории `Document/DocumentVersionRepository`, `Document/Storage/ArchiveInventory`, `Document/Storage/SourceVisibility`, объекты Silo | Разделить физические байты и права владельца. Зафиксировать соответствие версии, контрольной суммы и пути внутри архива. Уточнить, кто владеет оригиналом и резервной копией |
| Оркестрация | Process Core, рабочие задания, контрольные точки и квитанции. Сервисы `Document/PrepareHandler`, `Prepare/Dispatcher/PrepareStageDispatcher` | Согласовать аренду работы, остановку и повтор. Выбрать одного владельца каждого перехода. Не дублировать диспетчер Agelto внутри пакета |
| Чтение | `Prepare/Dispatcher/SpreadsheetPrepareStrategy`, `PdfPrepareStrategy`, `Prepare/Tools/TextGridRenderer`, `PageBatchOcr`, `PdfPageTextReader`, `PdfPageGeometry`, `OfficeObjects`, `Prepare/DocxStructure` | Сохранить привязку к физическим координатам, геометрию, признаки пропусков и качество. Разделить текстовую и визуальную обработку |
| Слепок | Сервисы `Intelligence/Ir/DocumentIrBuilder`, `DocumentIrEnvelope`, `DocumentIrPublisher`, `DocumentIrStore`, `DocumentIrProof`, `CurrentDocumentIr`. Репозиторий `Intelligence/Ir/IrReceiptRepository` | Проверить чтение `document-ir/1` и `ir-builder/1.4`, соответствие SHA, редакции, версии правил и квитанции. Спроектировать адаптер чтения прежних слепков |
| Большие книги | `intel_workbook_staging`, `intel_workbook_blocks`, `prc_workbook_cursors`, `prc_workbook_formula_checks`, `prc_workbook_amount_checks` | Отдельно доказать сохранность и независимое чтение блоков. Общие границы блока и адреса принадлежат синтезу, правила проверки смет принадлежат потребителю |
| Неполные данные | `Prepare/PartialPdfReview`, `Document/Storage/PartialPdfCheckpoint`, `intel_private_preparations`, `intel_document_ir` | Запретить автоматическую передачу закрытого слоя модели и поиску. Неполная партия не разрешает удаление оригинала. Сохранить возможность выборочной повторной обработки |
| Анализ | `Intelligence/Regions/RegionPlanner`, план `regions/4`, `prc_analysis_regions`, `prc_region_runs`, `Intelligence/Ir/Replay/RegionReplayPublication` | Один слепок обслуживает много потребителей. Области могут пересекаться. В каждой ветке хранить версии правил, входы, ошибки, адреса и прогресс |
| ИИ | Сервисы `ControLlm/AgentHub/AgeltoAgentHubClient`, `Extraction/Provider/AgentHubAsyncGeneration`, `Extraction/Provider/Async/AgentHubReceiptRecovery`, `Extraction/Tracks/HybridExcelTrack` | Описать отправку, опрос, восстановление ответа, лимиты и защиту от повторной оплаты. Базовый OpenAI и адаптер AgentHub должны реализовывать совместимые операции |
| Поиск и интерфейс | `Intelligence/Search/IntelFactProjector`, `IntelSearchService`, `Intelligence/Ir/DocumentValueLookup`, `app/Http/Controllers/Procurement/DocumentRegionsController.php`, `LocateDocumentValueController.php`, карточка Filament | Различать совпадение в тексте и подтверждённый факт. Сохранять проверку AzGuard, права на документ, актуальность версии, отзыв и исключение закрытых данных |

## Что остаётся в Agelto

- Назначение закупки, площадка и лоты, дедупликация работ в комплекте, бизнес-паузы, права AzGuard и сроки хранения, допустимые расходы, публикация в карточке и поисковой витрине.
- Сметы и ресурсы в `prc_estimates`, `prc_estimate_items`, `prc_estimate_resources`. Требования в `prc_technical_requirements`, условия проекта договора в `prc_contract_terms`. У каждого факта остаются адрес и происхождение. Условие проекта договора само по себе не доказывает исполнение.
- Предварительные наблюдения в `prc_vor_observations`, `prc_requirement_observations`, `prc_specification_observations`. Не смешивать с принятыми фактами и не учитывать их повторно в итогах.
- Правила сметной обработки по `docs/dev/adr/0011-position-manifest-and-unified-windowing.md`. Обязательны только позиции `exact`, окна до 40 позиций, добор только пропусков. Это ограничение конкретного анализатора, а не универсальный размер страницы API.
- В гибридном пути модель может сопоставить колонки, затем локальный код разбирает строки. При сложной структуре проверяют разбор по фрагментам. Эта логика не должна определять общую модель хранения.

## Переход, который должен спроектировать следующий агент

1. Составить таблицу соответствия идентификаторов Agelto и fasynthes. Включить владельца, версию, SHA оригинала, слепок, план, анализатор и контрольную точку. Уточнить владельца записи и отзыва на каждом шаге.
2. Сравнить варианты подключения существующего хранилища и отдельного импорта. Не переносить действующие данные до доказательства восстановления. Для начальной проверки использовать только разрешённые изолированные копии.
3. Спроектировать параллельное чтение с сопоставлением адресов, полноты, значений, времени и диска. Сначала один читатель без публикации, затем независимые потребители. Предусмотреть откат чтения без потери оригиналов.
4. Определить порядок событий при смене редакции, отзыве из архива, восстановлении старого индекса и сбое между БД. Получатель должен уметь перечитать изменения и исключить дубли. Запретить выдачу по одному SHA без проверки владельца.
5. Сверить локальные средства Agelto — `intel:document:inspect`, `intel:workbook:check`, `intel:replay:from-ir`, `intel:ir:reconcile` и проверку доступа к карточке. Не запускать изменяющие команды в рабочем окружении.

Флаги `intel.ir.enabled`, `intel.ir.private_workbooks`, `intel.ir.region_dispatch` и `INTEL_IR_PRIVATE_PREPARATIONS` описывают экспериментальные возможности Agelto. Установка пакета не должна молча их включать или менять схему рабочих БД.
