---
topic: jobs.reconcile
title: Явный reconcile
summary: Прикрепление известного remote ref из сохранённого receipt
status: stable
related: [jobs.sync, jobs.retry, jobs.history]
---
# Reconcile

```text
aimedia jobs reconcile 1 --receipt failed.json --json
```

Единственный вход `--receipt` — сохранённый **полный stdout JSON-envelope**
неуспешной команды (`image generate`, `jobs retry`): receipt извлекается из
`error.details.recovery_receipt` без `jq`. Human-вывод той же history-ошибки тоже
печатает полный envelope в stdout, поэтому его можно сохранить тем же способом.
Bare receipt, произвольный текст и несколько JSON-документов отклоняются
(`INVALID_RECOVERY_RECEIPT`, exit 3); файл ограничен 1 MiB, лишние поля внутри
receipt запрещены.

Reconcile не создаёт Job и не импортирует prompt, cost, usage, artifacts или status
из файла. Несовпадение Job/created_at/provider/model/request hash, другой remote ref
или terminal Job без ref — `RECOVERY_CONFLICT` (exit 3) без HTTP и записи. Для v1
поддерживается только документированный Polza lookup.

Прикрепление выполняется только к CREATED Job с совпадающим `remote_model_id`:
один GET status под локальным lock, затем один подтверждённый переход к
`submitted` с известным ref. GET timeout/auth/not-found оставляют Job неизменным
(exit 4). Тот же ref уже в Job — `already_attached` без сети и записи. Никакого
POST и скрытого платного retry.

После успешного reconcile отдельный `aimedia jobs sync ID` получает authoritative
remote result, стоимость и файлы. Стоимость из файла receipt не используется.
