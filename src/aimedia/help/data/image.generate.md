---
topic: image.generate
title: Одна генерация
summary: Prompt, параметры и локальные результаты
status: stable
related: [image.references, image.batch, jobs.sync, models.capabilities]
---
# Одна генерация

```text
aimedia image generate --prompt-file base.md --prompt "Full body" --prompt-file scene.md --model qwen-image-2-1 --resolution 1K --aspect-ratio 1:1 --format webp --name robot
```

`--prompt` и `--prompt-file` объединяются строго в порядке argv, разделитель — два
перевода строки. Файлы — UTF-8. Ошибка чтения не создаёт Job; предметная validation
создаёт FAILED Job, но не платный POST. `--image` повторяется для каждого reference.

`--format` — локальный png/jpeg/webp (`jpg` = jpeg), не provider output.
Другой формат — синтаксическая ошибка argv (exit 2), без чтения источников/создания Job.
`--out` требует уже существующий доступный каталог. По умолчанию результат в
managed `outputs/<job_id>`. Нет скрытой второй копии; no-clobber suffix при конфликте.
`--keep-original` сохраняет отдельный ORIGINAL. `--name` — безопасное базовое имя.

`--native-format gif` — отдельный control F1: анимация сохраняется как есть
(все кадры, durations, loop; loop=0 — бесконечный цикл), без локальной
raster-конвертации. `--format` рядом с ним несовместим — отказ до POST;
`--image` тоже отклоняется до POST (сервер отвергает анимированный GIF с
reference images — LIVE_VERIFIED G1). Живая гифка подтверждена пробами G2/G3
(LIVE_VERIFIED: 9 кадров × 200 мс, loop=0); сохранение анимации проверено
offline-тестами (OFFLINE_TESTED). Кадро-контролы Polza не поддерживает
(frame_count/frame_duration_ms отправлялись в G3 и проигнорированы).

Новый запрос создаёт один результат; `--max-images` поддерживает только 1 в
текущих bindings. Несколько выходных images одного запроса отложены. Batch
отдельных Jobs и несколько входных `--image` остаются доступными.

```text
aimedia image generate --prompt "Combine layout and palette" --model gpt-5-4-image-2-mie --resolution 2K --aspect-ratio 16:9 --image layout.png --image palette.jpeg --format webp --json
```

GPT MIE включает документированные настройки и несколько входных references;
лимиты/defaults/pricing — в `models show`. Auto (включая default) только при 1K;
1:1 недоступно при 4K. `--seed`/`--quality` без документированной поддержки не
принимаются. Статус `active` снят с experimental по решению владельца 29.11.2026;
живых генераций MIE не было (NOT_LIVE_VERIFIED) — это не обещание всех live
сценариев.
Inputs архивируются до POST; managed копии/история сохраняются после удаления
исходников. `--format` остаётся локальным PNG/JPEG/WebP.

Модели GPT Image 2.6 (`gpt-image-2-6-sunburst`/`gpt-image-2-6-flare`, aliases
`sunburst-2-6`/`flare-2-6`) идут через upstream `openai` с тем же async Media
маршрутом; их допустимые `--quality`/`--background`/`--aspect-ratio` объявляет
`models show` выбранной модели. Ни один control не имеет неявного default:
поле не выбрано — не отправляется. Живьём проверены text-to-image и один
референс у обеих 2.6 (jobs 193/194, пробы P01–P03, 29.11.2026); `--quality=low`
принят пробой без echo — применение значений quality не доказано;
`--background` отправлялся в job 193 (принят сервером без echo, применение не
подтверждено); остальные значения — декларации каталога, live не пробовались. У 2.5/MIE
`--background` не заявлен и отклоняется до HTTP.

Исторический Job, запросивший несколько outputs, сохраняет свой snapshot.
Недостаточный пригодный результат не становится COMPLETED: ref/billing остаются,
`jobs sync` продолжает только GET, без скрытого повторного POST. Zero-image
некорректного ответа не создаёт выдуманное billing/ref.

`--poll-interval` (по умолчанию 1 секунда) и `--wait-timeout` (300 секунд) конечны.
Timeout/Ctrl+C прекращают локальное ожидание, не отменяют remote execution.
Неизвестный исход POST никогда не повторяется автоматически.
