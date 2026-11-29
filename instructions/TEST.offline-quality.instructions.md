---
applyTo: "tests/**, scripts/quality.py, pyproject.toml, .github/workflows/**, uv.lock"
name: "TEST.OfflineQuality"
description: "Читай при изменении tests/, scripts/quality.py, конфигурации pytest/Ruff/mypy или CI: обязательные offline-гейты, режимы quality, сетевая изоляция с proxy-sanitation и изоляция секретов Polza/OpenRouter."
---

# TEST — Offline-гейты и качество aimedia

Эта инструкция фиксирует устойчивый контур проверок проекта. Она описывает
**реализованное** на E01 и не выдаёт будущие suites за существующие.

## Режимы контура проверок

Обязательная точка входа — `scripts/quality.py`:

```bash
uv run --locked --no-env-file python scripts/quality.py quick
uv run --locked --no-env-file python scripts/quality.py full --report-dir artifacts/quality
uv run --locked --no-env-file python scripts/quality.py release --report-dir artifacts/release
```

- `quick` — Ruff lint + format check, mypy, обязательные suites.
- `full` — то же плюс coverage по `aimedia` (branch measurement); `--report-dir`
  сохраняет `summary.json`, `stdout.txt`, `stderr.txt`.
- `release` — `full` плюс релизный инструментарий последовательными шагами:
  `uv --no-config build --out-dir artifacts/release-assets` (wheel/sdist в owned
  assets), `uv --no-config export --locked --offline --no-dev --no-default-groups
  --no-emit-project --no-hashes` с сохранением stdout в owned
  `runtime-constraints.txt` и installed smoke `scripts/smoke_installed.py`
  (disposable venv, установка wheel с constraints, CLI-приёмка вне checkout по
  замороженному `tests/fixtures/release/expected_cli_contract.json`; без платных
  вызовов и без пользовательского data-root). Каждый шаг читает ассеты
  предыдущих, поэтому порядок шагов фиксирован.

JUnit/coverage XML и live-evidence добавляются вместе с соответствующими suites
на следующих этапах; сейчас их в harness нет.

Правила harness, которые нельзя ослаблять:

- команды запускаются списком аргументов через `subprocess` без `shell=True`;
- **сырой** exit code каждой обязательной проверки сохраняется; ненулевой код
  дочернего процесса становится итоговым кодом, а не маскируется последующим
  успехом;
- отсутствие обязательного набора тестов — failure (код `66`), а не зелёный итог:
  каталог проверяется до запуска, а **каждый** обязательный suite дополнительно
  проходит `pytest --collect-only`; ноль собранных тестов в отдельном suite —
  failure `66`, даже если общий pytest-запуск всех suites зелёный за счёт соседних
  каталогов;
- `SKIPPED`/`XFAILED`/`NOT_COLLECTED` не считаются `PASSED`;
- секретные переменные Polza/OpenRouter и proxy-переменные удаляются из окружения
  harness до spawn дочерних проверок, а окружение каждого ребёнка строится через
  общий `child_process_env()`.

Список `REQUIRED_SUITES` в `scripts/quality.py` расширяется вместе с появлением
реальных каталогов тестов; добавлять несуществующий suite заранее запрещено.
Сейчас обязательны `tests/unit`, `tests/architecture`, `tests/cli`, `tests/tooling`,
`tests/security`, `tests/contracts`, `tests/integration`.

Каталог `tests/support/` содержит тестовые doubles (fake provider) — это **не** suite
и не входит в `REQUIRED_SUITES`; pytest его не собирает. Он становится импортируемым
только потому, что `tests/conftest.py` добавляет его в `sys.path`, а production-код
не имеет права его импортировать (проверяет `tests/architecture/test_dependencies.py`).

## Offline-изоляция

Единый владелец правил — `tests/offline/offline_policy.py`; его же импортирует
`scripts/quality.py`. Это единственное место, где перечислены имя guard, имена
секретов двух провайдеров, proxy-имена и правило `PYTHONPATH`.

- Тестовый контур запрещает подключения к любому не-loopback адресу. Guard
  реализован в `tests/conftest.py` на уровне `socket` (`connect`, `connect_ex`,
  `getaddrinfo`) и не является pytest-маркером: он ставится до collection из
  `offline_policy.ensure_socket_guard()` и не снимается отдельным тестом.
  Loopback разрешён и покрыт реальным тестом с локальным HTTP-эмулятором.
- Политика распространяется на **дочерние Python-процессы**, а не только на
  pytest-процесс. `offline_policy.child_process_env()` возвращает новую mapping
  ребёнка (parent env не мутируется): секреты и proxy-переменные удалены, а
  `tests/offline` добавлен в `PYTHONPATH`, поэтому интерпретатор импортирует
  `tests/offline/sitecustomize.py` и устанавливает тот же guard, а также раннюю
  proxy-sanitation до импорта HTTP-клиента. `scripts/quality.py` строит так
  окружение каждой обязательной проверки. `--no-env-file` отключает загрузку
  `.env`, но не заменяет очистку уже экспортированных значений.
- Секретные переменные удаляются трижды: при импорте `tests/conftest.py` (до
  collection), в autouse-fixture каждого теста и в окружении каждого ребёнка.
  Default-имена двух провайдеров — `POLZA_API_KEY` и `OPENROUTER_API_KEY` (секрет
  по умолчанию до принятия config-контракта). Дополнительно очищаются
  переменные-алиасы, на которые ссылаются локаторы `AIMEDIA_POLZA_API_KEY_ENV`
  и `AIMEDIA_OPENROUTER_API_KEY_ENV` (предлагаемый locator OpenRouter; имя
  синхронизируется с фактическим config-контрактом provider/config-карточки). Из
  значения локатора читается только имя переменной, затем переменная удаляется
  по имени; значение ключа не извлекается и не логируется. Пустые и
  повторяющиеся алиасы не дают дублей. Локаторы переносятся в ребёнка как есть.
  Test policy не импортирует production config и не читает пользовательский
  TOML. Возвращаются только имена удалённых переменных.
