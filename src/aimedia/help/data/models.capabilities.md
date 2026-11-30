---
topic: models.capabilities
title: Модели и ограничения
summary: Единый effective Registry для validation/help/JSON
status: stable
related: [image.generate, image.references, getting-started]
---
# Модели

```text
aimedia models list --json
aimedia models show qwen-image-2-1 --json
```

{{models}}

Документированный каталог ≠ live-проверка. Все 12 записей имеют статус
`active`: у всех пяти новых подтверждён production-run source CLI (jobs 195,
199, 200, 201, 202) и спайк-пробы N1–N5. Форма конверта `async:true` закреплена
по проверенной форме проб (LIVE_VERIFIED N1–N5, G2–G3); sync-форма сервером
поддерживается (jobs 193/195), но для production не используется. Снятие флага
experimental — решение владельца 29.11.2026 по evidence живых прогонов
2.5/2.6. Обычный запуск требует только явный выбор модели,
`--allow-experimental` нужен только моделям со статусом experimental.
Проверено живьём — только случаи, явно перечисленные ниже; всё остальное
documented, не проверено. Remote IDs и
параметры Qwen/Gemini взяты из официального public catalog GET 2026-09-30, без авторизации.
MIE count binding подтверждён публичными guide/model Markdown, не live и не MCP catalog.
У Gemini каталог даёт 14 refs, Guide — 8: консервативно используем максимум 8.
Неизвестные ограничения остаются null, никаких придуманных seeds/quality/unitParam.

Опубликованные RUB цены и максимумы — в effective views ниже, из Registry;
это тарифы выбранного MIE, не default/всех upstreams. Для встроенных MIE bindings
adapter отправляет top-level `provider.only=[mie]`, `allow_fallbacks=false` и
`max_price.image` — целочисленный потолок опубликованного effective максимума.
Для этих exact bindings также отправляется top-level boolean `async: true`;
это документированный запрос, не live-проверка async acknowledgement/latency.
При canonical id/object/status ссылка сохраняется до polling; taskId-only или
непригодный ответ остаётся SUBMIT_UNCERTAIN без повторного POST.
Без такого DTO unqualified Gemini выбирает upstream автоматически, включая
токенные тарифы, на которые цены MIE не распространяются. Новых model qualifiers
нет. Это API price filter, не гарантия actual billing, будущей цены, total Job
или бюджета 200 RUB. Фактические usage/cost берутся только из provider billing;
неизвестные списания/reservations остаются неизвестными, не нулём.
Каталог не означает live-приёмку всех режимов; async NOT_LIVE_VERIFIED.
Локальный WebP не native capability.

{{model:qwen-image-2-1}}

{{model:gemini-3-1-flash-image-preview}}

## GPT-5.4 Image 2 MIE: один результат и несколько входных изображений

`gpt-5-4-image-2-mie` использует canonical `openai/gpt-5.4-image-2` с fixed MIE
routing (only=[mie], без fallback) и Media `input.max_images=1`.
Несколько выходных images в одном запросе отложены по прямому решению владельца;
несколько `--image` — входные референсы, не output count.

Включены документированные MIE настройки, prompt и references; значения/лимиты/
цены показаны ниже из Registry. Условные ограничения: auto (в том числе default)
только в 1K; 1:1 недоступно в 4K. Seed/quality и пропорции других upstreams не
принимаются. Не alias GPT Image 2.5/Sunburst. Статус `active`; живых генераций
не было (NOT_LIVE_VERIFIED) — не обещание всех live сценариев.

Цена Registry — metadata выбранного MIE, не обещание actual billing.
Без fixed MIE routing другой upstream может иметь токенную цену. Фактическая
стоимость сохраняется только из ответа provider до download.

{{model:gpt-5-4-image-2-mie}}

## GPT Image 2.5 Sunburst и Flare

Отдельные модели, не aliases GPT-5.4 Image 2. Короткие имена: `sunburst`, `flare`;
`flair` — дополнительный CLI alias Flare, не название модели Polza.
Public catalog/model pages проверены 2026-10-04. Живьём проверен Sunburst:
text-to-image и запросы с 1–6 референсами (живые Jobs 18.10–27.11.2026).
Flare живьём не вызывался — остаётся документированным, не проверенным.
Используются только MIE, один результат и явные defaults из Registry. Для auto
доступно только 1K, для 1:1 недоступно 4K. Quality из обзорного текста Flare не
входит в опубликованный MIE input contract: quality/seed не поддерживаются.

