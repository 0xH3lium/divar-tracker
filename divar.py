"""Divar JSON client (stdlib only). Verified live 2026-12-13, no auth/cookies.

Usage: python3 divar.py [city_id=1] [category=light] [pages=1]
"""
import gzip, http.client, io, json, sys, urllib.request, urllib.error, urllib.parse, uuid, datetime, time, random

API = "https://api.divar.ir"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
BASE_H = {
    "User-Agent": UA, "Origin": "https://divar.ir",
    "X-Web-Serving-Mode": "desktop", "X-Screen-Size": "1920x1080",
    "X-Standard-Divar-Error": "true", "X-Render-Type": "CSR",
    "Accept-Encoding": "gzip", "Connection": "keep-alive",
}
_CONNS = {}  # host -> persistent HTTPSConnection (single-threaded collector)

def _req(method, url, body=None, extra=None):
    """JSON request over a persistent gzip connection. HTTPError propagates
    (404 = gone, 429 = throttled); a stale keep-alive connection is retried once."""
    h = dict(BASE_H, **(extra or {}))
    data = json.dumps(body).encode() if body is not None else None
    if data is not None:
        h["Content-Type"] = "application/json"
    u = urllib.parse.urlparse(url)
    path = u.path + (("?" + u.query) if u.query else "")
    for attempt in (0, 1):
        conn = _CONNS.get(u.netloc)
        try:
            if conn is None:
                conn = http.client.HTTPSConnection(u.netloc, timeout=20)
                _CONNS[u.netloc] = conn
            conn.request(method, path, body=data, headers=h)
            resp = conn.getresponse()
            raw = resp.read()
            if resp.getheader("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            if resp.status >= 400:
                raise urllib.error.HTTPError(url, resp.status, resp.reason, resp.headers, io.BytesIO(raw))
            return json.loads(raw)
        except urllib.error.HTTPError:
            raise
        except Exception:
            _CONNS.pop(u.netloc, None)
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                pass
            if attempt:
                raise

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
        "disable_recommendation": True,  # measured 2026-12-14: no effect on city leakage (server-side), kept semantically correct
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
    pag_obj = j.get("pagination") or {}
    next_pag = pag_obj.get("data")  # server itself increments page/layer_page in returned data
    if pag_obj.get("has_next_page") is False or not next_pag:
        next_pag = None
    return rows, next_pag

def detail(token):
    """GET /v8/posts-v2/web/{token}. Returns None if 404 (removed/sold proxy)."""
    try:
        return _req("GET", f"{API}/v8/posts-v2/web/{token}", None,
                    {"Accept": "application/json-filled"})
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise

def _c(v):
    return _clean(v) if isinstance(v, str) else v

def flatten_detail(j):
    """sections[] widgets (recursing widget_list and modal-page widget_lists)
    -> flat dict. Titles/values are stripped of U+200F. Captures GROUP_INFO_ROW
    and UNEXPANDABLE_ROW attributes, SCORE_ROW condition (descriptive_score:
    موتور/شاسی/بدنه...), seller DESCRIPTION_ROW text (DESCRIPTION section),
    and the posted/bumped DESCRIPTION_ROW text."""
    out = {"attributes": {}, "price_raw": None, "title": None, "posted_text": None,
           "description": None, "city": None, "category": None}
    if j is None:
        return out
    out["city"] = (j.get("city") or {}).get("name")
    out["category"] = j.get("category")
    def _children(w):
        d = w.get("data") or {}
        yield d.get("widget_list")
        payload = ((d.get("action") or {}).get("payload") or {})
        yield payload.get("widget_list")
        yield ((payload.get("modal_page") or {}).get("widget_list"))
    def _collect(widgets, secname, acc):
        for w in widgets or []:
            if isinstance(w, dict) and "widget_type" in w:
                acc.append((secname, w))
                for child in _children(w):
                    _collect(child, secname, acc)
    all_w = []
    for sec in j.get("sections", []):
        _collect(sec.get("widgets"), sec.get("section_name"), all_w)
    desc_fallback = None
    for secname, w in all_w:
        d = w.get("data") or {}
        title = _clean(d.get("title"))
        wt = w.get("widget_type")
        if wt == "LEGEND_TITLE_ROW":
            out["title"] = _clean(d.get("title")) or None
        elif wt == "GROUP_INFO_ROW":
            for it in d.get("items", []) or []:
                if isinstance(it, dict) and it.get("title") is not None:
                    out["attributes"][_clean(it["title"])] = _c(it.get("value"))
        elif wt == "SCORE_ROW" and title and d.get("descriptive_score"):
            out["attributes"][title] = _c(d.get("descriptive_score"))  # condition: موتور/شاسی/بدنه/گیربکس
        elif wt == "UNEXPANDABLE_ROW" and d.get("value"):
            out["attributes"][title] = _c(d["value"])
            if title in ("قیمت پایه", "قیمت"):
                out["price_raw"] = _clean(d["value"])
        elif wt == "DESCRIPTION_ROW" and d.get("text"):
            if "انتشار آگهی" in d["text"]:
                out["posted_text"] = d["text"].strip()
            elif secname == "DESCRIPTION" and out["description"] is None:
                out["description"] = d["text"].strip()
            elif desc_fallback is None:
                desc_fallback = d["text"].strip()
        elif title and d.get("value") and isinstance(d.get("value"), (str, int, float)):
            out["attributes"].setdefault(title, _c(d["value"]))  # generic future title/value widgets
    if out["description"] is None:
        out["description"] = desc_fallback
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
