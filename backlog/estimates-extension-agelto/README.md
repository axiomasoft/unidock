# Развитие модуля смет `extensions/estimates/` по схемам Agelto

## Цель

Изучить реальную реализацию смет в репозитории Agelto (схемы БД, первичные условия, реальные структуры данных и правила) и довести независимый модуль `extensions/estimates/` до рабочего контракта без хардкода регексов в ядре `fasynthes`.

## Контекст

Сейчас в `extensions/estimates/` выделен каркас модуля (`schema.json`, `model.json`, `seed.sql`, подпакеты `engine/`, `normalization/`, `verification/`, `training/`), а временный регрессионный стенд сметных правил по-прежнему лежит в `benchmarks/ocr/estimates.py`. По [архитектуре предметных модулей](../../docs/architecture/domain-modules.md) (`D12`) предметная логика и схемы должны оставаться строго внутри `extensions/estimates/` поверх нормализованных наблюдений БД.

## Критерии приёмки

- `extensions/estimates/schema.json` согласован с реальными доменными сущностями смет (паспорт, разделы, позиции, ресурсы, итоги, несколько смет в одном документе, явные пропуски и статусы `absent`/`empty`/`0`).
- Поддерживается склейка разорванных и перепутанных страниц на документах 500+ страниц с сохранением ссылок `address/1`.
- Модель и веса модуля хранятся и дообучаются отдельно от OCR-весов ядра.
- Временные правила из `benchmarks/ocr/estimates.py` выведены либо сведены к вызову `extensions/estimates/`.

## Чеклист

- [ ] Изучить схемы БД, правила нормализации и краевые случаи смет в Agelto (без копирования зависимостей в ядро `fasynthes`).
- [ ] Актуализировать `extensions/estimates/schema.json`, `model.json` и `seed.sql`.
- [ ] Доработать `extensions/estimates/{engine,normalization,verification,training}/` с проверками `Decimal` и ссылками `address/1`.
- [ ] Проверить отсутствие утечек предметных правил в ядро (`python3 -B -m unittest tests.unit.test_package_boundary`).
- [ ] Вывести временный сметный стенд из `benchmarks/ocr/estimates.py` или перевести его на контракт `extensions/estimates/`.
