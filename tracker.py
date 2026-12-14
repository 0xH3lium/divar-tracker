"""Divar tracker: discovery -> enrichment -> lifecycle recheck. SQLite WAL, stdlib only.

  python3 tracker.py init [--db PATH]
  python3 tracker.py run [--city 1 --cat light --pages 2] [--enrich 50] [--recheck 50 --recheck-hours 12]
  python3 tracker.py daemon [--interval 300] ...same options...
  python3 tracker.py status

DB defaults to divar.db beside this file (override --db). listings.city stores the
listing's ACTUAL city name (feed can leak neighbouring cities into a city query).
"""
import argparse, datetime, json, os, random, re, signal, sqlite3, sys, time, traceback, urllib.error
import divar

# city id -> Persian name (ENDPOINTS.md places list); used to drop feed leakage
# for a specific target (715 = all-Iran: no filtering). disable_recommendation
# does not stop the leak (measured identical 2026-12-14), so filter here.
CITY_NAME_BY_ID = {"1": "تهران", "2": "کرج", "3": "مشهد", "4": "اصفهان", "5": "تبریز", "6": "شیراز", "7": "اهواز", "762": "مراغه"}  # ids from places-web.json
_STOP = False

def _sigterm(signum, frame):
    global _STOP
    _STOP = True
    print("signal received, stopping after current item", flush=True)

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "divar.db")
SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
  token TEXT PRIMARY KEY, category TEXT, city TEXT, district TEXT, title TEXT,
  first_seen_at TEXT, last_seen_at TEXT, disappeared_at TEXT,
  status TEXT DEFAULT 'active',           -- active | removed
  initial_price INTEGER, latest_price INTEGER, price_raw TEXT,
  attributes TEXT,                          -- JSON, Persian keys/values (condition SCORE_ROWs included)
  description TEXT,                         -- seller DESCRIPTION_ROW text
  is_business INTEGER, red_text TEXT, last_detail_at TEXT, posted_text TEXT,
  top_desc TEXT, bottom_desc TEXT, image_count INTEGER,
  posted_at TEXT, last_bump_at TEXT,        -- Jalali انتشار/نردبان parsed to UTC ISO
  detail_errors INTEGER DEFAULT 0, next_retry_at TEXT,
  price_suspect INTEGER DEFAULT 0, flags TEXT,  -- JSON list: voucher/installment/suspect_price
  target_cat TEXT, target_city TEXT         -- requested target id (enrich/recheck scoping)
);
CREATE TABLE IF NOT EXISTS listing_events (
  id INTEGER PRIMARY KEY, token TEXT, detected_at TEXT, event_type TEXT, old_value TEXT, new_value TEXT
);
CREATE TABLE IF NOT EXISTS market_snapshots (
  id INTEGER PRIMARY KEY, recorded_at TEXT, category TEXT, city TEXT,
  total_active_seen INTEGER, new_listings_count INTEGER, leaked_skipped INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS scrape_runs (
  run_id INTEGER PRIMARY KEY, started_at TEXT, ended_at TEXT, phase TEXT,
  category TEXT, city TEXT, items_fetched INTEGER DEFAULT 0,
  http_errors INTEGER DEFAULT 0, status TEXT
);
CREATE INDEX IF NOT EXISTS idx_listings_status_detail ON listings(status, last_detail_at);
"""
# created in connect() AFTER column migrations (target_* columns don't exist on old DBs yet)
INDEXES = """
CREATE INDEX IF NOT EXISTS idx_listings_city_cat_status ON listings(city, category, status);
CREATE INDEX IF NOT EXISTS idx_listings_first_seen ON listings(first_seen_at);
CREATE INDEX IF NOT EXISTS idx_listings_target_detail ON listings(target_city, target_cat, status, last_detail_at);
CREATE INDEX IF NOT EXISTS idx_events_token ON listing_events(token);
CREATE INDEX IF NOT EXISTS idx_events_type_at ON listing_events(event_type, detected_at);
"""

def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

_FA = str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")
_AR = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")

def parse_price(raw):
    """'۱,۷۵۵,۰۰۰,۰۰۰ تومان' -> 1755000000 (exact int). 'توافقی'/range/decimal/junk -> None (raw kept)."""
    if not raw:
        return None
    s = str(raw).translate(_FA).translate(_AR)
    for sep in ("٬", "،", ","):
        s = s.replace(sep, "")
    is_rial = ("ریال" in s or "ريال" in s)
    s = s.replace("تومان", "").replace("ريال", "").replace("ریال", "").replace("\u200f", "").strip()
    if not s.isdigit():  # strict: rejects ranges, decimals (۱٫۵), scientific notation — never truncate/guess money
        return None
    v = int(s)  # exact arbitrary precision, no float
    if is_rial:  # Rial-denominated feed price -> Toman (10:1), only when exact
        return v // 10 if v % 10 == 0 else None
    return v

def _clean_raw(s):
    return str(s).replace("\u200f", "").strip() if s else s

def _suspect(price):
    """Placeholder/typo prices: <10M Toman or >50B Toman for a light vehicle. Flagged, never altered."""
    return 1 if price is not None and (price < 10_000_000 or price > 50_000_000_000) else 0

def _flags(title, attrs, description, bottom_desc, price):
    text = " ".join([title or "", description or "", bottom_desc or ""] +
                    [str(k) + " " + str(v) for k, v in (attrs or {}).items()])
    flags = []
    if "حواله" in text or "ثبت نام" in text or "ثبت‌نام" in text:
        flags.append("voucher")
    if "قسط" in text:
        flags.append("installment")
    if _suspect(price):
        flags.append("suspect_price")
    return json.dumps(flags, ensure_ascii=False)

# --- Jalali (Persian) date parsing: '۲۳ آذر ۱۴۰۵، ۱۹:۲۰' -> UTC ISO ---
# 33-year arithmetic conversion (after jalali_core/FarsiWeb, LGPL algorithm);
# Tehran is fixed UTC+03:30 (DST abolished 2022).
_JALALI_MONTHS = {"فروردین": 1, "اردیبهشت": 2, "خرداد": 3, "تیر": 4, "مرداد": 5, "شهریور": 6,
                  "مهر": 7, "آبان": 8, "آذر": 9, "دی": 10, "بهمن": 11, "اسفند": 12}
_JM_DAYS = [31, 31, 31, 31, 31, 31, 30, 30, 30, 30, 30, 29]
_JALALI_DT_RE = re.compile(r"(\d{1,2})\s+(\S+)\s+(\d{4})،\s*(\d{1,2}):(\d{2})")

def jalali_to_gregorian(y, m, d):
    jy = y - 979
    n = 365 * jy + (jy // 33) * 8 + ((jy % 33) + 3) // 4 + d - 1 + 79 + sum(_JM_DAYS[:m - 1])
    return datetime.date(1600, 1, 1) + datetime.timedelta(days=n)

def _parse_jalali_dt(s):
    if not s:
        return None
    t = str(s).translate(_FA).translate(_AR)
    m = _JALALI_DT_RE.search(t)
    if not m:
        return None
    day, mon_name, year, hh, mm = m.groups()
    mon = _JALALI_MONTHS.get(mon_name)
    if mon is None:
        return None
    try:
        g = jalali_to_gregorian(int(year), mon, int(day))
        dt = datetime.datetime(g.year, g.month, g.day, int(hh), int(mm)) - datetime.timedelta(hours=3, minutes=30)
    except (ValueError, OverflowError):
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")

def parse_posted_text(text):
    """posted_text -> (posted_at, last_bump_at) UTC ISO strings (or None)."""
    posted = bump = None
    if not text:
        return posted, bump
    for line in str(text).splitlines():
        if line.startswith("انتشار آگهی"):
            posted = _parse_jalali_dt(line)
        elif line.startswith("آخرین نردبان"):
            bump = _parse_jalali_dt(line)
    return posted, bump

_LISTING_COLS = [  # (name, ALTER) for pre-existing DBs (CREATE IF NOT EXISTS won't add columns)
    ("posted_text", "ALTER TABLE listings ADD COLUMN posted_text TEXT"),
    ("description", "ALTER TABLE listings ADD COLUMN description TEXT"),
    ("top_desc", "ALTER TABLE listings ADD COLUMN top_desc TEXT"),
    ("bottom_desc", "ALTER TABLE listings ADD COLUMN bottom_desc TEXT"),
    ("image_count", "ALTER TABLE listings ADD COLUMN image_count INTEGER"),
    ("posted_at", "ALTER TABLE listings ADD COLUMN posted_at TEXT"),
    ("last_bump_at", "ALTER TABLE listings ADD COLUMN last_bump_at TEXT"),
    ("detail_errors", "ALTER TABLE listings ADD COLUMN detail_errors INTEGER DEFAULT 0"),
    ("next_retry_at", "ALTER TABLE listings ADD COLUMN next_retry_at TEXT"),
    ("price_suspect", "ALTER TABLE listings ADD COLUMN price_suspect INTEGER DEFAULT 0"),
    ("flags", "ALTER TABLE listings ADD COLUMN flags TEXT"),
    ("target_cat", "ALTER TABLE listings ADD COLUMN target_cat TEXT"),
    ("target_city", "ALTER TABLE listings ADD COLUMN target_city TEXT"),
]

def connect(path=None):
    c = sqlite3.connect(path or DB)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=5000")
    c.execute("PRAGMA synchronous=NORMAL")  # shortcut: Pi SD wear vs crash-safety tradeoff; WAL still atomic
    c.executescript(SCHEMA)
    cols = {r[1] for r in c.execute("PRAGMA table_info(listings)")}
    added = set()
    for col, ddl in _LISTING_COLS:
        if col not in cols:
            c.execute(ddl); added.add(col)
    scols = {r[1] for r in c.execute("PRAGMA table_info(market_snapshots)")}
    if "leaked_skipped" not in scols:
        c.execute("ALTER TABLE market_snapshots ADD COLUMN leaked_skipped INTEGER DEFAULT 0")
    if "target_city" in added:  # pre-existing rows all came from the single historical target (light/1 unless city says otherwise)
        rev = {v: k for k, v in CITY_NAME_BY_ID.items()}
        for token, city, cat in c.execute("SELECT token, city, category FROM listings WHERE target_city IS NULL").fetchall():
            c.execute("UPDATE listings SET target_city=?, target_cat=? WHERE token=?", (rev.get(city, ""), cat or "", token))
    if "posted_at" in added:  # backfill true age/bump instants from stored posted_text
        for token, pt in c.execute("SELECT token, posted_text FROM listings WHERE posted_at IS NULL AND posted_text IS NOT NULL").fetchall():
            p, b = parse_posted_text(pt)
            c.execute("UPDATE listings SET posted_at=?, last_bump_at=? WHERE token=?", (p, b, token))
    if "price_suspect" in added:
        c.execute("UPDATE listings SET price_suspect=CASE WHEN latest_price IS NOT NULL AND (latest_price < 10000000 OR latest_price > 50000000000) THEN 1 ELSE 0 END")
    c.executescript(INDEXES)
    c.commit()
    return c

def sweep_interrupted(c):
    """Startup: runs left 'running' by a killed process are interrupted, not forever-running."""
    cur = c.execute("UPDATE scrape_runs SET status='interrupted', ended_at=? WHERE status='running'", (now(),))
    c.commit()
    return cur.rowcount

def _run_row(c, phase, cat, city, started):
    cur = c.execute("INSERT INTO scrape_runs(started_at,phase,category,city,status) VALUES(?,?,?,?, 'running')",
                    (started, phase, cat, city))
    c.commit()
    return cur.lastrowid

def _run_end(c, run_id, items, errors, status="ok"):
    c.execute("UPDATE scrape_runs SET ended_at=?, items_fetched=?, http_errors=?, status=? WHERE run_id=?",
              (now(), items, errors, status, run_id))
    c.commit()

def _event(c, token, etype, old, new):
    c.execute("INSERT INTO listing_events(token,detected_at,event_type,old_value,new_value) VALUES(?,?,?,?,?)",
              (token, now(), etype, old, new))

def _price_transition(c, token, ex, new_price, new_raw):
    """Fire price_change on ANY change incl. None<->numeric; return (latest, initial) to store.
    Caller guarantees new_raw is present (a missing feed price never erases a known one)."""
    if new_price != ex["latest_price"]:
        _event(c, token, "price_change", ex["price_raw"], new_raw)
    return new_price, (ex["initial_price"] if ex["initial_price"] is not None else new_price)

def discover(c, cat, city, pages):
    """Poll feed pages; insert new tokens, bump/price events for known ones.

    Returns (new_count, fetched, status). A page failure no longer aborts the
    cycle: already-committed pages stay, the run is recorded as partial/error,
    and the caller decides whether enrichment should still run. Feed rows whose
    actual city != target city (when the target id maps to a known name, i.e.
    not 715=all-Iran) are counted as leaked_skipped and not inserted — the
    server leaks other cities into a city query regardless of
    disable_recommendation. Repeat bumps while red_text stays set are still
    missed here; _apply_detail catches them via آخرین نردبان diffing.
    """
    run_id = _run_row(c, "discovery", cat, str(city), now())
    fetched = errors = new_count = skipped = 0
    seen = set()
    pag = divar.fresh_pagination()
    dstatus = "ok"
    expected_city = CITY_NAME_BY_ID.get(str(city))
    try:
        for page_i in range(pages):
            if _STOP:
                dstatus = "stopped"; break
            if page_i > 0 and pag is None:
                break
            rows, pag = divar.search_page(cat, str(city), pag)
            fetched += len(rows)
            for r in rows:
                if r["token"] in seen:
                    continue
                seen.add(r["token"])
                if expected_city and r.get("city") and r["city"] != expected_city:
                    skipped += 1; continue
                is_biz = 1 if (r.get("bottom_desc") or "").startswith("نمایشگاه") else 0
                red_bumped = "نردبان" in (r.get("red_text") or "")
                price_raw = _clean_raw(r.get("price_raw"))
                ex = c.execute("SELECT * FROM listings WHERE token=?", (r["token"],)).fetchone()
                if ex is None:
                    price = parse_price(price_raw)
                    c.execute("""INSERT INTO listings(token,category,city,district,title,first_seen_at,last_seen_at,
                                 status,initial_price,latest_price,price_raw,is_business,red_text,
                                 top_desc,bottom_desc,image_count,price_suspect,flags,target_cat,target_city)
                                 VALUES(?,?,?,?,?,?,?, 'active', ?,?,?,?,?,?,?,?,?,?,?,?)""",
                              (r["token"], cat, r.get("city") or str(city), r.get("district"), r.get("title"), now(), now(),
                               price, price, price_raw, is_biz, r.get("red_text") or "",
                               r.get("top_desc"), r.get("bottom_desc"), r.get("image_count"),
                               _suspect(price), _flags(r.get("title"), {}, "", r.get("bottom_desc"), price), cat, str(city)))
                    new_count += 1
                    if red_bumped:  # first seen already bumped — still a bump sighting, don't lose it
                        _event(c, r["token"], "bumped", "", r["red_text"])
                else:
                    if ex["status"] == "removed":  # relisted/reposted same token
                        _event(c, r["token"], "relisted", "removed", "active")
                    if red_bumped and "نردبان" not in (ex["red_text"] or "") and ex["status"] == "active":
                        _event(c, r["token"], "bumped", "", r["red_text"])
                    if price_raw:
                        latest, initial = _price_transition(c, r["token"], ex, parse_price(price_raw), price_raw)
                        c.execute("""UPDATE listings SET last_seen_at=?, status='active', disappeared_at=NULL,
                                     latest_price=?, initial_price=?, price_raw=?, red_text=?, is_business=?, price_suspect=?,
                                     top_desc=COALESCE(?,top_desc), bottom_desc=COALESCE(?,bottom_desc), image_count=COALESCE(?,image_count),
                                     city=COALESCE(?,city), district=COALESCE(?,district), title=COALESCE(?,title)
                                     WHERE token=?""",
                                  (now(), latest, initial, price_raw, r.get("red_text") or "", is_biz, _suspect(latest),
                                   r.get("top_desc"), r.get("bottom_desc"), r.get("image_count"),
                                   r.get("city"), r.get("district"), r.get("title"), r["token"]))
                    else:  # no price in this row: keep known price/raw, touch sighting fields only
                        c.execute("""UPDATE listings SET last_seen_at=?, status='active', disappeared_at=NULL,
                                     red_text=?, is_business=?, top_desc=COALESCE(?,top_desc), bottom_desc=COALESCE(?,bottom_desc),
                                     image_count=COALESCE(?,image_count), city=COALESCE(?,city),
                                     district=COALESCE(?,district), title=COALESCE(?,title) WHERE token=?""",
                                  (now(), r.get("red_text") or "", is_biz, r.get("top_desc"), r.get("bottom_desc"),
                                   r.get("image_count"), r.get("city"), r.get("district"), r.get("title"), r["token"]))
            c.commit()  # batch per page, not per row (SD wear)
            time.sleep(random.uniform(1, 2))
    except Exception as e:
        errors += 1
        c.rollback()
        dstatus = f"error: {e}"
        print(f"{now()} discovery failed after fetched={fetched}: {e}", file=sys.stderr, flush=True)
    # total_active_seen = unique in-target tokens this run fetched (leaked rows excluded)
    if fetched:
        c.execute("INSERT INTO market_snapshots(recorded_at,category,city,total_active_seen,new_listings_count,leaked_skipped) VALUES(?,?,?,?,?,?)",
                  (now(), cat, str(city), len(seen) - skipped, new_count, skipped))
        c.commit()
    _run_end(c, run_id, fetched, errors, dstatus)
    return new_count, fetched, dstatus

def _apply_detail(c, token, j):
    """j=None -> 404 removed (guarded: only from active, so no duplicate removed events).
    Else update attributes (incl. SCORE_ROW condition)/description/actual city/category/
    title/posted_text/price, reset detail retry state, and diff آخرین نردبان for repeat
    bumps. last_seen_at is a feed-sighting field — detail fetches no longer overwrite it."""
    if j is None:
        cur = c.execute("""UPDATE listings SET status='removed', disappeared_at=?, last_detail_at=?,
                           detail_errors=0, next_retry_at=NULL
                           WHERE token=? AND status='active'""", (now(), now(), token))
        if cur.rowcount:
            _event(c, token, "removed", "active", "404")
        return
    f = divar.flatten_detail(j)
    ex = c.execute("SELECT * FROM listings WHERE token=?", (token,)).fetchone()
    if ex is None:
        return
    posted_at, last_bump_at = parse_posted_text(f["posted_text"])
    if ex["last_bump_at"] and last_bump_at and last_bump_at > ex["last_bump_at"]:
        _event(c, token, "bumped", ex["last_bump_at"], last_bump_at)
    if f["price_raw"]:
        latest, initial = _price_transition(c, token, ex, parse_price(f["price_raw"]), f["price_raw"])
    else:  # category has no price row — keep known price
        latest, initial = ex["latest_price"], ex["initial_price"]
    c.execute("""UPDATE listings SET attributes=?, description=COALESCE(?,description), last_detail_at=?,
                 detail_errors=0, next_retry_at=NULL, price_suspect=?, flags=?,
                 latest_price=?, initial_price=?, price_raw=COALESCE(?,price_raw),
                 city=COALESCE(?,city), category=COALESCE(?,category), posted_at=COALESCE(?,posted_at),
                 last_bump_at=COALESCE(?,last_bump_at),
                 title=COALESCE(?,title), posted_text=COALESCE(?,posted_text) WHERE token=?""",
              (json.dumps(f["attributes"], ensure_ascii=False), f.get("description"), now(),
               _suspect(latest), _flags(f["title"] or ex["title"], f["attributes"], f.get("description"), ex["bottom_desc"], latest),
               latest, initial, f["price_raw"], f["city"], f["category"], posted_at, last_bump_at,
               f["title"], f["posted_text"], token))

def _record_failure(c, token):
    """Poison-pill guard: increment detail_errors and back off 1h,2h,4h..24h cap.
    enrich/recheck skip rows whose next_retry_at is in the future."""
    row = c.execute("SELECT detail_errors FROM listings WHERE token=?", (token,)).fetchone()
    n = (row[0] or 0) + 1 if row else 1
    retry_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + min(2 ** (n - 1), 24) * 3600))
    c.execute("UPDATE listings SET detail_errors=?, next_retry_at=? WHERE token=?", (n, retry_at, token))
    return n

def _fetch_phase(c, phase, rows, cat, city):
    """Fetch detail per token with a SAVEPOINT per item: a failed apply rolls back its
    event+update together (no phantom events). Failures are logged (stderr->journal)
    and recorded via _record_failure after rollback. 429 aborts the phase immediately.
    Returns (done, errors, status)."""
    run_id = _run_row(c, phase, cat, str(city), now())
    done = errors = 0
    status = "ok"
    for r in rows:
        if _STOP:
            status = "stopped"; break
        c.execute("SAVEPOINT item")
        failed = False
        try:
            _apply_detail(c, r["token"], divar.detail(r["token"]))
            c.execute("RELEASE item")
            done += 1
        except urllib.error.HTTPError as e:
            c.execute("ROLLBACK TO item"); c.execute("RELEASE item")
            errors += 1; failed = True
            print(f"{now()} {phase} {r['token']} HTTP {e.code}: {e}", file=sys.stderr, flush=True)
            if e.code == 429:
                status = "rate_limited"
        except Exception as e:
            c.execute("ROLLBACK TO item"); c.execute("RELEASE item")
            errors += 1; failed = True
            print(f"{now()} {phase} {r['token']} failed: {e!r}", file=sys.stderr, flush=True)
        if failed:
            try:
                _record_failure(c, r["token"])
            except Exception:
                print(f"{now()} {phase} {r['token']} failure-record failed:\n{traceback.format_exc()}", file=sys.stderr, flush=True)
        if (done + errors) % 10 == 0:
            c.commit()
        if status == "rate_limited":
            break
        time.sleep(random.uniform(0.5, 1.5))
    c.commit()
    _run_end(c, run_id, done, errors, status if status != "ok" else ("partial" if errors else "ok"))
    return done, errors, status

def _target_filter(cat, city):
    sql, args = "", []
    if cat:
        sql += " AND target_cat=?"; args.append(cat)
    if city:
        sql += " AND target_city=?"; args.append(str(city))
    return sql, args

def enrich(c, limit, cat="", city=""):
    """Only never-detailed rows, oldest first, skipping retry-backoff rows and
    rows belonging to other targets (target_cat/target_city)."""
    sql, args = "", []
    tsql, targs = _target_filter(cat, city)
    rows = c.execute("SELECT token FROM listings WHERE status='active' AND last_detail_at IS NULL "
                     "AND (next_retry_at IS NULL OR next_retry_at <= ?)" + tsql +
                     " ORDER BY first_seen_at ASC LIMIT ?", [now()] + targs + [limit]).fetchall()
    return _fetch_phase(c, "enrichment", rows, cat, city)

def recheck(c, limit, older_than_hours, cat="", city=""):
    """Only previously-detailed rows older than the cutoff (NULL detail rows are
    enrich()'s job — recheck no longer steals its budget and logs them as recheck),
    skipping retry-backoff rows and other targets. Oldest detail first."""
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - older_than_hours * 3600))
    tsql, targs = _target_filter(cat, city)
    rows = c.execute("SELECT token FROM listings WHERE status='active' "
                     "AND last_detail_at IS NOT NULL AND last_detail_at < ? "
                     "AND (next_retry_at IS NULL OR next_retry_at <= ?)" + tsql +
                     " ORDER BY last_detail_at ASC LIMIT ?", [cutoff, now()] + targs + [limit]).fetchall()
    return _fetch_phase(c, "recheck", rows, cat, city)

def _cycle_one(c, args, city):
    n_new, fetched, dstatus = discover(c, args.cat, str(city), args.pages)
    if dstatus.startswith("error") and fetched == 0:
        print(f"{now()} cycle city={city}: discovery failed ({dstatus}), phases skipped", flush=True)
        return "error"
    n_enr, e1, s1 = enrich(c, args.enrich, args.cat, city)
    if s1 == "rate_limited":
        print(f"{now()} cycle city={city}: fetched={fetched} new={n_new} enriched={n_enr} rechecked=0 errors={e1} rate_limited (recheck skipped)", flush=True)
        return "rate_limited"
    n_rec, e2, s2 = recheck(c, args.recheck, args.recheck_hours, args.cat, city)
    print(f"{now()} cycle city={city}: fetched={fetched} new={n_new} enriched={n_enr} rechecked={n_rec} errors={e1+e2}", flush=True)
    if s2 == "rate_limited":
        return "rate_limited"
    return "stopped" if _STOP else "ok"

def cycle(c, args):
    """Discovery+enrich+recheck for each target city (args.cities, falling back
    to args.city), sequentially in this one process/DB (target-scoped phases).
    Returns ok|rate_limited|error|stopped. A 429 aborts remaining targets this
    cycle (same endpoint/IP) and the caller backs off; a discovery that fetched
    nothing skips that target's detail phases."""
    cities = getattr(args, "cities", None) or [str(args.city)]
    overall = "ok"
    for city in cities:
        if _STOP:
            return "stopped"
        st = _cycle_one(c, args, str(city))
        if st == "rate_limited":
            return "rate_limited"
        if st == "stopped":
            return "stopped"
        if st == "error":
            overall = "error"
    return overall

def status(c):
    for t in ("listings", "listing_events", "market_snapshots", "scrape_runs"):
        print(f"{t}: {c.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]}")
    for r in c.execute("SELECT status, COUNT(*) n FROM listings GROUP BY status"):
        print(f"  status={r['status']}: {r['n']}")
    for r in c.execute("SELECT event_type, COUNT(*) n FROM listing_events GROUP BY event_type"):
        print(f"  event {r['event_type']}: {r['n']}")
    for r in c.execute("SELECT city, COUNT(*) n FROM listings GROUP BY city ORDER BY n DESC LIMIT 8"):
        print(f"  city={r['city']}: {r['n']}")
    _n = lambda sql: c.execute(sql).fetchone()[0]
    print("  unenriched:", _n("SELECT COUNT(*) FROM listings WHERE status='active' AND last_detail_at IS NULL"))
    print("  price_suspect:", _n("SELECT COUNT(*) FROM listings WHERE price_suspect=1"))
    print("  detail_errors>0:", _n("SELECT COUNT(*) FROM listings WHERE detail_errors>0"))
    r = c.execute("SELECT * FROM scrape_runs ORDER BY run_id DESC LIMIT 1").fetchone()
    if r:
        print("  last run:", dict(r))

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["init", "run", "daemon", "status"])
    ap.add_argument("--db", default=DB)
    ap.add_argument("--city", action="append", default=None, help="city id, repeatable or comma-separated (default 1=Tehran; 2=Karaj, 762=Maragheh)")
    ap.add_argument("--cat", default="light")
    ap.add_argument("--pages", type=int, default=2)
    ap.add_argument("--enrich", type=int, default=50)
    ap.add_argument("--recheck", type=int, default=50)
    ap.add_argument("--recheck-hours", type=int, default=12)
    ap.add_argument("--interval", type=int, default=300)
    args = ap.parse_args()
    args.cities = []
    for v in (args.city or ["1"]):
        args.cities += [s.strip() for s in str(v).split(",") if s.strip()]
    args.city = args.cities[0]  # back-compat for single-city callers
    signal.signal(signal.SIGTERM, _sigterm)
    signal.signal(signal.SIGINT, _sigterm)
    c = connect(args.db)
    try:
        if args.cmd == "init":
            print("initialized", args.db)
        elif args.cmd == "status":
            status(c)
        elif args.cmd == "run":
            sweep_interrupted(c)
            cycle(c, args)
            status(c)
        elif args.cmd == "daemon":
            sweep_interrupted(c)
            failures = 0  # consecutive error/rate_limited cycles -> exponential backoff (cap 8x)
            while not _STOP:
                try:
                    st = cycle(c, args)
                    failures = failures + 1 if st in ("error", "rate_limited") else 0
                except Exception:
                    failures += 1
                    print(f"{now()} cycle failed:\n{traceback.format_exc()}", file=sys.stderr, flush=True)
                wait = args.interval * (2 ** min(failures, 3)) + random.uniform(0, 30) if failures else args.interval + random.uniform(0, 30)
                waited = 0.0
                while not _STOP and waited < wait:
                    time.sleep(min(1.0, wait - waited)); waited += 1.0
            print(f"{now()} daemon stopping (signal), closing DB", flush=True)
    finally:
        c.close()

if __name__ == "__main__":
    main()
