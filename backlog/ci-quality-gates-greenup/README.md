# Доведение строгих CI-ворот до 100% зелёного статуса (`ci-quality-gates-greenup`)

- **Позиция:** Задача 23 (Сопутствующий инженерный трек)
- **Зависит от:** PR #2 (введены строгие ворота `python-quality`, `rust-client`, `shell-and-containers`, fail-closed `supply-chain`)
- **Разблокирует:** полностью зелёный `ci-ok` в GitHub Actions без ослабления проверок
- **Связанная документация:** [Карта команд](../../docs/reference/commands.md) · [Стандарт структуры](../../docs/architecture/repo-standard.md)

## Цель

Довести до 100% зелёного статуса оставшиеся строгие CI-ворота, намеренно включённые в PR #2 без soft-warning обходов (`UNIDOCK_RUFF_ENFORCED` и `UNIDOCK_DENY_ENFORCED` удалены).

## Контекст

После исправления регрессий PR #2 (`PIL` lazy import, `test_learning_contour`, `test_rust_python_parity`, `test_domain_modules_v2`, `cargo-machete`, `shellcheck`) в GitHub Actions остаются 4 внешних/легаси гейта:

1. `python-quality`: расширенные правила `ruff` (`B/S/I/UP/SIM`), `ruff format --check` и `mypy` по легаси-файлам, не затронутым в PR #2.
2. `supply-chain` (`pip-audit`): известные CVE в старых пинах `tests/requirements.txt` и `engines/learning/requirements-contour-a.txt` (`Pillow`, `cryptography`, `requests`, `setuptools`, `urllib3`).
3. `supply-chain` / `rust-client`: транзитивная уязвимость `RUSTSEC-2026-0724` в `apps/client` (`zbus 5.19.0`, притянута через `cpui → accesskit_unix`).
4. `shell-and-containers`: предупреждения `hadolint` (`DL3008` — неподписанные версии `apt-get`) в GPU Dockerfiles (`engines/*/Dockerfile*`).

## Критерии приёмки

- Ни одна проверка CI не ослаблена и не переведена в soft-warning режим.
- Все пины зависимостей обновлены воспроизводимо (с пересчётом `engines/learning/SHA256SUMS` и локальной проверкой `./tests/verify.sh`).
- `ci-ok` в GitHub Actions зелёный на `main`.

## Чеклист

- [ ] Провести green-up `python-quality` (`ruff check .`, `ruff format --check .`, `mypy adapters ops tools extensions`) по легаси-файлам.
- [ ] Закрыть `pip-audit` CVEs в `tests/requirements.txt` и `engines/learning/requirements-contour-a.txt` (`Pillow`, `cryptography`, `requests`, `setuptools`, `urllib3`) с обновлением `engines/learning/SHA256SUMS`.
- [ ] Разрешить транзитивную уязвимость `RUSTSEC-2026-0724` (`zbus 5.19.0` через `cpui -> accesskit_unix`) в `apps/client` (обновление `cpui`/стека или задокументированное решение владельца).
- [ ] Устранить предупреждения `hadolint` (`DL3008`) в GPU Dockerfiles (`engines/*/Dockerfile*`) и подтвердить полностью зелёный `ci-ok` в GitHub Actions.
