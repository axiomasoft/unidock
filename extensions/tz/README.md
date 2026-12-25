# `extensions/tz` — автономный предметный модуль технических заданий (`D12`)

Отделённый от ядра `fasynthes` пакет для извлечения оборудования и нормализованных технических параметров поверх наблюдений PostgreSQL 19 (`fs.srch_observation_number`). Не содержит импортов `re` и предметных регулярных выражений в коде.

## Структура пакета

На первом уровне оставлен только стандартный контракт модуля `D12`: `README.md`, `__init__.py`, `schema.json`, `model.json` и `seed.sql`. Логика разнесена в подпакет `engine/`:

- **`schema.json`** — выходной контракт `urn:fasynthes:ext:tz:1`.
- **`model.json`** — внешний версионируемый файл словарей оборудования, отображений единиц измерения и указателя `weights_dir` на собственные дообучаемые веса ИИ/Tesseract модуля.
- **`seed.sql`** — идемпотентная регистрация в `lib_handler` и `pol_extension_registration` (`narrowing_only = true`).
- **`engine/`** — `extractor.py` (`TechnicalSpecExtension`) и `parameters.py` (извлечение параметров из `NumericObservation` и токен-атрибутов без регулярных выражений).
