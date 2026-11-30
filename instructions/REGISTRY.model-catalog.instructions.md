---
applyTo: "src/aimedia/registry/**, tests/contracts/**, tests/unit/test_registry_*.py, tests/security/test_registry_data_only.py"
name: "REGISTRY.ModelCatalog"
description: "Читай при изменении src/aimedia/registry или его тестов: строгая data-only загрузка YAML, alias/effective resolution, provider override, единый источник допустимых значений для validation и help/JSON, происхождение сведений (documented vs live_verified), безопасные события Registry и lifecycle-статусы production bindings (active/experimental)."
---

# REGISTRY — Model Registry (E03, C05)

Эта инструкция фиксирует **реализованный на E03** контракт каталога моделей.
План-источники — `docs/plans/06-model-registry.md`,
`docs/plans/04-cli-contract.md`, `docs/plans/logging-contract.md`,
`docs/plans/README.md` (E03); принятые развилки —
`docs/plans/decisions/implementation-baseline.md` (D06, D07, D08, D16).

## Граница пакета

`src/aimedia/registry/` — инфраструктурный слой над декларативными YAML-данными.
Он offline: не ходит в сеть, не знает provider config (ключи, base URL, timeout),
не содержит Typer/Rich и не выполняет HTTP. Домен (`aimedia.domain`) остаётся
IO-free и не зависит от Registry; проверяет `tests/architecture/test_dependencies.py`.

- `loader.py` — строгий data-only разбор: разрешены только скалярные теги ядра,
  запрещены `%TAG`/`!!python/...` и дублирующиеся ключи; одна модель — один
  документ; поддерживаются `schema_version` 1 и 2, неизвестная версия — явная
  ошибка, а не permissive fallback.
- `models.py` — неизменяемые DTO (`frozen=True`, `extra="forbid"`). Schema v2
  (M1): запись хранит только identity (`model_id`/`name`/`family`/`aliases`/
  `docs`), а полное effective описание маршрута — в `providers.<provider_id>`:
  `remote_model_id`, `api_family`/`upstream`, route-specific status,
  capabilities/inputs/outputs/parameters, verification, billing-метаданные и
  pricing. Между bindings не наследуются ограничения и цены.
- `compat.py` — нормализация записей v1 в полные bindings v2: сначала строгая
  валидация существующей схемой v1, затем прежние `parameter_overrides` с
  прежним запретом расширения (`InvalidProviderOverrideError`); offline, файл не
  изменяется. Route classification явная и замкнутая: пять известных bundled
  Polza records получают fixed-MIE маршрут (`upstream: mie`) явно, произвольный
  старый Polza ID не становится MIE-моделью и сохраняет automatic routing
  (`upstream: null`), неизвестный provider остаётся читаемыми данными без
  выдуманного adapter (`api_family: null`).
- `resolver.py` — alias → canonical ID и построение `EffectiveModelDefinition` из
  identity записи и **полного выбранного binding**; данные другого provider не
  смешиваются, общий status по случайному binding не вычисляется.
- `validator.py` — `validate_model_request` проверяет request против уже
  построенной effective definition и возвращает её же adapter'у. MIE-условия
  GPT-моделей проверяют явный fixed-MIE route (api_family+upstream), а не
  `provider_id`; допустимые значения `quality` берутся из effective
  `ParameterSpec` (Media DTO задаёт строку; второй глобальный enum
  `basic/medium/high` удалён вместе с generic «max_images ≤ 6»).
  `max_images` участвует в запросе только при объявлении параметра в effective
  binding; legacy-запись без параметра не получает значение по умолчанию от
  mapper.
- `views.py` — публичное представление (`build_model_view`/`build_model_list`/
  `render_model_help`) для будущих `models show/list` (E09). `build_model_list`
  принимает optional `provider_id`: без аргумента допустима только запись с ровно
  одним binding, несколько bindings требуют явного provider
  (`ProviderRequiredError`); статус сводки берётся из выбранного binding.
- `events.py` — безопасные события application-границы.
- `builtin.py` + `data/` — встроенный каталог как package resource.

## Единый источник допустимых значений 🔒

