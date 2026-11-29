# Polza Media v1 — наблюдённый контракт для GPT Image 2.6 (R0-проба, 2026-11-29)

> [!abstract] Назначение записи
> Зафиксировать контракт Polza Media v1, наблюдённый живой R0-пробой для моделей
> `openai/gpt-image-2.6-sunburst` и `openai/gpt-image-2.6-flare`, как принятую
> запись решения для последующей работы (binding-конфиги и production-код).
> Запись обезличена: без секретов, без сырых base64, без личных изображений.
> **Статус:** маршрут подтверждён живой пробой (3 оплаченных POST) и live-smoke
> source CLI (2 POST, раздел 7); применение `input.quality` не доказано;
> installed-smoke (T2) — отдельная будущая задача.

Область: документы [`05-provider-system.md`](../05-provider-system.md) и
[`06-model-registry.md`](../06-model-registry.md), spike-артефакты
`aimedia-api-spike-r0/`. Запись описывает **наблюдённое** поведение API на
2026-11-29, а не обязательство Polza: не наблюдённые в пробе случаи остаются
неизвестными и перечислены в разделе 3.

## 1. Приём маршрута

`POST https://polza.ai/api/v1/media` (HTTP 200) принимает оба exact ID с
фиксированным routing:

- `openai/gpt-image-2.6-sunburst` и `openai/gpt-image-2.6-flare`;
- `provider.only=["openai"]`, `allow_fallbacks:false`, `async:true`;
- конверт submit: `{id, object:"media.generation", status:"pending", created, model}`;
- remote ref: `gen_*` с первой попытки, без fallback-маршрутов
  (`/v1/images/generations`, `/v2/images/generations` не использовались);
- статусы: `pending → processing → completed` (все три наблюдены;
  `failed`/`cancelled` в пробе не встречались);
- терминальный GET `/api/v1/media/{id}`: `data` — **список** `[{"url": ...}]`.
  Это расхождение с документацией Polza, описывающей `data` как dict:
  реализация обязана принимать наблюдённую форму и не полагаться на dict;
- артефакт отдаётся с `s3.polza.ai` (HTTPS, порт 443), GET без `Authorization` —
  200, PNG декодируется Pillow.

## 2. usage-конверт и фактические цены

`usage` терминального ответа:
`{output_units, input_tokens, output_tokens, total_tokens, cost_rub, cost}`.
Cost-поля приходят как JSON-number и разбираются в Decimal без float;
в наблюдённых случаях `cost` и `cost_rub` равны.

| Case | Режим | input_tokens | output_tokens | cost_rub |
|---|---|---|---|---|
| P01 sunburst | t2i, quality=low | 25 | 664 | 2.35652227 |
| P02 flare | t2i, quality=low | 25 | 664 | 2.35652227 |
| P03 sunburst | t2i + 1 base64 reference | 69 | 962 | 3.44608318 |

Фактическая цена одной quality=low text-to-image картинки — ровно
`2.35652227 RUB` у обеих моделей; с одним reference — `3.44608318 RUB`.
Тариф per-million по публичному image-каталогу polza.ai (GET от 29.11.2026,
33 записи, exact-детали): text input `587.808`, image input `940.4928`,
image output `3526.848 ₽/М` — сходится байт-в-байт с P01/P02
(25×587.808 + 664×3526.848 ₽/М = 2.356522272 → серверное округление до 8 знаков).

## 3. Осторожности, обязательные для внедрения

1. **Cost — только из `cost_rub`.** Не вычислять стоимость из токенов: в P03
   billed image-составляющая соответствует 41 токену по `940.4928 ₽/М`
   (25 + 41 + 962 = ровно 3.4460831808), при этом `input_tokens` вырос на 44
   (25→69). Щель 41 ≠ 44 не объясняется наблюдёнными полями.
2. **`created` не immutable.** Терминальное значение `created` позже значения из
   submit при одном и том же `id` (P01: 1795942411→1795942420;
   P02: 1795942503→1795942506; P03: 1795942511→1795942523) и ≈ времени
   завершения генерации. Не строить схему на предположении immutable creation
   time.
3. **Не документировать mapping `quality` → стоимость.** `input.quality="low"`
   принят без ошибки и без echo/warning в ответе, но фактическое применение
   (влияние на цену/выход) не доказано — сравнительного case low/high не было.
4. **`aspect_ratio` и форматы в live не пробовались.** Наблюдены только дефолт
   1536×1024 у plain prompt и наследование квадратных пропорций (1254×1254) от
   синтетического квадратного reference. Параметры управления пропорциями и
   native-форматами не подтверждены.
5. `failed`/`cancelled`-payload, тела 4xx-отказов `/v1/media` и поведение cost при
   неудаче не наблюдены — консервативная обработка ошибок и инварианты
   `SUBMIT_UNCERTAIN` из `05` не ослабляются.

## 4. Пропущенные cases

- **P04 (flare + reference) — пропущен сознательно:** его единственный вопрос
  (reference на Flare) зарезервирован планом для финального CLI smoke;
  дублировать его платным POST в R0 не стали. Настоящий пункт — durable-фиксация
  причины пропуска, которой не хватало в `decision_log` пробы
  (`ledger.json` содержит только `get_only_resume_no_post` для P01).
- Инцидент P01: первый polling GET ушёл без `Authorization` → HTTP 401; POST был
  принят, второй POST для P01 не выполнялся — восстановление выполнено GET-only
  (`--resume-get` известного remote ref), бюджет не пострадал.