{{model:gpt-image-2-5-sunburst}}

{{model:gpt-image-2-5-flare}}

## GPT Image 2.6 Sunburst и Flare

Отдельные модели с upstream `openai`, не MIE и не aliases 2.5. Короткие имена:
`sunburst-2-6`, `flare-2-6`. Маршрут Media v1 подтверждён живой R0-пробой
29.11.2026 (`aimedia-api-spike-r0`, независимый ревью PASS): exact IDs, pin
`provider.only=[openai]`, `allow_fallbacks=false`, async submit, артефакт
`data[{url}]` на s3.polza.ai без Authorization и точный `usage.cost_rub` в RUB.
Живьём проверено 29.11.2026: text-to-image (P01/P02, job 193 Sunburst) и один
референс (P03 Sunburst, job 194 Flare) через source CLI; GIF text-to-image
подтверждён пробами G2/G3 (LIVE_VERIFIED: настоящая анимация 9 кадров × 200 мс,
loop=0 — бесконечный цикл).
`input.quality=low` принят пробой без echo — применение значений quality не
доказано; `background` отправлялся в job 193 (принят сервером без echo,
применение не подтверждено); `aspect_ratio` и max_images>1 — декларации
каталога 2026-11-29, live не пробовались (продуктовый cap остаётся 1). None = не выбрано:
поле не отправляется, server default не перезаписывается. Тариф — токенный RUB
за миллион (документация каталога), не цена за картинку; фактическая стоимость
только из `usage.cost_rub` ответа, не расчёт по токенам. Гифка с референсом — отказ сервера (LIVE_VERIFIED G1: «Для анимированного GIF
недоступен параметр images»; повтор N19 2026-11-30 — отказ жив, дословно
«Для анимированного GIF недоступен параметр images.», cost-полей не
наблюдалось), поэтому `--native-format gif` с `--image`
отклоняется локально до POST. Кадро-контролы: frame_count/frame_duration_ms
отправлялись в пробу G3 и проигнорированы сервером (пришло 9×200) — кадрами
Polza не управляет, в binding/CLI их нет. Сохранение анимации как есть (все
кадры, durations, loop) проверено offline-тестами (OFFLINE_TESTED); живой
прогон сохранения не выполнялся. Гифка Flare подтверждена N6 (2026-11-30, LIVE_VERIFIED): настоящая анимация
9 кадров × 200 мс, loop=0 (infinite), GIF 512×512, cost 4.1902272. Применение quality/background, `aspect_ratio` и
статичные форматы live не подтверждались. Live-прогон установленного
CLI (T2) — отдельный следующий шаг.

{{model:gpt-image-2-6-sunburst}}

{{model:gpt-image-2-6-flare}}

## Пять новых моделей каталога (LIVE_VERIFIED N1–N5 + production smoke, 2026-11-29)

`seedream-5-5`, `qwen-image-3`, `qwen-image-3-pro`, `flux-3-image`,
`flux-3-image-klein` — задокументированы из публичного каталога Polza 2026-11-29
и подтверждены живыми пробами З (LIVE_VERIFIED N1–N5, 2026-11-29,
`aimedia-api-spike-r0/evidence/`): все completed, PNG, text-to-image без референсов.
Факты проб с точным cost: N1 1K cost 2.7 (= тир 2.70000000), N2 1K cost 3.55104,
N3 1K cost 4.73472 (= тир 4.73472000), N4 явный `768` принят сервером → PNG
1024x576, cost 4.853088 (= тир 4.85308800), N5 1K cost 1.2 (= тир 1.20000000).
Маршрут у всех — Polza Media v1 (`/api/v1/media` и `/api/v1/images/generations`),
upstream не закреплён (production generic payload без provider/пина —
подтверждён resolved_binding в jobs 195/196); форма конверта `async:true`
закреплена волной И3 (jobs 199–202), jobs 195/196 шли sync-формой. GIF/animation ни у одной из пяти не заявлены:
`output_format` без `gif`, параметр `animation` отсутствует. Цены ниже —
published metadata из каталога, не actual billing.

