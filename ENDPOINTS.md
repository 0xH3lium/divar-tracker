# Divar JSON endpoints — mapped & verified live 2026-12-13

Base: `https://api.divar.ir` — **no auth, no cookies needed** (plain Python `urllib` works).
Required headers: `User-Agent: Mozilla/5.0 …Chrome/120…`, `Origin: https://divar.ir`,
`X-Web-Serving-Mode: desktop`, `X-Screen-Size: 1920x1080`, `X-Render-Type: CSR`,
`X-Standard-Divar-Error: true`. Pi-friendly: stdlib only, no browser.

## 1. Search / feed (Discovery + bump detection)

```
POST https://api.divar.ir/v8/postlist/w/search
```

Body:
```json
{
  "request_trigger": "REQUEST_TRIGGER_NORMAL",
  "pagination_data": { …see below… },
  "disable_recommendation": false,
  "map_state": {"camera_info": {"bbox": {}}},
  "search_data": {
    "form_data": {"data": {"category": {"str": {"value": "light"}}}},
    "server_payload": {"@type": "type.googleapis.com/widgets.SearchData.ServerPayload",
      "additional_form_data": {"data": {"sort": {"str": {"value": "sort_date"}}}}}
  },
  "city_ids": ["1"],
  "user_selected_location": {"places": [{"place_id": "1"}]},
  "previous_user_selected_location": {"places": []}
}
```

`pagination_data` for page 1 (verified: server accepts a fabricated one, no SSR bootstrap needed):
```json
{"@type": "type.googleapis.com/post_list.PaginationData",
 "last_post_date": "<now, e.g. 2026-12-13T09:06:18.806671000Z>",  // must end in Z, nanosecond-ish precision; empty string → 400
 "page": 1, "layer_page": 1,
 "search_uid": "<any uuid4>",
 "cumulative_widgets_count": 0, "viewed_tokens": "",
 "search_bookmark_info": {"search_hash": "", "bookmark_state": {}, "alert_state": {}},
 "first_page_viewed_at": "<now Z>", "pelle_max_score": -1, "filters_hash": ""}
```

Pagination: response `pagination.data` is the cursor for the next page — pass it back
verbatim; **the server itself increments `page`/`layer_page`** in the returned data
(verified live 2026-12-14: 1→2→3…). The sibling key is `pagination.has_next_page`
(not `has_more`) — when false, stop. `viewed_tokens` is base64(gzip("token,token,…"))
of tokens already served (server-generated, just echo it). ~24 POST_ROW widgets/page,
sorted by `sort_date` desc (newest / bumped first). `disable_recommendation: true`
was measured identical to false for city leakage (45 Tehran / 3 leaked of 48 both
ways) — leakage is server-side in the city query itself, filter on the row's actual
city in the tracker.

Response row (`list_widgets[]` where `widget_type == "POST_ROW"`, data = PostRowData):
- `token`, `title`
- `middle_description_text` = price raw ("۱,۷۵۵,۰۰۰,۰۰۰ تومان" / "توافقی")
- `top_description_text` = mileage / متراژ line
- `bottom_description_text` = "نمایشگاه در صادقیه" (dealer!) or "لحظاتی پیش در علم و صنعت"
- `red_text` = `"نردبان شده"` when bumped (empty otherwise) — the نردبان signal, free in feed
- `action.payload.web_info.{city_persian, district_persian}`
- `image_count`

Old endpoint `GET|POST /v8/web-search/{city}/{cat}` → **503 "no healthy upstream" (dead)**. Don't use.

## 2. Detail (Enrichment + lifecycle re-check)

```
GET https://api.divar.ir/v8/posts-v2/web/{token}
Accept: application/json-filled
```
(`?tracker_session_id=<search_uid>_<token>_N` is sent by web, not required.)

