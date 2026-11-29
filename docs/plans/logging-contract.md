# Logging Contract — aimedia 📜

> [!abstract] Назначение документа
> Этот документ фиксирует контракт диагностических событий aimedia: разрешённые
> поля, каналы вывода, редакцию секретов, корреляцию и retention. Он описывает
> **реализованное**: E01 (модуль `aimedia.logging`, события запуска/terminal) и
> L2 (подключённая диагностика всех seams и ограниченный local file sink).

## Три разных хранилища сведений 🗃️

| Хранилище | Отвечает на вопрос | Где живёт | Retention |
|---|---|---|---|
| History | Что отправлялось и что получилось | SQLite в data-root | Жизнь пользовательской истории |
| Diagnostics | Почему произошёл переход, отказ, сколько заняло | stderr и лог-файл в data-root | Ограниченная локальная ротация |
| QA evidence | Какими тестами проверялась программа | `artifacts/quality/<sha>/` вне Git | Артефакт CI/release |

История prompt не дублируется целиком в log, а runtime log не заменяет отчёт
pytest. Diagnostics не являются источником бизнес-данных и не восстанавливают Job.

## Каналы вывода 📡

- **stdout** принадлежит пользовательскому результату. В режиме `--json` stdout
  содержит ровно один JSON-документ; диагностические записи туда не попадают.
- **stderr** — диагностика, предупреждения и прогресс.
- **Лог-файл** (реализовано, L2) — тот же JSONL-формат записей в
  `paths.log_file(data_dir)` (`<data-root>/logs/aimedia.log`) с ограниченной
  локальной ротацией (см. «Ограниченный file sink»). Автоматическая отправка
  telemetry, support upload или иная внешняя телеметрия в v0.1 **не вводятся**.
- Обычная справка `--help`/`help` и `version` не открывают file sink и не
  создают side effects на файловой системе; диагностика настраивается только для
  команд, которые её действительно пишут.

Каналы независимы: отказ file sink оставляет stderr, отказ stderr не отменяет
доступный file sink. При недоступности обоих каналов команда сохраняет свой
продуктовый исход; если остаётся рабочий канал — одно ограниченное безопасное
событие `diagnostics_unavailable` с enum-причиной (`serialize_failed`,
`write_failed`, `flush_failed`, `open_failed`, `unsafe_path`, `locked`) и каналом
(`stderr`/`file`), без raw exception message и без рекурсивного логирования.

**Устойчивость sink (L2).** Сериализация, write, flush, rotation и close
изолированы в одном owner-е (`aimedia.logging.EventLogger`): сбой любого sink не
меняет `ok:true`/exit 0, не подменяет исходный exit ошибочной команды, не вызывает
retry и не удерживает Job/SQLite-транзакцию. `finish_active()` идемпотентен,
пишет не более одного terminal event на вызов команды и всегда освобождает
ресурсы журнала; ранний parser/config failure получает безопасный отказ без
второго пользовательского JSON. Строки stdlib-логирования `aimedia.*` идут через
тот же JSON-контракт и те же каналы (`event=stdlib_log`, `component` — имя
логгера, текст — в `details.message`/`details.exception`); `exc_info` проходит
`RedactingFilter` до форматирования и не вводит строковый формат рядом с JSONL.
httpx/httpcore verbose остаются ограниченными (WARNING) даже при DEBUG: bearer и
signed URL не логируются.

## Формат записи 🧾

Каждое событие — один JSON-объект в строке. Разрешённые поля:

| Поле | Обязательность | Смысл |
|---|---|---|
| `timestamp_utc` | да | UTC-время в ISO-8601 |
| `level` | да | DEBUG/INFO/WARNING/ERROR/CRITICAL |
| `event` | да | Имя события (`app_started`, `config_loaded`, …) |
| `component` | да | Подсистема-источник (`cli`, `provider`, …) |
| `command` | когда есть | Команда или её путь |
| `job_id` | когда есть | Локальный ID Job |
| `provider` | когда есть | Имя provider (storage events не пишут произвольный provider ID) |
| `remote_operation` | когда есть | Тип удалённой операции |
| `remote_job_id` | когда есть | ID удалённой операции (не считать автоматически безопасным; storage events его не пишут) |
| `duration_ms` | когда есть | Длительность в миллисекундах |
| `details` | когда есть | Произвольные структурированные сведения |

