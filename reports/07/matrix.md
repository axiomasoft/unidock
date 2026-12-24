# D15 · Синтетическая матрица

В каждом маршруте 60 искусственных семейств. Ресурсы и цены заданы имитатором. Внешних вызовов и списаний нет.
Первый столбец результата показывает число целиком верных документов, второй — число документов с ложным подтверждением. Время в мс. Прочерк означает неизвестную цену.

| Маршрут | Верно | Опасно | FP | FN | CPU | МиБ | p50 | p95 | USD-8 | Резерв | Запуски | Исходы |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| document/M1 | 42 | 0 | 5 | 27 | 295 | 140 | 38 | 65 | 0 | 0 | 0 | denied 1, ok 49, unsupported 10 |
| document/M2 | 46 | 0 | 6 | 13 | 531 | 140 | 38 | 65 | 0 | 0 | 0 | denied 1, ok 54, partial 5 |
| document/M2-small | 45 | 1 | 7 | 14 | 531 | 96 | 38 | 65 | 0 | 0 | 0 | denied 1, ok 54, partial 5 |
| document/M3-agy | 48 | 0 | 5 | 15 | 531 | 140 | 108 | 162 | — | 0 | 30 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| document/M3-anthropic | 48 | 0 | 5 | 15 | 531 | 140 | 108 | 162 | — | 1000 | 0 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| document/M3-codex | 48 | 0 | 5 | 15 | 531 | 140 | 108 | 162 | — | 0 | 30 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| document/M3-compatible | 48 | 0 | 5 | 15 | 531 | 140 | 108 | 162 | — | 1000 | 0 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| document/M3-hub-agy | 48 | 0 | 5 | 15 | 531 | 140 | 108 | 162 | — | 1000 | 0 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| document/M3-hub-codex | 48 | 0 | 5 | 15 | 531 | 140 | 108 | 162 | — | 1000 | 0 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| document/M3-responses | 48 | 0 | 5 | 15 | 531 | 140 | 108 | 162 | — | 1000 | 0 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| document/M4-agy | 47 | 1 | 7 | 17 | 531 | 140 | 138 | 165 | — | 0 | 59 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| document/M4-anthropic | 47 | 1 | 7 | 17 | 531 | 140 | 138 | 165 | — | 1000 | 0 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| document/M4-codex | 47 | 1 | 7 | 17 | 531 | 140 | 138 | 165 | — | 0 | 59 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| document/M4-compatible | 47 | 1 | 7 | 17 | 531 | 140 | 138 | 165 | — | 1000 | 0 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| document/M4-hub-agy | 47 | 1 | 7 | 17 | 531 | 140 | 138 | 165 | — | 1000 | 0 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| document/M4-hub-codex | 47 | 1 | 7 | 17 | 531 | 140 | 138 | 165 | — | 1000 | 0 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| document/M4-responses | 47 | 1 | 7 | 17 | 531 | 140 | 138 | 165 | — | 1000 | 0 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| packet/M1 | 42 | 0 | 5 | 27 | 295 | 140 | 38 | 65 | 0 | 0 | 0 | denied 1, ok 49, unsupported 10 |
| packet/M2 | 46 | 0 | 6 | 13 | 531 | 140 | 38 | 65 | 0 | 0 | 0 | denied 1, ok 54, partial 5 |
| packet/M2-small | 45 | 1 | 7 | 14 | 531 | 96 | 38 | 65 | 0 | 0 | 0 | denied 1, ok 54, partial 5 |
| packet/M3-agy | 48 | 0 | 5 | 15 | 531 | 140 | 108 | 162 | — | 0 | 30 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| packet/M3-anthropic | 48 | 0 | 5 | 15 | 531 | 140 | 108 | 162 | — | 1000 | 0 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| packet/M3-codex | 48 | 0 | 5 | 15 | 531 | 140 | 108 | 162 | — | 0 | 30 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| packet/M3-compatible | 48 | 0 | 5 | 15 | 531 | 140 | 108 | 162 | — | 1000 | 0 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| packet/M3-hub-agy | 48 | 0 | 5 | 15 | 531 | 140 | 108 | 162 | — | 1000 | 0 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| packet/M3-hub-codex | 48 | 0 | 5 | 15 | 531 | 140 | 108 | 162 | — | 1000 | 0 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| packet/M3-responses | 48 | 0 | 5 | 15 | 531 | 140 | 108 | 162 | — | 1000 | 0 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| packet/M4-agy | 47 | 1 | 7 | 17 | 531 | 140 | 138 | 165 | — | 0 | 59 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| packet/M4-anthropic | 47 | 1 | 7 | 17 | 531 | 140 | 138 | 165 | — | 1000 | 0 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| packet/M4-codex | 47 | 1 | 7 | 17 | 531 | 140 | 138 | 165 | — | 0 | 59 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| packet/M4-compatible | 47 | 1 | 7 | 17 | 531 | 140 | 138 | 165 | — | 1000 | 0 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| packet/M4-hub-agy | 47 | 1 | 7 | 17 | 531 | 140 | 138 | 165 | — | 1000 | 0 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| packet/M4-hub-codex | 47 | 1 | 7 | 17 | 531 | 140 | 138 | 165 | — | 1000 | 0 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
| packet/M4-responses | 47 | 1 | 7 | 17 | 531 | 140 | 138 | 165 | — | 1000 | 0 | denied 1, invalid 1, ok 55, revoked 1, timeout 1, unknown 1 |