Response: `{sections[], share, seo, contact, city{name,…}, category}`. Widgets:
- `LEGEND_TITLE_ROW.data.title` — title
- `DESCRIPTION_ROW` (first in DESCRIPTION section) — seller text; one in TITLE section contains `انتشار آگهی: …` / `آخرین به‌روزرسانی: …` (posted/updated, Persian text)
- `GROUP_INFO_ROW.data.items[]` — `{title, value}` pairs (کارکرد, مدل, رنگ, …)
- `UNEXPANDABLE_ROW.data.{title,value}` — scalar attributes; **price row title is `قیمت پایه`** (value may have U+200F prefix — strip it, and strip U+200F from every stored value)
- `SCORE_ROW.data.{title,descriptive_score}` in LIST_DATA after the `ارزیابی فروشنده` section title — **condition**: موتور / وضعیت شاسی‌ها / بدنه / گیربکس, score is Persian text (`سالم`, `سالم و بی‌خط و خش`, `تعیین‌نشده`, …)
- `SELECTOR_ROW` «سایر ویژگی‌ها و امکانات» — `data.action.payload.modal_page.widget_list[]` embeds extra feature rows (e.g. معاینه فنی) inline; no extra request needed. Flatteners must recurse into modal-page widget lists, not just `data.widget_list`.
- `IMAGE_CAROUSEL.data.items[].image.url`
- `contact.*` — encrypted-chat fields only; never call these (PII/phone is behind auth anyway)

Gone listing → **HTTP 404**, body `{"code":5,"message":"آگهی یافت نشد"}` — this is the sold/withdrawn proxy.
No explicit `is_business` flag found in detail; use feed `bottom_description_text` starting with `نمایشگاه` as dealer proxy.

## 3. Category & city ids

- **Cities**: `GET https://map.divarcdn.com/places-web.json` → list of `{id, name, slug, parent, type}`. تهران: id `1`, slug `tehran`; مشهد `3`, کرج `2`, شیراز `6`, اصفهان `4`, تبریز `5`, اهواز `7`; کل ایران id `715` slug `iran`.
- **Categories**: API wants the *internal* id, not the URL slug. URL `/s/tehran/car` → internal `light` (خودرو سواری و وانت); parents: `vehicles` → `cars` → `light` (from detail BREADCRUMB widgets). Mapping file: `GET https://s100.divarcdn.com/static/public/search/filters-config.json` → `category_values_to_slugs` (internal → URL slug, e.g. `"apartment-sell": "buy-apartment"`, `"cars": "auto"`). Practical approach: hardcode the internal id per target category, verified once via a detail breadcrumb.
- Filters: additional `form_data.data` entries are protobuf-JSON typed values, e.g. `{"str": {"value": …}}`, `{"repeated_string": {"value": […]}}` — discover per-filter from the web UI if needed later.

## 4. SSR fallback (only if API changes)

`GET https://divar.ir/s/{city}/{slug}` returns full SSR HTML with the same widgets embedded
(post cards + `"pagination":{"hasMore":…,"data":{…}}` JSON). Works, but 800KB/page — API is strictly better.

## Collector lifecycle (from this map)

1. **Discovery**: poll `postlist/w/search` page 1–2 every few minutes per (category, city); new token → insert `listings`; token reappearing with `red_text=نردبان شده` after being seen before → `bumped` event. Dedup by token.
2. **Enrichment**: `posts-v2/web/{token}` once per new token.
3. **Lifecycle**: re-GET detail for active tokens ~daily → 404 = `removed` (days-on-market = disappeared − first_seen; <~10d ≈ sold, ~30d ≈ expired); price row changed → `price_change` event.

Client: `divar.py` (stdlib only, live-verified). Collector: `tracker.py` (SQLite WAL, built & smoke-tested):

```
python3 tracker.py init
python3 tracker.py run --pages 2 --enrich 50 --recheck 50     # one cycle: discovery + enrich new + recheck due
python3 tracker.py daemon --interval 300 ...                  # 24/7 loop (see divar-tracker.service)
python3 tracker.py status
```

Events recorded: `price_change` (feed or detail price moved, incl. توافقی↔numeric), `bumped` (first seen already نردبان, red_text transition '' → نردبان, or `آخرین نردبان` in posted_text advancing between detail fetches — other red badges like فوری are not bumps), `removed` (detail 404), `relisted`. Note the feed leaks listings from other cities (even distant ones) into a city query — for a known target city id the tracker skips rows whose actual city differs (counted as `leaked_skipped`); `listings.city` always stores each listing's actual city. `posted_at`/`last_bump_at` are parsed from the Jalali `انتشار آگهی`/`آخرین نردبان` lines to UTC. Tests: `python3 -m unittest discover -s tests`.