Список полей реализован в `aimedia.logging.EVENT_FIELDS`; новые поля добавляются
вместе с обновлением этой таблицы. Storage events не наследуют поля корреляции
из child logger/contextvar: произвольные `command`, `job_id`, `provider`,
`remote_operation`, `remote_job_id` могут содержать prompt, путь или секрет.
Допускаются только локальный числовой `job_id` и enum операции, переданные самим
storage; имена миграций и provider ID в события не пишутся. Общая редакция не
гарантирует удаления prompt или пути из произвольной строки.

## События 🚀

Уровни задокументированы: успешный terminal — `INFO`; ожидаемый отказ/прерывание и
предупреждения попыток — `WARNING`; неожиданный fault — `ERROR` (+ значимая ошибка
на stderr). На WARNING/ERROR сохраняется машинный код/enum-причина, а не пустой
stderr. Полный traceback/args исключений по умолчанию не пишутся: безопасны тип
исключения, стадия, машинный код и заранее проверенные сведения. Prompt, локальные
абсолютные пути, raw response и exception args не разрешаются даже DEBUG-уровнем.

**Запуск и terminal (E01, уточнён L2):**

| Событие | Когда | Содержимое |
|---|---|---|
| `app_started` | старт команды | версия и разобранный путь leaf-команды (`image generate`, `image batch`, `jobs show`, `jobs sync`, …) без значений опций |
| `config_loaded` | после разрешения настроек | **только** имена источников: `cli`/`config`/`env`/`default` |
| `command_finished` | завершение команды | `exit_code`, `duration_ms`, известный `error_code`; level по исходу (0 → INFO, 1 → ERROR, иное → WARNING) |
| `internal_error` | неожиданная ошибка на infrastructure boundary | `stage`, `code=INTERNAL_ERROR`, безопасный `error_type` (проверенное имя класса) |
| `diagnostics_unavailable` | отказ канала диагностики | enum-причина и канал; одно событие на отказ, без рекурсии |
| `stdlib_log` | запись stdlib-логирования `aimedia.*` | `message`/`exception`/`stack` в details, `component` — имя логгера |

`config_loaded` намеренно не содержит значений настроек: секретов, путей и уровней
там нет, потому что логируется только то, какие источники участвовали.

**Flow Job (application):** `job_created`, `validation_completed`,
`provider_submit_accepted`, `remote_ref_saved`, `remote_ref_persistence_failed`,
`poll_state_changed`, `remote_completed`, `usage_recorded`, `artifact_saved`,
`job_completed`.

**Факты отказа и восстановления (L2):**

| Событие | Когда | Safe details |
|---|---|---|
| `submit_outcome_uncertain` | исход submit неизвестен (interrupt/transport/невалидный ref) | `stage=submit`, `code=SUBMIT_UNCERTAIN` — отличимо от HTTP timeout и local wait timeout |
| `get_retry` | bounded GET retry (не более трёх попыток) | `stage=get`, `code`, `attempt`, `delay_ms`; событие не является основанием для новой попытки — retry owner остаётся один |
| `local_wait_timeout` | истёк локальный deadline ожидания | `stage=wait`, `code=JOB_TIMEOUT`, `wait_timeout_ms` |
| `wait_interrupted` | прерывание локального исполнения | `stage=submit`/`wait`, `code=JOB_WAIT_INTERRUPTED` |
| `recovery_started` | начало GET-only recovery-попытки FAILED Job | `stage=sync`, `previous_code` |
| `recovery_completed` | попытка завершила тот же Job COMPLETED | `stage=sync` |
| `recovery_failed` | попытка не восстановила Job | `stage=sync`, enum `reason` (`still_running`/`remote_failed`/`attempt_failed`), `code` |

Safe details — только стадия, машинный код, enum-причина, номер попытки и
задержка/длительность с единицами (`_ms`). Счётчики usage сохраняют L1-семантику:
числа проходят `aimedia.usage_metrics`, публичная проекция — `aimedia.presentation`;
второй санитайзер в диагностике не вводится. Provider warning фиксируется только
проверенным кодом/категорией adapter; известный лишь count — честно пишется count.

