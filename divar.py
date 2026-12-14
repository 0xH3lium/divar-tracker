"""Divar JSON client (stdlib only). Verified live 2026-12-13, no auth/cookies.

Usage: python3 divar.py [city_id=1] [category=light] [pages=1]
"""
import json, sys, urllib.request, urllib.error, uuid, datetime, time, random

API = "https://api.divar.ir"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
BASE_H = {
    "User-Agent": UA, "Origin": "https://divar.ir",
    "X-Web-Serving-Mode": "desktop", "X-Screen-Size": "1920x1080",
    "X-Standard-Divar-Error": "true", "X-Render-Type": "CSR",
}

def _req(method, url, body=None, extra=None):
    h = dict(BASE_H, **(extra or {}))
    data = json.dumps(body).encode() if body is not None else None
    if data is not None:
        h["Content-Type"] = "application/json"
    r = urllib.request.Request(url, data=data, method=method, headers=h)
    with urllib.request.urlopen(r, timeout=20) as resp:  # HTTPError propagates (404 = gone, 429 = throttled)
        return json.loads(resp.read())

def _now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "000Z"

def _clean(s):
    return str(s or "").replace("\u200f", "").strip()

def fresh_pagination():
    return {"@type": "type.googleapis.com/post_list.PaginationData",
            "last_post_date": _now(), "page": 1, "layer_page": 1,
            "search_uid": str(uuid.uuid4()), "cumulative_widgets_count": 0,
            "viewed_tokens": "",
            "search_bookmark_info": {"search_hash": "", "bookmark_state": {}, "alert_state": {}},
            "first_page_viewed_at": _now(), "pelle_max_score": -1, "filters_hash": ""}

def search_page(category, city_id, pagination):
    """One page of POST /v8/postlist/w/search. Returns (rows, next_pagination).

    Note: the feed can leak neighbouring-city listings despite city_ids —
    row['city'] is the listing's actual city (name); filter on it in analysis.
    Malformed rows are skipped, not fatal.
    """
    body = {
        "request_trigger": "REQUEST_TRIGGER_NORMAL",
        "pagination_data": pagination,
        "disable_recommendation": False,
        "map_state": {"camera_info": {"bbox": {}}},
        "search_data": {
            "form_data": {"data": {"category": {"str": {"value": category}}}},
            "server_payload": {"@type": "type.googleapis.com/widgets.SearchData.ServerPayload",
                               "additional_form_data": {"data": {"sort": {"str": {"value": "sort_date"}}}}},
        },
        "city_ids": [str(city_id)],
        "user_selected_location": {"places": [{"place_id": str(city_id)}]},
        "previous_user_selected_location": {"places": []},
    }
    j = _req("POST", f"{API}/v8/postlist/w/search", body,
             {"Accept": "application/json, text/plain, */*", "Referer": "https://divar.ir/s/tehran/car"})
    rows = []
    for w in j.get("list_widgets", []):
        if w.get("widget_type") != "POST_ROW":
            continue
        d = w.get("data") or {}
        token = d.get("token")
        if not token:
            continue
        web_info = ((d.get("action") or {}).get("payload") or {}).get("web_info") or {}
        rows.append({
            "token": token, "title": d.get("title"),
            "price_raw": d.get("middle_description_text"),
            "top_desc": d.get("top_description_text"),          # e.g. mileage / متراژ
            "bottom_desc": d.get("bottom_description_text"),    # e.g. "نمایشگاه در صادقیه" / "لحظاتی پیش در ..."
            "red_text": d.get("red_text") or "",                # "نردبان شده" = bumped
            "city": web_info.get("city_persian"),               # actual listing city (name)
            "district": web_info.get("district_persian"),
            "image_count": d.get("image_count"),
        })
    return rows, j["pagination"]["data"]

def detail(token):
    """GET /v8/posts-v2/web/{token}. Returns None if 404 (removed/sold proxy)."""
    try:
        return _req("GET", f"{API}/v8/posts-v2/web/{token}", None,
                    {"Accept": "application/json-filled"})
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise

def flatten_detail(j):
    """sections[] widgets (recursing widget_list) -> flat dict. Widget titles are stripped of U+200F."""
    out = {"attributes": {}, "price_raw": None, "title": None, "posted_text": None,
           "city": None, "category": None}
    if j is None:
        return out
    out["city"] = (j.get("city") or {}).get("name")
    out["category"] = j.get("category")
    all_w = []
    def _collect(widgets):
        for w in widgets or []:
            all_w.append(w)
            _collect((w.get("data") or {}).get("widget_list"))
    for sec in j.get("sections", []):
        _collect(sec.get("widgets"))
    for w in all_w:
        d = w.get("data") or {}
        title = _clean(d.get("title"))
        if w.get("widget_type") == "LEGEND_TITLE_ROW":
            out["title"] = d.get("title")
        elif w.get("widget_type") == "GROUP_INFO_ROW":
            for it in d.get("items", []) or []:
                if it.get("title") is not None:
                    out["attributes"][_clean(it["title"])] = it.get("value")
        elif w.get("widget_type") == "UNEXPANDABLE_ROW" and d.get("value"):
            out["attributes"][title] = d["value"]
            if title in ("قیمت پایه", "قیمت"):
                out["price_raw"] = _clean(d["value"])
        elif w.get("widget_type") == "DESCRIPTION_ROW" and "انتشار آگهی" in (d.get("text") or ""):
            out["posted_text"] = d["text"]
    return out

if __name__ == "__main__":
    city = sys.argv[1] if len(sys.argv) > 1 else "1"        # 1 = تهران (places-web.json)
    cat = sys.argv[2] if len(sys.argv) > 2 else "light"     # internal category id
    pages = int(sys.argv[3]) if len(sys.argv) > 3 else 1
    pag, seen = fresh_pagination(), set()
    for p in range(pages):
        rows, pag = search_page(cat, city, pag)
        for r in rows:
            if r["token"] not in seen:
                seen.add(r["token"])
                print(f'p{p+1} {r["token"]} | {(r["title"] or "")[:50]} | {r["price_raw"]} | {r["top_desc"]} | {r["district"]} | red={r["red_text"] or "-"}')
        time.sleep(random.uniform(1, 2))
    print(f"--- {len(seen)} unique tokens")
    tok = next(iter(seen))
    print("detail:", json.dumps(flatten_detail(detail(tok)), ensure_ascii=False)[:900])
    print("bogus detail (expect None):", detail("zzzzzzzz"))
