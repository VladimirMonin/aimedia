---
applyTo: "src/aimedia/application/recovery.py,src/aimedia/cli/runtime.py,src/aimedia/cli/commands.py,src/aimedia/presentation.py,src/aimedia/help/data/jobs.reconcile.md,tests/integration/test_recovery_receipt.py,tests/cli/test_recovery_receipt.py"
name: "APP.RecoveryReconcile"
description: "Читай при изменении recovery receipt/fingerprint v1, операции reconcile_image, публичной границы ImageHistoryError, SIGINT-carrier (run_interruptible) или команды jobs reconcile: канон fingerprint, строгий вход envelope, конфликты и GET-only прикрепление."
---

# APP — Recovery receipt и явный reconcile (C1)

Владелец — `application.recovery`: тип receipt v1, единственный
versioned fingerprint-helper и операция `reconcile_image(job_id, receipt,
services)`. Публичная граница — `cli.runtime` (типизированный
`ImageHistoryError`-carrier отдельно от обычной `StorageError`) и
`cli.commands.jobs_reconcile`. Источник — карточка C1 плана развития и
[CLI.public-image](CLI.public-image.instructions.md).

- Fingerprint v1 считается только в `request_fingerprint` из публичного
  `Job.request` (не из SQLite `request_json`/envelope M1):
  `model_dump(mode="json", exclude_none=True)` → `sort_keys=True`,
  `separators=(",", ":")`, `ensure_ascii=False`, UTF-8, SHA-256. Поле с
  default `None` не меняет hash старого эквивалентного запроса; явное значение
  меняет. Смена канона — новая версия receipt; hash — проверка согласованности
  локальных данных, не подпись.
- Receipt v1 — проверенные наблюдавшиеся факты: `version` строго 1, положительный
  `job_id`, `created_at`, `provider_id`/`model_id`/`remote_model_id`,
  `request_sha256`, bounded `remote_ref` с документированной operation,
  `submitted_at`. Импортируемые prices/usage/artifacts/status в него не входят;
  входной JSON не получает права изменять историю.
- Публичная граница `ImageHistoryError`: JSON сохраняет `ok:false`,
  `DATABASE_ERROR`, exit 8, но получает `error.details.unconfirmed_execution`
  (проверенные local job ID, provider/model/ref, наблюдавшиеся status, cost/usage
  через `presentation.public_usage_view`, metadata опубликованных artifacts,
  явное `history_confirmed:false`) и, когда ref пригоден,
  `error.details.recovery_receipt` (через `build_recovery_receipt`, `None`
  без ref). Полный request, prompt, raw payload, signed URL, ключ и traceback
  не входят. Обычная `StorageError` остаётся с пустыми details.
- Human-режим этого отказа — документированное исключение: пояснение в stderr,
  полный JSON-envelope в stdout (без bare receipt), пригодный для прямого
  сохранения и `--receipt` без `jq`.
- SIGINT/CancelledError-carrier: известный снимок захватывается
  `run_interruptible` **внутри** coroutine boundary, до выхода из
  `asyncio.Runner` (настоящий SIGINT приходит как task cancellation, а второй —
  как новый KeyboardInterrupt; `__cause__` снаружи `asyncio.run` ненадёжен).
  Exit 130, один envelope, без traceback и remote cancel. Снимок сверяется с
  фактической историей: совпадение означает подтверждённую FAILED запись и
  сохраняет прежний plain-результат прерывания без ложного
  `history_confirmed:false`. Carrier применяется к одиночным submit-командам
  (generate/retry); batch-контракт не меняется.
- `jobs reconcile JOB_ID --receipt FILE` (`--receipt` в `VALUE_OPTIONS`):
  единственный вход — сохранённый **полный stdout JSON-envelope** неуспешной
  команды; receipt извлекается из `error.details.recovery_receipt`. Чтение
  ≤1 MiB; bare receipt, human-текст, несколько JSON-документов и лишние поля
  внутри receipt — `INVALID_RECOVERY_RECEIPT`, exit 3, без HTTP и изменения
  Job. Отсутствующий Job не создаётся.
- `reconcile_image`: тот же `services.claim(job_id)`, перечитанный Job,
  сверка ID/created_at/provider/model/remote-model/request hash — несовпадение
  или другой ref — `RECOVERY_CONFLICT`, exit 3. Тот же ref — `already_attached`
  локальный no-op без GET/save (вкл. terminal). Без ref прикрепление только к
  CREATED с совпадающим `remote_model_id`; FAILED/CANCELLED/COMPLETED без ref —
  conflict. Кандидат SUBMITTED подтверждается одним GET через
  `services.sync_gateway` + `safe_get` под lock и существующим
  `_save_confirmed`; очередной lost acknowledgement снова даёт carrier без
  слепого второго save. Успех: `data.job`, `data.reconciliation:"attached"`,
  `data.observed_remote_state`; результат не скачивается, `sync_image` под
  занятым lock не вызывается, стоимость из receipt не используется. v1 — только
  документированный Polza lookup; неподдерживаемый provider/operation —
  безопасный отказ до сети.
- После успешного reconcile отдельный `jobs sync ID` получает authoritative
  remote result, стоимость и файлы (заметка в `jobs.reconcile.md`/`jobs.sync.md`).
- Тесты подменяют только HTTP transport и точку fault-injection repository
  save; SQLite, application operations, argv и сериализация реальные.
  Субпроцессный SIGINT-тест обязателен и держится на управляемом барьере после
  возможного commit ref/billing; искусственный `raise KeyboardInterrupt` его не
  заменяет. Публичный receipt проверяется на canary-секреты, signed URL и raw
  provider text: запрещённое отсутствует, разрешённый remote ID и observed cost
  остаются.

Проверки: focused C1
`uv --no-config run --locked --offline --no-env-file python -m pytest tests/integration/test_recovery_receipt.py tests/cli/test_recovery_receipt.py tests/cli/test_history_faults.py tests/integration/test_single_image.py -m "not live" --strict-markers`,
затем один consolidated `scripts/quality.py quick`.
