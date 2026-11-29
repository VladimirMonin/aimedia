# aimedia 0.2.0 — release notes 📦

Дата фактов: 2026-11-29. ОС приёмки: **Windows** (Linux — NOT_RUN: T2 Windows-only
по решению владельца 29.11; Linux не проверялся). Провайдеры: **Polza-only** —
OpenRouter (M2/M3) перенесён за 0.2.0 решением владельца.

## Состав выпуска

- **C1–C5** — денежная гигиена: recovery receipt и `jobs reconcile`, история при
  утрате managed-файлов, проверка artifacts перед reuse, retry с сохранением
  intent, sync-many без обрыва соседей.
- **L1/L2** — usage-метрики и Decimal в единой публичной проекции Job;
  устойчивая диагностика, подключение seams и ограниченный журнал.
- **T1** — offline proxy guard и секреты провайдеров.
- **W3** — 12 записей каталога `active` (`--allow-experimental` нужен только
  моделям со статусом experimental).
- **M1/M4A** — Registry schema v2 и canonical complexity; bounded refresh
  каталожных metadata с честным incomplete.
- **F1-GIF** (коммит `65397d4`) — `--native-format gif`: сохранение анимированных
  GIF native bytes без локального перекодирования (loop=0).
- **5 новых моделей Polza** — `seedream-5-5`, `qwen-image-3`, `qwen-image-3-pro`,
  `flux-3-image`, `flux-3-image-klein`.
- Production-маршрут закреплён `async:true` (jobs 199–202); job 195 — sync-форма.
  Биллинг qwen-image-3 — за output_units = изображения.

## Уровни доказательств

- **OFFLINE_TESTED** — 11/11 гейтов, 2116+ passed (Windows).
- **LIVE_VERIFIED** — jobs 193/194 (2.6, sync-форма); G2/G3 (гифка 9×200 мс,
  loop=0; gif+images — отказ сервера; frame_count проигнорирован); N1–N5 (spike:
  text-to-image пяти новых без референсов); jobs 195/199–202 (source CLI).
  Списания jobs 195/199–202 — ровно по тирам каталога; по моделям 2.6 — расчёт
  по токен-счётчикам (не тиры за картинку).

## NOT_RUN / NOT_LIVE

- **NOT_RUN:** installed live smoke T2 — отменён, конверт платных попыток 20/20
  исчерпан; Linux — NOT_RUN (Windows-only, решение владельца).
- **NOT_LIVE:** референсы пяти новых моделей, непробные тиры, `max_images > 1`,
  применение quality/background, Flare-гифка, живое native-сохранение GIF.
- **К сверению:** 3 unknown-списания (G1, jobs 196/197 — SUBMIT_UNCERTAIN на
  30-секундном sync-submit) ждут внешнего сверения биллинга; исход не нуль.

## Известные ограничения

- Надбавка Seedream +1.08/input и DEFAULT-тир 15.525 не моделируются.
- Биллинг qwen-image-3 идёт за output_units = изображения (3 551 040.00/1M units
  = 3.55104 RUB/изображение); маркировка «1M токенов» в UI Polza неточна.

## Миграция

Миграции схемы нет. Downgrade со старым бинарником не обещается.