## 5. Состояние бюджета

- Потрачено 3 из 4 разрешённых POST на запуск пробы; всего на итерацию
  20 POST, из них 2 зарезервированы для финального CLI (R0 ≤ 18).
- Остаток: итерация 17 из 20; R0-остаток 15.
- Суммарный actual cost: `8.15912772 RUB` (точные Decimal-строки, без float).
- Потолок `USD 10.00` не затронут; unknown-cost попыток: 0.

## 6. Provenance

- Публичные GET polza.ai от 29.11.2026: image-каталог (33 записи, exact-детали
  моделей), OpenAPI paths.
- Spike-evidence: `aimedia-api-spike-r0/cases.json`,
  `aimedia-api-spike-r0/ledger.json`,
  `aimedia-api-spike-r0/evidence/case-P0{1,2,3}.json` (+ PNG-артефакты и
  `P03-reference.png` — синтетический, без личных изображений).
- Независимый read-only ревью пробы: вердикт **PASS** от 29.11.2026; его notes
  (щель 41≠44, дрейф `created`, недоказанность quality) включены в раздел 3.

## 7. Live CLI smoke (W1c, 2026-11-29)

Оба зарезервированных POST потрачены живыми прогонами source CLI (installed-
smoke T2 остаётся отдельной будущей задачей). Evidence:
`aimedia-api-spike-r0/evidence/cli-smoke-P0{5,6}.json`, `job19{3,4}.json`.

| Job | Case | Вход | Submit→completed | cost_rub | usage (int) |
|---|---|---|---|---|---|
| 193 | P05 Sunburst t2i | quality=low, background=opaque | ~13.3 с | 2.35299542 | 19/664/683 |
| 194 | P06 Flare + 1 reference | quality=low | ~8.5 с | 3.44431976 | 66/962/1028 |

- Production payload 2.6 — включая `input.max_images:1` и `input.background`
  — принят без echo/warnings: это уровень приёма payload, применение
  quality/background не доказано (сравнительного case нет).
- P05 сходится с токенным тарифом байт-в-байт:
  19×587.808 + 664×3526.848 ₽/М = 2.352995424 → 2.35299542.
- Осторожность 1 подтверждена повторно: billed-разложение P06 —
  22×587.808 + 41×940.4928 + 962×3526.848 ₽/М = 3.44431976, при этом
  `input_tokens` 66 (image-прирост 44 против billed 41). Щель 41 ≠ 44
  воспроизводится — расчёт cost из токенов остаётся запрещён.
- Тонкий L1-срез виден вживую: `jobs show` отдаёт счётчики
  input_tokens/output_tokens/total_tokens как int.
- Артефакты byte-verified (интегратор, вне R0-evidence): Pillow-декодирование
  OK; `outputs/193/result.png` 1426770 байт; `outputs/194/result.png`
  2067343 байта.
- Вопрос P04 (reference на Flare) закрыт живым прогоном job 194.

Итоговый бюджет итерации: 5 из 20 POST (R0 3 + smoke 2), суммарный actual
cost **13.95644290 RUB** (8.15912772 + 2.35299542 + 3.44431976), unknown-cost
попыток 0, остаток 15 POST; USD-потолок не затронут.

## 8. Гиф-проба (F1-GIF, 2026-11-29, решение владельца)

Выполнена досрочно по слову владельца (план ставил её после installed-smoke); спайк-лейн,
2 POST. Evidence: `aimedia-api-spike-r0/evidence/case-G{1,2}.json`, `G2-image-1.gif`.

| Case | Вход | Итог | cost_rub |
|---|---|---|---|
| G1 Sunburst + reference | animation=true, output_format=gif, quality=low | submit 200 accepted → terminal failed: BAD_REQUEST «Для анимированного GIF недоступен параметр images» | unknown (не ноль) |
| G2 Sunburst text-only | animation=true, output_format=gif, quality=low | completed; настоящий анимированный GIF | 4.16168064 |

- **Гифка живьём подтверждена для 2.6 text-to-image у Polza**: GIF 512×512,
  is_animated=true, **9 кадров × 200 мс**, loop=0 (бесконечный), пиксели кадров
  различаются, Pillow-декодирование OK, 873856 байт. Наблюдённые дефолты кадров
  совпадают с родными дефолтами OpenAI Image API; управление кадрами через Polza
  не заявлено и не пробовалось — считать неизвестным.
- **Гифка + reference запрещена сервером Media v1**: payload принят на submit,
  отказ приходит терминальным BAD_REQUEST — ограничение провайдера, не дефект
  интеграции; срез F1-GIF строится как text-to-image native-bytes без референсов.
- Стоимость: 4.16 ₽ против ~2.35 ₽ у статичных t2i quality=low — анимация дороже;
  точный тариф кадро-генерации из одного случая не выводится.
- OpenRouter для 2.6 GIF не объявляет (PNG/JPEG/WebP по проверке плана) — гифки на
  этом маршруте полза-эксклюзивны.
- Бюджет после пробы: probe-lane 5 из 18 POST + 2 CLI-POST = **7 из 20 итерации,
  остаток 13**; известные суммы 12.32080836 (probe) + 5.79931518 (CLI) = 18.12012354
  RUB; G1 cost unknown; USD-потолок не затронут.
