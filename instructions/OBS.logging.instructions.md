---
applyTo: "src/aimedia/logging.py,src/aimedia/**/events.py,docs/plans/logging-contract.md,tests/unit/test_logging_redaction.py,tests/integration/test_diagnostic_file.py"
name: "OBS.Logging"
description: "Читай при изменении диагностических событий, каналов stderr/file, redaction, корреляции Job/команды или bounded file sink: безопасные поля событий, terminal events, устойчивость sink и запрет сырого provider-контента."
---

# OBS — Диагностика aimedia

Владелец контракта — [`docs/plans/logging-contract.md`](../docs/plans/logging-contract.md);
владелец кода — `src/aimedia/logging.py` (сериализация/write/flush/rotation/close,
`EventLogger`, `finish_active`, stdlib-handler) и модули `events.py` подсистем
(storage/artifacts/registry). Источники требований — карточка L2 плана
`aimedia-development-plan.md`. Здесь только рабочие правила; перечень полей и
событий живёт в контракте.

## Владельцы producer и корреляция

- Один logger на время команды создаёт `_configure_run()` и передаёт явно:
  `LocalApplication` → существующие optional-logger seams registry/input/storage/
  artifact/application. Неявного mutable global источника диагностики нет
  (`active_logger()` — только lifecycle terminal-события).
- Per-job контекст batch — явный неизменяемый child (`EventLogger.child(job_id=…)`):
  два параллельных Job не наследуют идентификатор соседа.
- У события точный producer: подтверждённый commit не объявляется до фактического
  commit (storage-события пишутся после транзакции). Не вводи дубли существующих
  событий под новым именем.
- `command` — из разобранных Click/Typer command names (leaf-путь), не из raw
  argv; `command` есть в startup и terminal, `job_id` — во всех событиях, где Job
  известен. Storage-события не наследуют поля корреляции из child/contextvar.

## Безопасные поля и запреты

- В записи попадают только стадия, машинный код, enum-причина, номер попытки,
  длительности с единицами, проверенные ID/счётчики. Запрещены на любом уровне
  (включая DEBUG): raw provider bodies/responses, base64, prompt-текст, локальные
  абсолютные пути, signed URL, exception args/полный traceback, значения секретов.
- Политика редакции и числовых метрик — только `aimedia.logging.redact`,
  `aimedia.usage_metrics`, `aimedia.presentation`. Второй санитайзер в
  диагностике не вводится.
- Секреты передаются `EventLogger.secrets` лишь как цели редакции и никогда не
  пишутся; `exc_info` проходит `RedactingFilter` до форматирования.

## Terminal и уровни

- Один вызов команды — не более одного `command_finished`; `finish_active()`
  идемпотентен и освобождает ресурсы. Уровни: успешный terminal — INFO, ожидаемый
  отказ/прерывание — WARNING, неожиданный fault — ERROR (+ значимая ошибка на
  stderr). На WARNING/ERROR сохраняется машинный код, а не пустой stderr.
- Ранний parser/config failure — безопасный отказ; cleanup не создаёт второй
  пользовательский JSON.

## Bounded file sink и устойчивость

- JSONL в `paths.log_file(data_dir)`; политика L2 — 5 MiB на файл, 3 backup-файла,
  запись ≤16 KiB (`aimedia.logging.LogFilePolicy` — владелец лимитов). Превышение
  записи — безопасная краткая запись с `details_truncated`; побайтовое обрезание
  JSON и потеря terminal запрещены.
- До открытия проверяются redirects/symlink/junction и non-regular leaf; отказ
  журнального пути отключает только file sink. Владение — один file-writer на
  data-root через неблокирующий OS-lock (`aimedia.log.lock`); второй процесс идёт
  со stderr и одним `diagnostics_unavailable`, не вращает чужой файл. Это явное
  ограничение личного CLI; отдельного daemon/tracing-зависимости нет.
- Сбой любого sink (serialize/write/flush/rotation/close) изолирован в logger
  owner-е: он не меняет продуктовый exit, не вызывает retry/save и не держит
  Job/SQLite-транзакцию. Два канала независимы; при отказе остаётся одно
  безопасное `diagnostics_unavailable` с enum-причиной, без рекурсивного логирования.
- Обычная help/version — без file sink и диагностического шума. Внешней telemetry
  и support upload нет и не добавляются.

## Проверки

Изменения диагностики закрываются focused-прогоном события-тестов и
`tests/integration/test_diagnostic_file.py`, затем обязательным offline gate
`python scripts/quality.py quick` по [TEST.offline-quality](TEST.offline-quality.instructions.md);
`SKIPPED`/`NOT_RUN` не равны `PASSED`.