**Существующие события seams (переиспользуются, дублей нет):** registry
(`registry_loaded`, `model_resolved`, `model_validation_failed`), inputs/prompts
(`prompt_compiled`, `input_prepared`, `validation_failed`), storage
(`database_opened`, `migration_started/completed/failed`, `job_created`,
`job_state_changed`, `remote_ref_saved`, `usage_recorded`, `cost_recorded` —
после подтверждённого commit), artifacts (`artifact_download_started/failed`,
`artifact_converted`, `artifact_saved`, `artifact_cleanup_failed`).

## Корреляция 🧵

Команда (`command`) присутствует в startup и terminal событиях; локальный Job ID —
во всех событиях, которым Job уже известен. Имена команд берутся из разобранных
Click/Typer command names, а не из raw argv.

Per-job корреляция batch выполняется явным неизменяемым child-контекстом
(`EventLogger.child(job_id=...)` на время одного Job в `application.execution`):
два параллельных Job не наследуют идентификатор соседа. Дополнительно контекст
может изолироваться `contextvars` (`aimedia.logging.correlation`).
Storage-события сохраняют более узкое правило: они не наследуют `command`,
`job_id`, `provider`, `remote_operation`, `remote_job_id` из child logger/contextvar
и получают только локальный числовой `job_id` и enum операции от самого storage.
У событий точный producer: подтверждённый commit не объявляется до фактического
commit (storage-события пишутся после транзакции).

## Redaction 🔐

Удаляются из всех каналов (запись, вложенные `details`, трассировка исключения):

- API keys и любые поля, чьё имя содержит `api_key`, `token`, `secret`,
  `password`, `authorization`, `bearer`, `cookie`, `credential`;
- Authorization headers, cookies, URL credentials, signed query-токены;
- base64 payloads и полный provider request body;
- чувствительные данные, повторённые сервером внутри `message` или nested metadata.

Известные значения секретов дополнительно подставляются как цели редакции
(`EventLogger.secrets`), поэтому даже случайная подстрока в тексте удаляется.
Canary-тест намеренно помещает тестовый секрет в сообщение, вложенные details и
форматируемое исключение и проверяет все каналы вывода.

**Узкое исключение для проверенных числовых метрик usage (L1).** Владелец
перечня имён — pure-политика `aimedia.usage_metrics`; seam в `aimedia.logging`
остаётся исключением диагностики, а не владельцем политики. Точные имена
`input_tokens`/`output_tokens`/`total_tokens`/`reasoning_tokens`/
`cached_tokens` проходят редакцию только при значении строго `int` (не bool, не
строка): целочисленный счётчик не может нести credential, а публичный JSON
`jobs show` обязан показывать счётчики как int. Это не blanket-разрешение полей
со словом `token`: `api_token`, `access_token`, строковое значение под именем
счётчика и любые другие чувствительные ключи по-прежнему редактируются.

**Публичная проекция Job не редактируется повторно (L1).** Публичный Job
(generate/batch/retry/recent/search/sync/show) строится функциями
`aimedia.presentation` из валидированного Job/Usage: числовые поля проходят
типизированную проекцию через `usage_metrics`, а произвольные ветви
request/metadata/error — ту же консервативную credential/URL-редакцию
`redact`. Готовый `PublicDocument` не проходит повторную blanket-редакцию в
`emit`, поэтому проверенные счётчики не превращаются в `[REDACTED]`.
Прочие потребители `emit` (config, models, help, costs, общие ошибки)
редактируются как раньше; документ-маркер ставит только presentation, а не
произвольный вызывающий код.

### Структурная редакция URL 🧹

Значения секретов могут быть неизвестны заранее (например, подпись в signed URL,
пришедшая от provider). Поэтому в любом тексте (`details.message`, строковые
значения, трассировка исключения) дополнительно редактируется структура
абсолютного URL со схемой (`scheme://`):

- **userinfo** (`scheme://user:password@host/…`) целиком заменяется на
  `[REDACTED]@host`;
