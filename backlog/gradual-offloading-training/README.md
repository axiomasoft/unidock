# Промышленный контур дообучения (Gradual Offloading)

## Цель

Перевести изолированное обучение двух локальных нейросетей (Tesseract LSTM и лёгкого классификатора уверенности/дефектов Keras → LiteRT) на реальные проверенные исправления (`eligible_amendment`) с измерением снижения доли эскалаций к внешним агентам.

## Контекст

Самодостаточные модули обучения и инференса перенесены в `tools/learning/{features,train,infer,isolate}.py`, а закреплённые CPU-зависимости — в `engines/learning/requirements.txt`. Скрипт подготовки CPU Tesseract перенесён в `engines/tesseract/build.sh`. Контроль утечки когорт и протокол замера реализованы в `tools/learning/offload.py` и `tools/learning/selection.py`.

## Критерии приёмки

- Обучение использует **только** записи с отдельным действующим разрешением `training_permission` и чистой когортой (`development`/`synthetic`), исключая `regression`/`evaluation`/`unknown`.
- Проверка на отложенных семействах подтверждает `wrong_address_tuned == 0`, `accuracy_delta >= 0` и положительное снижение доли эскалаций (`offload_reduction_pp > 0`).
- Подтверждён безопасный откат к предыдущей версии весов из `tools/learning/store.py` после отзыва разрешения.

## Чеклист

- [ ] Подключить `tools/learning/{train,infer,features,isolate}.py` к `tools/learning/registry.py`, `selection.py` и `store.py` единым CLI-запуском (без привязки к синтетическим данным).
- [ ] Добавить проверку воспроизводимости окружения `engines/learning/requirements.txt` и `engines/tesseract/build.sh`.
- [ ] Выполнить обучающий цикл на первом разрешённом наборе проверенных исправлений (вне `holdout` D15).
- [ ] Измерить `measure_cascade_offloading` против базового профиля и проверить откат при отзыве `training_revocation`.
- [ ] Обновить `docs/architecture/cascade-schemes.md` и `docs/reference/readiness.md`.
