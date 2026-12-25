# Бэклог задач unidock

[Документация](../docs/README.md) · [Сводка готовности](../docs/reference/readiness.md) · [Стандарт структуры](../docs/architecture/repo-standard.md)

Каждая задача ведётся в отдельном каталоге `backlog/{slug}/` с обязательным файлом `README.md` (цель, контекст, объём работ, критерии приёмки и чеклист `- [ ]`). Опциональные дополнительные файлы допускаются внутри каталога задачи. После завершения и проверки задача удаляется (история сохраняется в Git).

| Задача | Область | Цель |
|---|---|---|
| [d15-independent-acceptance](d15-independent-acceptance/README.md) | Качество / D15 / E05 | Закрытая 60-семейная выборка, двойная слепая разметка (`α ≥ 0.800`), полные `reference-snapshot/1` и допуск штатного PDF/OCR |
| [gpu-hybrid-qualification](gpu-hybrid-qualification/README.md) | Движки / Провайдеры | Аттестация профиля `gpu-hybrid` (`DeepSeek-OCR-2`/VLM) и живая приёмка `E08`/`E13` для `cpu-hybrid-agent` |
| [e14-physical-deletion-signoff](e14-physical-deletion-signoff/README.md) | Хранение / D13 / E14 | Операционное подписание физического удаления оригиналов, `crypto-shredding` и DR-проверки |
