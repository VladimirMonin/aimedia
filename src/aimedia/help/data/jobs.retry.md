---
topic: jobs.retry
title: Явный retry
summary: Новая платная попытка с lineage
status: stable
related: [jobs.sync, jobs.history, image.references]
---
# Retry

```text
aimedia jobs retry 1 --json
```

Создаётся **новый** Job с relation `retry_of`. Prompt/параметры и проверенные managed
копии входов переносятся; старые remote ref, cost, usage, artifacts, status и error
не копируются. История исходного Job не меняется. Retry — явная новая платная
генерация, в отличие от sync. Произвольных overrides в v0.1 нет.

Локальные **output options наследуются**: явный каталог `--out`, имя `--name` и
`--keep-original` исходного Job применяются к новой попытке. Занятое имя получает
обычный no-clobber суффикс (`_002`), исходный файл не перезаписывается. Исчезнувший
или недоступный явный каталог даёт FAILED нового Job до POST — без скрытого
переключения на managed output. Повреждённые сохранённые options (например
относительный каталог или строка вместо bool) — безопасный отказ до создания новой
попытки; никакого тихого coercion нет. Для старых Job без этих метаданных действуют
defaults: managed output, имя `result`, без original-копии. Старые artifacts и
billing не копируются в новый Job. `--allow-experimental` требуется только
моделям со статусом experimental; это разрешение текущего запуска, оно не
сохраняется в intent.