Help, JSON и validation читают **один и тот же** `EffectiveModelDefinition`.
Второй таблицы допустимых значений (hardcoded список в CLI/help) быть не должно:
изменение provider override обязано согласованно менять и проверку, и рендер.
Проверяется `tests/contracts/test_model_views.py` (E03, «Изменение Registry меняет
validation и model JSON согласованно»).

Неизвестное ограничение остаётся `null` (`None`) и не превращается в придуманное
число: из известной границы `None` не следует ни «ноль», ни «без ограничений».

Локальный конечный формат (`final_format`, включая WebP из локального processing)
**не** объявляется native-возможностью модели: provider output и локальная
конвертация разделены (D08, `06-model-registry.md`, «Output format: provider vs
local»). View не показывает `webp` там, где модель документирует только `png`/`jpeg`.

## Происхождение сведений: documented vs live_verified 🕒

Наличие YAML-записи **не** означает проверенную поддержку модели (D16).
Registry v0.1 различает только:

- `documented` — запись с `verification.checked_at` и `verification.source`;
- `unverified` — запись без провенанса (`ProvenanceStatus.UNVERIFIED`).

Статус `live_verified` (подтверждение реальным вызовом provider) в схеме v0.1
**отсутствует и не выдумывается**: для него нужны отдельные live-evidence
(release-scope, R04), а не запись в каталоге. Не добавляй это значение, пока не
появится источник, отличающий «есть в Registry» от «проверена живым вызовом».

**Lifecycle-статус binding (`ModelStatus`) не равен provenance и route-specific
(M1): status живёт внутри binding, а общий по записи не вычисляется.**
Снятие `experimental` (волна W3, решение владельца 2026-11-29) — снятие обязательного
флага `--allow-experimental`, а не заявление live-поддержки. Утверждения о живой
проверке допустимы только по словарю evidence плана (`DOCUMENTED` /
`OFFLINE_TESTED` / `LIVE_VERIFIED`) **с указанием проверенных случаев**;
непроверённые комбинации параметров остаются «документировано, не проверено».

## Встроенный каталог и реальные данные 🚧

- Production YAML (`src/aimedia/registry/data/`, package resource) содержит только
  записи с **authoritative** источником: exact `remote_model_id`, лимиты и
  capabilities подтверждены публичной документацией; к записи приложены
  `verification.source` и дата.
- Демонстрационные ID из `docs/plans/01`–`09` (`seedream-5-pro`,
  `gpt-image-2.5`, `qwen-image-2.1`, `some/provider/model`) — **условные**: они не
  переносятся в production каталог без проверки.
- На E03 каталог был пуст. После authoritative public catalog GET добавлены только
  `qwen/image-2.1` и `google/gemini-3.1-flash-image-preview`, с источником/датой,
  без live_verified claims; изначально experimental с обязательным
  `--allow-experimental`. С 2026-11-29 (волна W3, решение владельца по evidence
  живых прогонов 2.5/2.6) существующие семь записей — **active**: флаг нужен только
  моделям со статусом experimental, гейт в `bootstrap.prepare_provider`
  сохраняется для будущих experimental-моделей. Волна Ж/Ж2 (refresh-new5 + живые
  пробы З, 2026-11-29) добавила пять записей schema v2 (`seedream-5-5`,
  `qwen-image-3`, `qwen-image-3-pro`, `flux-3-image`, `flux-3-image-klein`) — все
  12 записей **active**; пять новых подтверждены LIVE_VERIFIED N1–N5
  (text-to-image без референсов: cost 2.7/3.55104/4.73472/4.853088/1.2 RUB) и
  слоем N6–N21 (2026-11-30: refs 4/5 live + pro N9 — открытый факт, 1.5K live,
  klein 4K — открыт). Факт max_images seedream (N15, 2026-11-30): сервер
  отклоняет max_images=2 дословно «Модель bytedance/seedream-5-5 не поддерживает
  параметр max_images.» (HTTP 400 подтверждён; списание — unknown до внешней
  сверки) — параметр в записи не заявлен,
  adapter его не отправляет. Живых генераций прежних
  `qwen/image-2.1` и Gemini нет.
  Gemini refs консервативно ≤8 (Guide), несмотря на catalog 14. Missing unit
  parameter не выдумывается, >1 output отклоняется adapter до POST. Синтетические
  IDs остаются только в tests.
