---
topic: jobs.sync
title: Sync и recovery
summary: Продолжение известного remote execution без submit
status: stable
related: [jobs.reconcile, jobs.retry, jobs.history, image.generate]
---
# Sync

```text
aimedia jobs sync 1 --json
aimedia jobs sync --all --concurrency 3 --json
```

Sync делает только GET по сохранённым remote ID/operation, **никогда POST**.
Без ID и с `--all` синхронизируются Jobs с известным remote ref; отдельный ID — та же
операция над одним Job. Timeout, interrupt и локальный отказ финализации допускают
recovery того же remote execution. При running observation
FAILED не становится RUNNING и прежняя ошибка сохраняется. После полной финализации
FAILED → COMPLETED сохраняет `recovery.previous_error`.

`ok` и exit code относятся к текущей попытке sync, не к прежней ошибке Job.
Успешное наблюдение running для старого FAILED — `ok:true`/0. Новый provider отказ,
remote failed или local finalization failure — `ok:false` и соответственно 4, 5, 7;
сохранённый прежний error не подменяет ошибку текущей попытки в envelope.

**Sync-many — best-effort:** занятость одного Job другим локальным процессом не
прерывает наблюдение независимых Jobs. Занятый Job получает текущий `JOB_OWNED`
(`retryable:true`, exit 8) с **актуальным** snapshot и без изменения записи — это
занятость execution owner, **не повреждение базы** (неподтверждённая история и
отказ storage дают `DATABASE_ERROR`). Каждый Job получает свой исход в
`error.details.attempts` (`{job_id, error}`, `error:null` у успешной), а `data` остаётся
списком snapshots. Явные ID проверяются целиком до сети: повторы удаляются с
сохранением порядка, отсутствующий ID — общий `INVALID_PARAMETER_VALUE`/exit 3 без
HTTP и без выдуманных строк. Ожидаемый отказ одной попытки не отменяет соседей;
настоящая общая авария базы прерывает операцию целиком, сохраняя записанные факты.

Повторный sync COMPLETED — local no-op: без нового artifact или повторного расхода.
Persisted partial artifacts переиспользуются только после проверки: файл обязан
совпадать с записанными size/SHA-256. Наличие пути недостаточно: пропавший или
изменённый артефакт даёт текущий отказ `ARTIFACT_INTEGRITY_FAILED` (exit 7) до
нового download/publish, с фиксированной причиной `missing`, `not_regular_file`,
`unsafe_path`, `size_mismatch`, `hash_mismatch`, `unverifiable` или `unreadable`
в `details.reason`. Исторические артефакты без записанных hash/size читаемы в
истории, но для reuse явно `unverifiable`. Восстановление — вернуть точные
исходные bytes на их путь; следующая явная sync-попытка GET-only завершит Job
без новой стоимости. Файл не удаляется и не публикуется под соседним именем.
No-clobber защищает опубликованные файлы.
Неизвестный исход submit без ref не восстанавливается через sync: никакого скрытого
платного retry. Ctrl+C/timeout не означают remote cancellation.

Kernel-held локальный Job lock защищает два процесса; ОС снимает ownership при crash.
Lock-файл не удаляется. Опубликованный файл после unknown DB commit сохраняется:
отказ acknowledgement не доказывает rollback. Автоматического orphan cleanup нет.

После успешного `jobs reconcile` (прикрепление известного ref из сохранённого
receipt) отдельный `jobs sync ID` получает authoritative remote result, стоимость
и файлы.
