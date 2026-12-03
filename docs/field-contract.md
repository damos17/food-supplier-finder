# Контракт ответа: поля продукта

Зафиксирован @product, чтобы фронт и бэкенд не ждали друг друга. Этот файл —
описание формы; реализация в `app/fields.py`.

## Форма

```json
{
  "score": 72,
  "score_factors": [
    {"key": "contacts",     "label": "Контакты с источником", "points": 30, "max": 30},
    {"key": "price",        "label": "Цена",                  "points": 24, "max": 24},
    {"key": "min_quantity", "label": "Мин. объём заказа",     "points": 0,  "max": 18},
    {"key": "delivery",     "label": "Условия доставки",      "points": 0,  "max": 12},
    {"key": "region",       "label": "Работает в регионе",    "points": 16, "max": 16}
  ],
  "why_contact": "Есть цена и сертификаты, отвечает по телефону с сайта, работает по Алматы.",
  "certificates": [{"name": "ISO 22000", "source_url": "https://..."}],
  "delivery":       {"text": "Доставка по городу от 50 000 ₸", "source_url": "https://..."},
  "service_region": {"text": "Алматы и область", "source_url": "https://..."}
}
```

## Правила

| Поле | Тип | Правило |
|---|---|---|
| `score` | `int` 0..100 | Сумма `points` из `score_factors`. Считает детерминированный код, LLM не участвует. |
| `score_factors` | массив объектов | Все пять факторов присутствуют всегда. Фактор, по которому данных нет, остаётся с `points: 0` — так видно, чего не хватает. Фактора «сертификаты» нет: ни один источник их не публикует, и он снимал бы со всех одинаковые баллы. |
| `why_contact` | `string \| null` | Пишет LLM, не длиннее 200 символов, только для топ-N. Для остальных и в деградированном режиме — `null`. |
| `certificates` | массив объектов | Пустой массив означает «не указано». У каждого элемента есть `source_url`. |
| `delivery` | объект `\| null` | `{text, source_url}`. |
| `service_region` | объект `\| null` | `{text, source_url}`. |

**Значение без источника не показывается.** `delivery` и `service_region` несут
URL, из которого взяты; у каждого сертификата свой `source_url`. Нет источника —
нет значения.

**Скоринг нельзя нагаллюцинировать.** Он считается кодом по фактически
пришедшим полям, поэтому его можно объяснить проверяющему: видно, за что
начислены баллы.

## Что нужно поправить на фронте

@designer, сверено с `designer/product-fields-v1` и проверено в Node — все три
места дают `[object Object]`, потому что значение приходит объектом, а код
 ждёт строку.

1. **`certificates`** — сейчас `tag.textContent = cert`, то есть элемент
   считается строкой. По контракту это объект `{name, source_url}`.
   Нужно `cert.name`, а `source_url` — ссылкой на источник.

2. **`delivery` и `service_region`** — сейчас `textOrNA(s.delivery)`, то есть
   строка. По контракту это объект `{text, source_url}`. Нужно брать `.text`,
   а `.source_url` показать ссылкой.

3. **`score_factors`** пока не выводится. По контракту это список
   `{key, label, points, max}` — в drawer списком «фактор — N из M».

То же самое в экспорте CSV: `certificates` проходит через `v.join(', ')`, а
`delivery` и `service_region` — через `csvCell()`, который делает
`String(value)`. Итог — три колонки с текстом `[object Object]`.

Минимальная правка в CSV:

```js
if (key === 'certificates' && Array.isArray(v)) {
  v = v.map(c => c && c.name).filter(Boolean).join(', ');
}
if (key === 'delivery' && v && typeof v === 'object') v = v.text || '';
if (key === 'service_region' && v && typeof v === 'object') v = v.text || '';
```

Остальное совпадает: `score` целое 0..100, `why_contact` — строка до 200
символов или `null`, всё null-safe.

## Где поля появляются

Поля — часть объекта поставщика, поэтому они видны в:

* `POST /api/search` → `suppliers[].*`;
* `GET /api/suppliers` → `suppliers[].*`;
* `GET /api/suppliers/{id}` → `supplier.*`.

`why_contact` появляется только там, где есть LLM-вызов (топ-N поиска).
