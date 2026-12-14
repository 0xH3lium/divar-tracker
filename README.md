# divar-tracker

24/7 Divar market tracker for Raspberry Pi: poll the JSON feed, enrich new
listings once, recheck lifecycle (price changes, نردبان bumps, 404 = sold proxy).
Stdlib-only Python + SQLite (WAL). No auth, no browser.

- `ENDPOINTS.md` — mapped & live-verified Divar JSON endpoints (search, detail, pagination, ids)
- `divar.py` — minimal client: `search_page()`, `detail()`, `flatten_detail()`
- `tracker.py` — collector: `init | run | daemon | status`
- `divar-tracker.service` — systemd unit template (prefer USB SSD for `divar.db` on Pi)

```bash
python3 tracker.py init
python3 tracker.py run --pages 6 --enrich 80 --recheck 100 --recheck-hours 72
python3 tracker.py daemon --interval 300 --pages 6 --enrich 80 --recheck 100 --recheck-hours 72 --cat light --city 1
```

Cities: `1` = تهران, `2` = کرج, `762` = مراغه — repeat `--city` (or comma-separate) for multi-target tracking in one process/DB; category `light` = خودرو سواری و وانت. See `ENDPOINTS.md` for ids.

Listings store feed fields (top/bottom desc, image_count), detail fields incl.
condition `SCORE_ROW`s (موتور/شاسی/بدنه) and seller description, Jalali parsed
`posted_at`/`last_bump_at` (UTC), `price_suspect` + `flags` (voucher/
installment/suspect_price) quality markers, and target scoping
(`target_cat`/`target_city`) so enrich/recheck stay within one target.
