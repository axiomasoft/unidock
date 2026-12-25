# `extensions/tz` — автономный предметный модуль технических заданий (`D12`)

Отделённый от ядра `unidock` пакет для извлечения оборудования и нормализованных технических параметров поверх наблюдений PostgreSQL 19 (`fs.srch_observation_number`). Не содержит импортов `re` и предметных регулярных выражений в коде.

## Структура пакета

На первом уровне оставлен стандартный контракт модуля `D12` (`README.md`, `__init__.py`, `schema.json`, `model.json`, `seed.sql`) и два декларативных JSON-ресурса без кода (`lexicon.json`, `lexer_fsm.json`). Логика разнесена в подпакет `engine/`:

- **`schema.json`** — выходной контракт `urn:unidock:ext:tz:1`.
- **`model.json`** — внешний версионируемый файл словарей оборудования, отображений единиц измерения и указателя `weights_dir` на собственные дообучаемые веса модуля.
- **`lexicon.json`** / **`lexer_fsm.json`** — версионируемые таблицы лексикона и переходов Unicode-DFA для безрегулярного разбора.
- **`seed.sql`** — идемпотентная регистрация в `lib_handler` и `pol_extension_registration` (`narrowing_only = true`).
- **`engine/`** — `extractor.py` (`TechnicalSpecExtension`, `DomainModule v2` PROV-DM/coverage), `parameters.py` (извлечение параметров из `NumericObservation` и токен-атрибутов), `aho_dfa.py` (`AhoCorasickMatcher` + `UnicodeTableDfa`) и `gliner_grounded.py` (`Gliner2Extractor`, `GroundedVerifier`, `classify_gost_stamp`) — строго без `re`.
