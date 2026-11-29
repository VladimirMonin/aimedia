---
topic: getting-started
title: Первый запуск
summary: Настройка и одна генерация
status: stable
related: [config, image.generate, models.capabilities, cli.json]
---
# Первый запуск

Локальная Python 3.12 image-only утилита через Polza. Справка, модели, история и
расходы работают без API key и без сети. Платная генерация — только явная команда.

```text
aimedia version --json
aimedia models list --json
aimedia config init
aimedia config show --json
```

`config init` не перезаписывает существующий TOML. Ключ хранится только в переменной
окружения `POLZA_API_KEY`, не в файле, argv или истории. В Windows задайте её через
системные настройки среды; в POSIX — через используемый вами secret manager.
Установленный инструмент не ищет `.env` в текущем каталоге.

```text
aimedia image generate --prompt "A watercolor laboratory robot" --model qwen-image-2-1 --format webp
aimedia jobs recent
aimedia jobs show 1 --json
```

Встроенные модели документированы официальным каталогом и имеют статус `active`:
требуется явный `--model`, а `--allow-experimental` нужен только моделям со
статусом experimental. Проверено живьём — только случаи, перечисленные в
`models.capabilities`; остальное документировано и не проверено. Каталожная цена
не гарантирует будущий тариф; фактическая стоимость берётся из ответа provider.