- Proxy-переменные `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY` во всех
  вариантах регистра удаляются общим `offline_policy.scrub_proxy_env()` из копии
  child env, из процесса harness/pytest до collection и в каждом тесте.
  Сравнение — по имени ключа без чтения/печати URL, userinfo и credentials;
  helper возвращает только удалённые имена. Удаление NO_PROXY делает окружение
  детерминированным после отключения остальных proxy, а прямой loopback HTTP без
  proxy продолжает работать. Унаследованный proxy на loopback обходил guard через
  разрешённый локальный relay: обход закрыт детерминированным regression
  `tests/security/test_offline_guard.py::test_child_process_inherited_proxy_cannot_reach_relay`
  с собственным loopback relay (счётчик обращений, константный ответ, без
  внешнего forwarding): synthetic proxy env → sanitation → реальный child →
  `http://audit-target.invalid/` блокируется guard, relay получает ноль запросов.
- Тестовые данные и конфигурация направляются в временные каталоги; пользовательский
  data/config-root не создаётся и не изменяется. Для CLI-subprocess и installed smoke
  задавай явные disposable `--config`/`AIMEDIA_CONFIG` и `--data-dir`/`AIMEDIA_DATA_DIR`;
  для `config init` обязательно отдельный `--file` внутри того же temp. Не полагайся
  только на `HOME`/`APPDATA`/`LOCALAPPDATA`: Windows platformdirs может использовать
  системные Known Folders и проигнорировать такую подмену. Проверяй returned init path
  и отсутствие эффектов вне temp; socket/secret guard остаётся обязательным.
  Default Settings discovery tests обязаны подменять `paths.user_settings_file`
  на disposable tmp TOML. Alias-canary — только synthetic env variable/value;
  реальный пользовательский TOML нельзя читать даже для проверки default fallback.
- `uv run --locked --no-env-file` используется во всех проверках: `--locked`
  запрещает молчаливое изменение lockfile, `--no-env-file` отключает загрузку
  `.env`. `--no-env-file` не удаляет уже экспортированные переменные — поэтому
  тестовая изоляция дополнительно очищает окружение.

**Честная граница изоляции.** Покрыты Python-процессы, запущенные тем же
интерпретатором и унаследовавшие `PYTHONPATH`. Произвольный внешний бинарник
(`curl`, `git`, браузер) этим guard не перехватывается — для него нужна отдельная
изоляция уровня ОС, и он не считается покрытым. Системный proxy ОС (например,
настройки реестра Windows) политикой не перехватывается. Портовый allowlist и OS
sandbox не вводятся: они добавляются только при отдельном подтверждённом риске.
Намеренно сконструированный relay в regression доказывает закрытый обход и не
выдаётся за покрытие внешних бинарников.

## Обязательные команды

```bash
uv sync --locked
uv run --locked --no-env-file aimedia --help
uv run --locked --no-env-file aimedia version --json
uv run --locked --no-env-file ruff check .
uv run --locked --no-env-file ruff format --check .
uv run --locked --no-env-file mypy src/aimedia
```

Безопасные команды offline-прогона (focused-регрессии изоляции и precommit-гейт;
сети нет, секреты и proxy удаляет общая policy до collection/child spawn):

```bash
uv --no-config run --locked --offline --no-env-file python -m pytest tests/security/test_offline_guard.py tests/security/test_secret_isolation.py tests/tooling/test_quality_runner.py -m "not live" --strict-markers
UV_OFFLINE=1 uv --no-config run --locked --offline --no-env-file python scripts/quality.py quick --report-dir artifacts/quality/precommit
```

## Конфигурация

- `requires-python = ">=3.12,<3.13"`; базовый интерпретатор — Python 3.12,
  зафиксированный в `.python-version`.
- Build backend — `hatchling` (единственная реализация).
- Ruff: `extend-exclude = ["docs"]` — Markdown плана содержит Python-примеры и не
  является кодом проекта.
- mypy: `strict = true`, `files = ["src/aimedia"]`.
- pytest: `--strict-markers`; неизвестный маркер — ошибка конфигурации.
- pytest: `pythonpath = ["tests/offline"]`, поэтому conftest и тесты видят общую
  политику и без ручной правки `sys.path`; сам conftest всё равно добавляет
  каталог, чтобы работать при прямом запуске.
- CI (`.github/workflows/ci.yml`) повторяет `full` на Windows и Linux offline, без
  секретов и без live-вызовов.
- Только шаг CI, запускающий quality, задаёт `_TYPER_FORCE_DISABLE_TERMINAL=1`:
  установленный Typer иначе считает `GITHUB_ACTIONS`, `FORCE_COLOR` или `PY_COLORS`
  основанием принудительно включить terminal rendering даже для captured stdout.
  Override сохраняет non-TTY контур CLI-проверок; `GITHUB_ACTIONS` не удаляется,
  runtime и assertions не меняются, ANSI из результата не фильтруется. При
  обновлении Typer перепроверь поддержку override и focused bootstrap suite:
  окружение `GITHUB_ACTIONS=true` без override, то же с override и обычное без
  CI/color flags; сохраняй сырые exit codes, включая воспроизведённый failure.

## Границы

- Live-проверки Polza (`tests/live`) не входят в обычные режимы и запускаются
  только по явному разрешению с лимитом. На E01 каталога `tests/live` ещё нет.
- CI и quality-контур не публикуют и не устанавливают пакет в пользовательский
  tool root; изолированная установка wheel — отдельный шаг приёмки.
