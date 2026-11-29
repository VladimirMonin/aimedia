# AGENTS.md — aimedia

Краткий маршрут для coding-агентов. Общение, планы и отчёты — по-русски.
Подробные устойчивые правила хранятся в корневой папке `instructions/` и здесь
не дублируются.

## Начало работы и источники истины

1. Прочитай [карту проекта и план реализации](docs/plans/README.md), затем документы
   `docs/plans/01-product-scope.md`–`09-documentation-help.md`, относящиеся к задаче.
2. До первой записи проверь фактическое дерево, Git branch/worktree, status и чужие
   изменения. План, пример, fixture или mock не выдавай за реализованную функцию.
3. Документы `01`–`09` задают исходные продуктовые и архитектурные контракты;
   `docs/plans/README.md` связывает их в этапы E00–E11 и содержит предлагаемые
   уточнения. Предложение из README не исправляет противоречие в исходной
   спецификации автоматически.
4. После E00 принятые `release-scope.md`, `decisions/implementation-baseline.md` и
   `verification-matrix.md` становятся источниками решений по развилкам. До их
   появления не закрепляй спорную трактовку молча: зафиксируй блокер или change note.
5. Код, manifests, тесты и evidence после их появления отражают фактическое
   состояние реализации. `NOT_RUN`, `SKIPPED`, `XFAILED` и `NOT_COLLECTED` не равны
   `PASSED`; локальный commit не равен принятому этапу или релизу.

## Инструкции: читать и поддерживать

Перед изменениями прочитай **все** инструкции, относящиеся к затронутой области.

| Инструкция | Когда читать |
|---|---|
| [DOCS.instructions_style](instructions/DOCS.instructions_style.instructions.md) | Создание, обновление, переименование, разделение или удаление инструкций и `AGENTS.md` |
| [DOCS.commit_messages](instructions/DOCS.commit_messages.instructions.md) | Подготовка staging, проверок и локального Git commit |
| [DOCS.SkillPack](instructions/DOCS.skill-pack.instructions.md) | Добавление, импорт или изменение `docs/skills/` и навигации пакета в `AGENTS.md`/`README.md` |
| [TEST.offline_quality](instructions/TEST.offline-quality.instructions.md) | Изменение tests/, scripts/quality.py, конфигурации pytest/Ruff/mypy или CI; обязательные offline-гейты, сетевая изоляция и изоляция секретов |
| [CORE.domain-boundary](instructions/CORE.domain-boundary.instructions.md) | Изменение `src/aimedia/domain/`, provider/storage ports, статусов Job, денежных значений, DTO запросов/результатов, `tests/architecture/`, `tests/support/` или доменных тестов |
| [REGISTRY.model-catalog](instructions/REGISTRY.model-catalog.instructions.md) | Изменение `src/aimedia/registry/`, `tests/contracts/`, `tests/unit/test_registry_*.py` или `tests/security/test_registry_data_only.py`: загрузка YAML, resolution/override, единый источник значений для validation и help/JSON, происхождение сведений и безопасные события Registry |
| [APP.inputs-preparation](instructions/APP.inputs-preparation.instructions.md) | Изменение `src/aimedia/application/` (prompt compiler, snapshot reference images и archive/confirmation hook), `tests/unit/test_prompt_compiler.py`, `tests/unit/test_input_preparation.py`, `tests/support/image_fixtures.py` |
| [APP.single-image-execution](instructions/APP.single-image-execution.instructions.md) | Изменение `application/single_image.py` и `tests/integration/test_single_image.py`: один submit, D03, durable remote ref, ожидание, billing и финализация |
| [APP.recovery-reconcile](instructions/APP.recovery-reconcile.instructions.md) | Изменение `application/recovery.py`, публичной границы `ImageHistoryError`/SIGINT-carrier в `cli/runtime.py`, команды `jobs reconcile`, receipt/fingerprint v1 или их тестов |
| [DATA.sqlite-history](instructions/DATA.sqlite-history.instructions.md) | Изменение SQLite-истории: `src/aimedia/storage/` (схема, миграции, repositories) или их offline-тестов — версии v1/v2, неизменность v1 DDL, короткие транзакции, связи входов и backup перед рискованной миграцией |
| [PROCESSING.image-artifacts](instructions/PROCESSING.image-artifacts.instructions.md) | Изменение image artifact writer, конвертера, финализации Job, тестов outputs или managed-копий reference images (CN-01: schema v2 и файловый шов, без полного E07/CLI): пути, no-clobber, метаданные, orphan, backup |
| [PROVIDER.polza-media](instructions/PROVIDER.polza-media.instructions.md) | Изменение `src/aimedia/providers/polza/`, `tests/contracts/test_polza_*.py`, `tests/contracts/test_gpt26_bindings.py` или `tests/security/test_download_auth.py`: фиксированный base URL, инжектируемый client, консервативная классификация submit/status, инвариант `SUBMIT_UNCERTAIN`, streaming cap, redaction, реализованная граница CDN-скачивания (только документированный URL, внутренний DNS-пинящий пул, без bearer, политика DEBUG-журнала httpcore) |
| [CORE.code_intelligence](instructions/CORE.code_intelligence.instructions.md) | Поиск реализации, символов, связей, структурных паттернов и оценка влияния |
| [APP.image-execution](instructions/APP.image-execution.instructions.md) | Изменение batch/retry/sync, composition root, local Job locks и cross-process/crash tests |
| [CLI.public-image](instructions/CLI.public-image.instructions.md) | Изменение публичных команд, argv/global flags, JSON/exit codes, config и subprocess CLI tests |
| [HELP.atomic-resources](instructions/HELP.atomic-resources.instructions.md) | Изменение packaged atomic Markdown, topics/related, data-only directives и installed help |
| [OBS.logging](instructions/OBS.logging.instructions.md) | Изменение диагностики: события/каналы stderr и bounded file sink, redaction и корреляция Job/команды, terminal events и устойчивость sink |
| [WORKFLOW.native-pi-routing](instructions/WORKFLOW.native-pi-routing.instructions.md) | Делегирование реализации/аудита, выбор нативной модели, резерв и scope image-only |
| [RELEASE.verified-tool](instructions/RELEASE.verified-tool.instructions.md) | Установка, повторная проверка или явно разрешённый refresh опубликованного uv tool: Git-тег/assets/provenance, scoped reinstall, offline/live evidence, бюджет, изоляция и cleanup |