- `gpt-5-4-image-2-mie` → canonical `openai/gpt-5.4-image-2`, fixed MIE only
  в adapter; статус active (W3), живых генераций не было (NOT_LIVE_VERIFIED в
  verification). По прямому решению CN-05 включены все
  документированные MIE настройки: enum/defaults и exact Decimal pricing в одном
  YAML, prompt≤5000 и images≤16 с PNG/JPEG/WebP через inputs/capabilities. Max byte
  size неизвестен; не выдумывать его. Новое max_images min=max=default=1,
  multiple_outputs=false. Ни seed/quality, ни extra ratios другого upstream не
  объявляются из common DTO. Registry Qwen/Gemini не меняются.
- `validator._validate_gpt_mie_settings` — маленькое exact Polza/canonical GPT
  правило для GPT-5.4 Image 2 и GPT Image 2.5 Sunburst/Flare из model pages:
  auto (omitted берётся из effective default) только 1K,
  1:1 недопустимо в 4K. Это три исключённых пары из документированных enums,
  не generic conditional DSL/schema/новый framework. Остальные 15 пар GPT-5.4 и по 36 пар Sunburst/Flare
  проходят через тот же public validation и adapter до одного POST.
  Изменение этого устойчивого правила требует источника и contract/CLI regressions.
  Старые multi-output Job snapshots/GET-only recovery не проверяются по новому
  count cap и не мигрируют. Generic processing нескольких artifacts сохраняется.
- `CatalogPricing` — typed exact Decimal metadata с двумя строго разделёнными
  группами: `by_resolution` (RUB за картинку для **выбранного MIE**, прежние пять
  builtins) и `per_million` (RUB за миллион токенов; только документированные
  ключи `prompt/completion/image_input/image_output_per_million`). Группа не
  выводится из другой; хотя бы одна обязательна; `published_max` определён только
  для `by_resolution` и не выдумывается для токенного тарифа. Опубликованный
  максимум вычисляется из текущих tiers. Для пяти exact builtins Python adapter использует ceiling этого effective
  максимума как top-level ProviderDto.max_price.image с only=[mie]/fallbacks=false
  (owner — [PROVIDER.polza-media](PROVIDER.polza-media.instructions.md)); YAML schema,
  IDs и tiers не меняются. Missing/non-RUB/unusable pricing закрывается до HTTP.
  Unqualified Gemini автоматический без DTO: его token-priced upstreams этими
  ценами не ограничены. Price filter не гарантия будущей цены/total/бюджета и не
  actual billing; unknown reservations не превращаются в zero. View/help читают
  те же pricing/limits effective definition; live support не заявляется.
- GPT Image 2.6 — отдельные `gpt-image-2-6-sunburst` / `gpt-image-2-6-flare` →
  `openai/gpt-image-2.6-sunburst` / `openai/gpt-image-2.6-flare`, upstream
  **openai, не MIE**; aliases ровно `sunburst-2-6` / `flare-2-6` (2.5-алиасы не
  трогаются). Маршрут Media v1 подтверждён живой R0-пробой 29.11.2026
  (`aimedia-api-spike-r0`, ревью PASS): exact IDs, pin, async, `data[{url}]` на
  s3.polza.ai, точный `cost_rub`. Статус active (W3); живьём проверено 29.11.2026:
  text-to-image (P01/P02, job 193 Sunburst), один референс (P03 Sunburst,
  job 194 Flare) и GIF text-to-image (G2/G3, Sunburst, LIVE_VERIFIED: настоящая
  анимация 9 кадров × 200 мс, loop=0); gif+reference отклонён сервером (G1,
  LIVE_VERIFIED отказа «Для анимированного GIF недоступен параметр images»).
  Кадро-контролы: `frame_count`/`frame_duration_ms` отправлялись в G3 и были
  проигнорированы (пришло 9×200) — в binding/CLI они не включаются, фиксируются
  только документально; у Flare гифка live не пробовалась (documented).
  `input.quality=low` принят пробой **без echo** —
  применение значений не доказано; `background`/`aspect_ratio` (15 значений,
  включая вне archived-DTO) — декларации каталога, live не пробовались. Оба
  controls опциональны без неявного default: None — поле не отправляется, server
  default не перезаписывается. Native-выход F1-GIF объявлен теми же bindings:
  `output_format` enum `[png, jpeg, webp, gif]` и `animation: boolean default
  false` (каталог 2.6, public GET 2026-11-29) — оба опциональны без неявного
  default; `animation` проверяется `_validate_boolean_parameter`, `output_format`
  сверяется с enum модели (model-declared enum поверх archived-снапшота схемы;
  с Ж2 то же правило покрывает `resolution` — каталоговые тиры 768/1.5K уходят в
  wire дословно, 768 принят сервером LIVE_VERIFIED N4; вне каталога модели —
  отказ до POST).
  Гиф-ветка отправляет ровно wire-поля проб G2/G3 (`output_format=gif`,
  `animation=true`) плюс production `max_images=1`; гифка+images — локальный
  отказ до POST (`_validate_animated_gif_inputs`, только маршрут Polza Media v1).
  Лимит prompt каталогом 2.6 не объявлен:
  `max_chars` отсутствует (`None`), 20000 не подставляется. Тариф — только
  `per_million`-ставки (documentation, источник и дата в verification);
  MIE price-filter к этим маршрутам не применяется. Допустимые значения
  quality/background/aspect_ratio/output_format для 2.6 берутся из enum
  `ParameterSpec` модели; у MIE-моделей quality/background по-прежнему не заявлены.
  Регрессии — `tests/contracts/test_gpt26_bindings.py`.
