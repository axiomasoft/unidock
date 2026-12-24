# Адаптер fasynthes для опыта E05

[Роль на этапе 18 и проверка поворотов](../../docs/ocr-engines.md). Адаптер используется в опытах, контрольные суммы также нужны другим профилям. Сохранять до проверки замены.

Здесь хранится наш одноразовый процесс Rust. [Точка входа](src/main.rs) читает PDF или RGBA, возвращает опись, рендер, гипотезу таблицы либо русский OCR. [Обход объектов](src/objects.rs) работает с lopdf и дополняет опись вложений и размещений. Процессу недоступны PostgreSQL и эталоны.

В этом опыте мы напрямую вызываем четыре библиотеки [Darkline](https://github.com/anomalyco/darkline/tree/05faabdbdf6af3b15dfc3bfebca7211cd1a78c75). Их выбор и условия отказа описаны в [D16](../../plan/decisions/darkline.md). Пакет имеет отдельные workspace и Cargo.lock. Штатный образ fasynthes собирается без этих библиотек и весов.

- [Cargo.toml](Cargo.toml) и [Cargo.lock](Cargo.lock) фиксируют зависимости отдельного процесса. Локальные пути ведут в `target/e05/src` с распакованным upstream и его vendor.
- [upstream.lock](upstream.lock) содержит SHA-256 архива, весов и шрифтов. [Сборка](../../experiments/build-pdf.sh) дополнительно сверяет оба дерева распакованных исходников.
- [tesseract.lock](tesseract.lock) и [control.lock](control.lock) относятся к независимому контролю, включая языковые данные, Poppler и Tesseract.
- [best.lock](../tesseract/best.lock) закрепляет ревизию и SHA-256 русских и английских весов для новых испытаний. [Выбор профиля](../../experiments/pdf/tess_profile.py) по умолчанию использует `best`. Для исходных весов задайте `FS_TESSERACT_PROFILE=e05`.
- [frame.schema.json](frame.schema.json) задаёт заголовок сообщения. Проверки содержимого, ограничений и происхождения выполняет [координатор](../../experiments/pdf/worker.py).

Для первой сборки из корня выполните `./experiments/build-pdf.sh --fetch`. Исходники Darkline, пакеты Tesseract, прежние веса и сборки остаются в игнорируемом `target/e05/`. Веса `best` размещаются в `target/models/tesseract/`. Обычные зависимости Rust использует Cargo. Условия воспроизведения и границы применимости приведены в [журнале E05](../../docs/pdf.md).