Честные пометки (сведения не полны):

- Production live smoke (волны И/И2/И3, source CLI): S1 seedream-5-5 job 195 (2.7 RUB, sync-форма конверта); jobs 199–202 (generic payload + async:true) — S5' flux-3-image-klein job 199 (1.2 RUB), S2' qwen-image-3 job 200 (3.55104 RUB), S3' qwen-image-3-pro job 201 (4.73472 RUB), S4' flux-3-image job 202 (4.853088 RUB, ЯВНЫЙ 768) — все completed, файлы PNG в live-smoke-20261129. История честно сохранена: sync-форма конверта падала SUBMIT_UNCERTAIN (jobs 196/197, дословно «Provider submit failed», submit_outcome_uncertain stage=submit ~30s); recovery job 196 (`aimedia jobs sync 196`) — исход (б) «Нет известного remote execution для sync»; те два неизвестных списания остаются не нулём (закрыть внешним сверением биллинга).

- Спайк N1–N5 — text-to-image без референсов (факты выше). Факты волн П/П2/П3 (2026-11-30): референсы работают у 4/5 — klein N11 (1.2 ровно, надбавки нет), flux-3-image N10 (4.853088 ровно), seedream N7 (3.78 = 2.70+1.08 — надбавка «+1.08 ₽ за каждый input-файл» ПОДТВЕРЖДЕНА), qwen/image-3 N8 (3.906144 = 3.55104x1.1 — надбавка +10% за ref, в pricing не моделируется); pro N9 — ОТКРЫТЫЙ ФАКТ (job gen_2238536135398658049, открыто, cost unknown не ноль, ожидание ≈5.208192).
- max_images: qwen/image-3 N14, pro N13 и klein N12 — выпуск и списание множатся ровно в N (7.10208=2x3.55104, 9.46944=2x4.73472, 2.4=2x1.2); seedream max_images НЕ поддерживается (N15, HTTP 400 дословно «Модель bytedance/seedream-5-5 не поддерживает параметр max_images.»; HTTP 400 подтверждён, списание — unknown до внешней сверки); flux-3-image — max_images 1..1.
- Тиры: seedream 1.5K (N16: 2.7 ровно, PNG 1536x1536) и flux-3-image 1.5K (N18: 8.28576 ровно, PNG 2048x1152) — LIVE_VERIFIED; klein 4K (N17) — ОТКРЫТЫЙ ФАКТ (job gen_2238537403487490049, открыто, cost unknown не ноль, ожидание ≈4.875); flux-3-image 4K — NOT_LIVE: «дорогой тир 71.85 ₽, не пробован по конверту 100 ₽».
- Вердикт повторов N20/N21 (sync-форма jobs 196/197) — новые прогоны с таймаутом 90 с: completed за 58.021 с / 48.341 с — наблюдение совместимо с латентностью >30 с (58.021/48.341 с при таймауте 90 с); причина сбоёв 29.11 не доказана (эти прогоны не восстанавливают jobs 196/197 и не исключают сбой инфраструктуры). async:true маршрут остаётся закреплённым.
- Seedream 5.5: DEFAULT-тир 15.52500000 и надбавка «+1.08 ₽ за каждый input-файл» (диапазоны 3.78..13.50/5.805..15.525) в плоский формат тарифа НЕ ложатся — НЕ МОДЕЛИРУЕМОЕ ограничение; в Registry только тиры 1K/1.5K=2.70000000 и 2K=4.72500000 без надбавок.
- qwen/image-3: биллинг по факту пробы N2 — списание за output_units = изображения (3551040.00/1M units x 1 = 3.55104 RUB/изображение), НЕ за токены: output_tokens=4175 в расчёте не участвует, input_tokens=25 не списаны; маркировка «1M токенов» в UI каталога неточна.
- flux-3-image: unitParam отсутствует — «не разобрано».
- Значения resolution 768/1.5K входят в каталоги своих моделей и проходят model-declared enum (768 принят сервером — N4); значения вне каталога модели отклоняются до POST.

{{model:seedream-5-5}}

{{model:qwen-image-3}}

{{model:qwen-image-3-pro}}

{{model:flux-3-image}}

{{model:flux-3-image-klein}}