- **значения чувствительных query- и fragment-параметров** заменяются на
  `[REDACTED]`, а имя параметра сохраняется. Ключ считается чувствительным,
  если его имя содержит `api_key`/`token`/`secret`/`password`/…, либо точно
  совпадает с распространённым signed URL variants (`signature`, `sig`,
  `x-amz-signature`, `x-amz-credential`, `x-amz-security-token`,
  `x-goog-signature`, `awsaccesskeyid`, `googleaccessid`, `access_key_id`,
  `key_pair_id`, `policy`, `sas`). Имя ключа проверяется так, как его разберёт
  query-parser: один слой percent-decoding и `+` как пробел, поэтому
  `%73ig`, `to%6Ben` и `X%2DAmz%2DSignature` распознаются как их незакодированные
  формы. Декодируется только имя; исходное написание URL и значение безопасных
  параметров в выводе сохраняются.

Хост, путь и безопасные параметры сохраняются: диагностика остаётся пригодной для
разбора (`https://example.org/path?token=[REDACTED]&size=1024`). Незнакомое
значение удаляется полностью, не оставляя фрагмента подписи.

**Границы контракта.** Это не универсальный DLP и не детектор произвольных
секретов. Редактируется только абсолютный URL со схемой (относительные пути,
голые `host:port`, строки без `scheme://` — нет), только распознанные носители
credentials (userinfo и чувствительные query-ключи). Декодирование имени ключа
выполняется ровно один раз (один слой percent-decoding и `+`→пробел);
двойное/многократное кодирование или экзотические способы обхода не обещаны.
Значения query-параметров не декодируются и не используются для диагностики.
Прочие случайные секреты вне
URL не распознаются, если их значение не передано в `EventLogger.secrets`.
Plaintext prompt, базы и тела запросов не проходят через `redact_text`.

Редакция покрывает и stdlib-логирование с `exc_info`: фильтр
(`aimedia.logging.RedactingFilter`) заменяет `record.exc_info`/`record.stack_info`
уже отредактированным текстом **до** вызова `Formatter`. `Logger.exception()` не
обходит фильтр: трассировка строится из отредактированного `exc_text`, а вся
цепочка `__cause__`/`__context__` и аргументы исключений проходят один проход
`redact_text`.

Сам plaintext prompt, который пользователь сознательно сохраняет в локальной
истории, остаётся продуктовой функцией; это не разрешение копировать его в
общедоступный CI-лог.

## Retention и доступ 📗

- Локальный лог-файл — bounded JSONL в `paths.log_file(data_dir)`. **Предлагаемая
  политика L2:** не более 5 MiB на файл, 3 backup-файла (`aimedia.log.1`…`.3`),
  одна запись не более 16 KiB (`aimedia.logging.LogFilePolicy` — владелец
  фиксированных лимитов file sink). Превышение размера записи даёт безопасную
  краткую запись с event/identity/outcome и признаком `details_truncated` — без
  побайтового обрезания JSON и без потери terminal.
- Владение журналом — один file-writer на data-root: неблокирующий OS-lock
  (`msvcrt` byte lock / `flock`) на `aimedia.log.lock` на время команды (не Job
  lock и не SQLite). Второй процесс при занятом журне продолжает со stderr и одним
  `diagnostics_unavailable` (`reason=locked`), не ждёт чужой генерации и не вращает
  чужой файл; после освобождения следующий запуск пишет файл. Это ограничение
  осознанно принято для личного CLI вместо неограниченного числа журналов по PID.
- До открытия журнала проверяются redirects/symlink/junction компонентов пути и
  non-regular leaf: отказ журнального пути отключает только file sink, не пишет
  вне выбранного root и не портит stdout.
- Retention reports и доступ определяются отдельно от истории пользователя.
- QA evidence хранится по SHA в `artifacts/quality/<sha>/` и не содержит секретов.

## Ссылки

- `docs/plans/02-system-architecture.md` — Logging & observability.
- `docs/plans/README.md` — группы обязательных событий и redaction.
- `aimedia.logging`, `aimedia.config` — реализация контракта.
- `instructions/OBS.logging.instructions.md` — рабочие правила владения и запреты.