- GPT Image 2.5 — отдельные `gpt-image-2-5-sunburst` / `gpt-image-2-5-flare` →
  `openai/gpt-image-2.5-sunburst` / `openai/gpt-image-2.5-flare`, fixed MIE,
  documented; статус active (W3). Живые генерации Sunburst (text-to-image и
  1–6 референсов) выполнялись 10–11.2026; Flare живьём не вызывался. Aliases `sunburst`, `flare`, `flair` не меняют wire ID.
  Public catalog задаёт prompt≤20000, refs≤16 и расширенные ratios; YAML — источник
  enums/цен. Required 1K/auto передаются явно (не upstream price default11).
  Quality из marketing текста Flare не является input-контрактом MIE. Новые модели
  не расширяют старый GPT-5.4 binding и не доказывают live поддержку.
- Загрузка встроенного каталога идёт через `importlib.resources`
  (`builtin_registry_dir`), а не через относительный путь: loader не должен
  зависеть от текущей рабочей директории.

## Историческая воспроизводимость 📚

Удаление модели из текущего Registry не ломает чтение старого Job: история хранит
snapshot `model_id`/`remote_model_id`/provider, поэтому `jobs show` читается из
сохранённых данных **без** обращения к resolver'у
(`06-model-registry.md`, «Историческая воспроизводимость»). Проверяется тестом
сериализации Job против пустого каталога.

## Диагностические события 📜

Application-граница логирует (необязательный `EventLogger`, чистые функции без
логгера молчат):

- `registry_loaded` — `count` и детерминированный `digest` данных; **без путей**
  файлов Registry (digest считается по сериализованным записям, порядок не влияет);
- `model_resolved` — `model_id`/`requested_model`/`provider_id`/`remote_model_id`;
- `model_validation_failed` — только `code` и `parameter`, **без** prompt,
  содержимого изображений и путей источников.

Границы полей — в `docs/plans/logging-contract.md`. Новые детали события не
добавляй, не расширив сначала контракт логирования.

## Обязательные проверки

- `tests/unit/test_registry_loader.py`, `tests/security/test_registry_data_only.py` —
  строгость и безопасность разбора YAML.
- `tests/unit/test_model_resolution.py`, `tests/unit/test_model_validation.py` —
  alias/override/валидация; недопустимый request останавливается до submit.
- `tests/contracts/test_model_views.py` — единый источник значений для view/help/JSON.
- `tests/unit/test_registry_events.py` — безопасность и детерминированность событий.
- `tests/unit/test_serialization.py` — историческая воспроизводимость Job.
- `tests/unit/test_registry_loader.py` — строгие группы `CatalogPricing`
  (per_million без by_resolution, unknown/empty/negative — отказ).

CLI-команды `models list/show` используют эти views; owner —
[CLI.public-image](CLI.public-image.instructions.md). Help dynamic blocks —
[HELP.atomic-resources](HELP.atomic-resources.instructions.md).
