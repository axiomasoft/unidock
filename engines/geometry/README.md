# Модели геометрии сканов (`engines/geometry/`)

Закреплённые манифесты и контрольные суммы (`SHA256SUMS`) для детерминированного запуска ONNX Runtime (`1.32.0`, `use_deterministic_compute=true`, `ORT_SEQUENTIAL`, `intra_op=1`, `inter_op=1`, `--no-tf32`, офлайн без сети).

Веса моделей **не хранятся в Git** (`in_git: false`) и подключаются внешне с проверкой SHA-256. При отсутствии `onnxruntime` или файлов весов рантайм завершается контролируемым статусом `ORT_UNAVAILABLE` / `WEIGHTS_UNAVAILABLE` (fail-closed, `max_retries=0`).

| Модель | Назначение | Размер | Лицензия | Профиль |
|---|---|---:|---|---|
| `PP-LCNet_x1_0_doc_ori` | Квадрант страницы (`0°/90°/180°/270°`) | `7.0 МиБ` | Apache-2.0 | `cpu-only`, `cpu-hybrid-agent`, `gpu-hybrid` |
| `PP-LCNet_x1_0_textline_ori` | Полярность текстовой строки (`0°/180°`) | `6.5 МиБ` | Apache-2.0 | `cpu-only`, `cpu-hybrid-agent`, `gpu-hybrid` |
| `PP-DocLayout-M` | Разметка зон (23 класса вкл. `seal`) | `22.4 МиБ` | Apache-2.0 | `cpu-only`, `cpu-hybrid-agent` |
| `PP-DocLayout-L` | Разметка зон (23 класса вкл. `seal`) | `123.0 МиБ` | Apache-2.0 | `gpu-hybrid` |
| `UVDoc` | Нелинейный dewarp (`45×31`, авто-откат) | `30.3 МиБ` | MIT/Apache-2.0 | `cpu-only`, `cpu-hybrid-agent`, `gpu-hybrid` |
| `PP-OCRv4_mobile_seal_det` | Детекция печатей по триггеру `> 0.2%` / `seal` | `4.6 МиБ` | Apache-2.0 | `cpu-only`, `cpu-hybrid-agent`, `gpu-hybrid` |