- **Каждую новую инструкцию обязательно добавляй сюда** рабочей Markdown-ссылкой
  и точным условием чтения. При переименовании, разделении или удалении обновляй
  каталог и все затронутые маршруты.
- **Если в том же логическом изменении меняется устойчивый owner, контракт,
  workflow, команда проверки, правило данных, ограничение безопасности или другой
  важный инвариант, обнови соответствующую инструкцию по
  `DOCS.instructions_style`.** Если владельца ещё нет — создай отдельную инструкцию
  и добавь её в каталог. Не откладывай это до будущей задачи.
- Не создавай инструкцию для временного статуса, разового эксперимента или истории
  инцидента. Не дублируй большие фрагменты планов и соседних инструкций.
- Держи `AGENTS.md` кратким навигатором: подробные команды, матрицы и правила
  подсистем выноси тематическому владельцу в `instructions/`.

## Пакет навыков

В [каталоге docs/skills/](docs/skills/README.md) зарегистрированы три корневых
пакета и все четыре `SKILL.md`: `aimedia` — image CLI, `visual-story-director` —
текстовое предпроизводство, `infographic-designer` — управляющий master с вложенным
модулем [screenshot-explainer](docs/skills/infographic-designer/modules/screenshot-explainer/SKILL.md).
Начинай с нужного корневого `SKILL.md`; master выбирает сценарий и раскрывает
ресурсы постепенно, один агент выполняет роли последовательно. Пакет не входит
в uv tool v0.1.0 и не устанавливается автоматически. Подключение и ограничения —
в каталоге; сопровождение — по [DOCS.SkillPack](instructions/DOCS.skill-pack.instructions.md).

## Работа с кодом

Используй **Codebase Memory, Serena и ast-grep по назначению** согласно
`CORE.code_intelligence`: Codebase Memory — владельцы, архитектура и связи; Serena —
символы, декларации и references; ast-grep — синтаксические структурные паттерны.
Перед чтением целого source-файла начни с Serena; перед изменением поведения,
интерфейса или имени проверь references. Критичные результаты индекса сверяй с
актуальным worktree. Для известных документов и manifests используй прямое чтение;
runtime-поведение доказывают тесты и безопасные trace/logs, а не статический граф.
Недоступность инструмента отмечай явно и используй узкий fallback.

## Ключевые границы v0.1.0

- aimedia — **личное image-only CLI**, а не универсальная платформа: выбирай
  минимальное решение для подтверждённых сценариев и не добавляй абстракции,
  совместимость или фичи «на будущее». Упрощение никогда не ослабляет: запрет bearer
  на чужой/CDN-origin и SSRF-барьер, no-clobber запись артефактов, точные деньги и
  запрет автоматического повторного оплаченного POST.
- Целевой стек: Python 3.12+, uv, Typer/Rich, httpx/asyncio, Pydantic,
  Peewee/SQLite, Pillow, YAML и platformdirs; версии подтверждаются lockfile и CI.
- Целевой продукт этого репозитория — только image CLI через Polza. Speech/voice и
  STT/TTS принадлежат отдельному приложению: здесь они не выполняются и не
  планируются даже после первого релиза. Текстовые генерации, embeddings,
  sqlite-vec, видео, GUI, MCP, сервер и брокер очередей не входят в v0.1.0.
- `Job` — один запуск; retry создаёт новый Job; sync/recovery продолжает известное
  remote execution и не делает скрытый повторный submit; `Artifact` — сохранённый
  и проверенный локальный результат.
- Деньги хранятся точно через Decimal; разные валюты, неизвестная цена и ноль не
  смешиваются. Наличие YAML-записи не доказывает живую поддержку модели.
- Секреты не передаются через CLI, URL, fixtures, логи, БД или evidence. Offline
  tests не используют внешнюю сеть и пользовательский data-root; live-вызовы только
  по явному разрешению и с ограниченным планом расходов.
- Не расширяй release scope, не активируй непроверенную модель и не ослабляй
  recovery/security-инвариант ради зелёного теста без принятого решения E00/ADR.

## Исполнение, Git и отчёт

Поставляй связные законченные пользовательские функции: контракт → проверяемые
утверждения → реализация и failure cases → docs/инструкции → единый offline gate →
независимый review → commit. Не дроби полезную поставку на согласования и
QA/commits каждого поля или документа; безопасность и обязательные проверки
сохраняются.
Не включай чужие изменения или несвязанный рефакторинг. Сохраняй raw exit code
каждой обязательной проверки; успешный последний элемент pipeline не маскирует
предыдущий failure.

Делегирование — только при разрешении пользователя или применимых инструкций; один
writer на checkout/worktree, reviewer — read-only, staging и commits — у основного
интегратора. Push, публикация, tag/release и опасные Git-операции требуют отдельного
явного разрешения по инструкции коммитов.

В финальном отчёте перечисли изменённые пути, фактические проверки и их результаты,
пропуски/блокеры и следующий шаг. SHA сообщай только после реально созданного commit.
