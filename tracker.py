"""Divar tracker: discovery -> enrichment -> lifecycle recheck. SQLite WAL, stdlib only.

  python3 tracker.py init [--db PATH]
  python3 tracker.py run [--city 1 --cat light --pages 2] [--enrich 50] [--recheck 50 --recheck-hours 12]
  python3 tracker.py daemon [--interval 300] ...same options...
  python3 tracker.py status

DB defaults to divar.db beside this file (override --db). listings.city stores the
listing's ACTUAL city name (feed can leak neighbouring cities into a city query).
"""
import argparse, json, os, random, sqlite3, sys, time, traceback, urllib.error
import divar

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "divar.db")
SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
  token TEXT PRIMARY KEY, category TEXT, city TEXT, district TEXT, title TEXT,
  first_seen_at TEXT, last_seen_at TEXT, disappeared_at TEXT,
  status TEXT DEFAULT 'active',           -- active | removed
  initial_price INTEGER, latest_price INTEGER, price_raw TEXT,
  attributes TEXT,                          -- JSON, raw Persian keys/values
  is_business INTEGER, red_text TEXT, last_detail_at TEXT, posted_text TEXT
);
CREATE TABLE IF NOT EXISTS listing_events (
  id INTEGER PRIMARY KEY, token TEXT, detected_at TEXT, event_type TEXT, old_value TEXT, new_value TEXT
);
CREATE TABLE IF NOT EXISTS market_snapshots (
  id INTEGER PRIMARY KEY, recorded_at TEXT, category TEXT, city TEXT,
  total_active_seen INTEGER, new_listings_count INTEGER
);
CREATE TABLE IF NOT EXISTS scrape_runs (
  run_id INTEGER PRIMARY KEY, started_at TEXT, ended_at TEXT, phase TEXT,
  category TEXT, city TEXT, items_fetched INTEGER DEFAULT 0,
  http_errors INTEGER DEFAULT 0, status TEXT
);
CREATE INDEX IF NOT EXISTS idx_listings_status_detail ON listings(status, last_detail_at);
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
    s = s.replace("تومان", "").replace("ريال", "").replace("ریال", "").replace("\u200f", "").strip()
    if not s.isdigit():  # strict: rejects ranges, decimals (۱٫۵), scientific notation — never truncate/guess money
        return None
    return int(s)  # exact arbitrary precision, no float

def connect(path=None):
    c = sqlite3.connect(path or DB)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=5000")
    c.execute("PRAGMA synchronous=NORMAL")  # shortcut: Pi SD wear vs crash-safety tradeoff; WAL still atomic
    c.executescript(SCHEMA)
    cols = {r[1] for r in c.execute("PRAGMA table_info(listings)")}
    if "posted_text" not in cols:  # migrate pre-existing DBs (CREATE IF NOT EXISTS won't add columns)
        c.execute("ALTER TABLE listings ADD COLUMN posted_text TEXT")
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

    city stored = listing's actual city name from the feed (r['city']), falling back
    to the requested city id only if the row lacks one. Feed may include
    neighbouring-city listings — they are labelled correctly, filter in analysis.
    """
    run_id = _run_row(c, "discovery", cat, str(city), now())
    fetched = errors = new_count = 0
    seen = set()
    pag = divar.fresh_pagination()
    try:
        for _ in range(pages):
            rows, pag = divar.search_page(cat, str(city), pag)
            fetched += len(rows)
            for r in rows:
                if r["token"] in seen:
                    continue
                seen.add(r["token"])
                is_biz = 1 if (r["bottom_desc"] or "").startswith("نمایشگاه") else 0
                ex = c.execute("SELECT * FROM listings WHERE token=?", (r["token"],)).fetchone()
                if ex is None:
                    price = parse_price(r["price_raw"])
                    c.execute("""INSERT INTO listings(token,category,city,district,title,first_seen_at,last_seen_at,
                                 status,initial_price,latest_price,price_raw,is_business,red_text)
                                 VALUES(?,?,?,?,?,?,?, 'active',?,?,?,?,?)""",
                              (r["token"], cat, r["city"] or str(city), r["district"], r["title"], now(), now(),
                               price, price, r["price_raw"], is_biz, r["red_text"]))
                    new_count += 1
                    if r["red_text"]:  # first seen already bumped — still a bump sighting, don't lose it
                        _event(c, r["token"], "bumped", "", r["red_text"])
                else:
                    if ex["status"] == "removed":  # relisted/reposted same token
                        _event(c, r["token"], "relisted", "removed", "active")
                    # shortcut: repeat bumps while red_text stays set are missed ('' -> نردبان transition only)
                    if r["red_text"] and not ex["red_text"] and ex["status"] == "active":
                        _event(c, r["token"], "bumped", "", r["red_text"])
                    if r["price_raw"]:
                        latest, initial = _price_transition(c, r["token"], ex, parse_price(r["price_raw"]), r["price_raw"])
                        c.execute("""UPDATE listings SET last_seen_at=?, status='active', disappeared_at=NULL,
                                     latest_price=?, initial_price=?, price_raw=?, red_text=?, is_business=?,
                                     city=COALESCE(?,city), district=COALESCE(?,district), title=COALESCE(?,title)
                                     WHERE token=?""",
                                  (now(), latest, initial, r["price_raw"], r["red_text"], is_biz,
                                   r["city"], r["district"], r["title"], r["token"]))
                    else:  # no price in this row: keep known price/raw, touch sighting fields only
                        c.execute("""UPDATE listings SET last_seen_at=?, status='active', disappeared_at=NULL,
                                     red_text=?, is_business=?, city=COALESCE(?,city),
                                     district=COALESCE(?,district), title=COALESCE(?,title) WHERE token=?""",
                                  (now(), r["red_text"], is_biz, r["city"], r["district"], r["title"], r["token"]))
            c.commit()  # batch per page, not per row (SD wear)
            time.sleep(random.uniform(1, 2))
    except Exception as e:
        errors += 1
        c.rollback()
        _run_end(c, run_id, fetched, errors, f"error: {e}")
        raise
    # total_active_seen = unique tokens this run actually fetched for this target (not DB-wide total)
    c.execute("INSERT INTO market_snapshots(recorded_at,category,city,total_active_seen,new_listings_count) VALUES(?,?,?,?,?)",
              (now(), cat, str(city), len(seen), new_count))
    c.commit()
    _run_end(c, run_id, fetched, errors)
    return new_count, fetched

def _apply_detail(c, token, j):
    """j=None -> 404 removed (guarded: only from active, so no duplicate removed events).
    Else update attributes/actual city/category/title/posted_text/price."""
    if j is None:
        cur = c.execute("""UPDATE listings SET status='removed', disappeared_at=?, last_detail_at=?
                           WHERE token=? AND status='active'""", (now(), now(), token))
        if cur.rowcount:
            _event(c, token, "removed", "active", "404")
        return
    f = divar.flatten_detail(j)
    ex = c.execute("SELECT * FROM listings WHERE token=?", (token,)).fetchone()
    if ex is None:
        return
    if f["price_raw"]:
        latest, initial = _price_transition(c, token, ex, parse_price(f["price_raw"]), f["price_raw"])
    else:  # category has no price row — keep known price
        latest, initial = ex["latest_price"], ex["initial_price"]
    c.execute("""UPDATE listings SET attributes=?, last_detail_at=?, last_seen_at=?,
                 latest_price=?, initial_price=?, price_raw=COALESCE(?,price_raw),
                 city=COALESCE(?,city), category=COALESCE(?,category),
                 title=COALESCE(?,title), posted_text=COALESCE(?,posted_text) WHERE token=?""",
              (json.dumps(f["attributes"], ensure_ascii=False), now(), now(), latest, initial,
               f["price_raw"], f["city"], f["category"], f["title"], f["posted_text"], token))

def _fetch_phase(c, phase, rows, cat, city):
    """Fetch detail per token with a SAVEPOINT per item: a failed apply rolls back its
    event+update together (no phantom events). 429 aborts the phase immediately."""
    run_id = _run_row(c, phase, cat, str(city), now())
    done = errors = 0
    status = "ok"
    for r in rows:
        c.execute("SAVEPOINT item")
        try:
            _apply_detail(c, r["token"], divar.detail(r["token"]))
            c.execute("RELEASE item")
            done += 1
        except urllib.error.HTTPError as e:
            c.execute("ROLLBACK TO item"); c.execute("RELEASE item")
            errors += 1
            if e.code == 429:
                status = "rate_limited"
                break
        except Exception:
            c.execute("ROLLBACK TO item"); c.execute("RELEASE item")
            errors += 1
        if done % 10 == 0:
            c.commit()
        time.sleep(random.uniform(0.5, 1.5))
    c.commit()
    _run_end(c, run_id, done, errors, status if status != "ok" else ("partial" if errors else "ok"))
    return done, errors

def enrich(c, limit, cat="", city=""):
    rows = c.execute("SELECT token FROM listings WHERE status='active' AND last_detail_at IS NULL LIMIT ?", (limit,)).fetchall()
    return _fetch_phase(c, "enrichment", rows, cat, city)

def recheck(c, limit, older_than_hours, cat="", city=""):
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - older_than_hours * 3600))
    rows = c.execute("""SELECT token FROM listings WHERE status='active'
                        AND (last_detail_at IS NULL OR last_detail_at < ?)
                        ORDER BY last_detail_at IS NOT NULL, last_detail_at ASC LIMIT ?""",
                     (cutoff, limit)).fetchall()
    return _fetch_phase(c, "recheck", rows, cat, city)

def cycle(c, args):
    n_new, fetched = discover(c, args.cat, str(args.city), args.pages)
    n_enr, e1 = enrich(c, args.enrich, args.cat, args.city)
    n_rec, e2 = recheck(c, args.recheck, args.recheck_hours, args.cat, args.city)
    print(f"{now()} cycle: fetched={fetched} new={n_new} enriched={n_enr} rechecked={n_rec} errors={e1+e2}", flush=True)

def status(c):
    for t in ("listings", "listing_events", "market_snapshots", "scrape_runs"):
        print(f"{t}: {c.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]}")
    for r in c.execute("SELECT status, COUNT(*) n FROM listings GROUP BY status"):
        print(f"  status={r['status']}: {r['n']}")
    for r in c.execute("SELECT event_type, COUNT(*) n FROM listing_events GROUP BY event_type"):
        print(f"  event {r['event_type']}: {r['n']}")
    for r in c.execute("SELECT city, COUNT(*) n FROM listings GROUP BY city ORDER BY n DESC LIMIT 8"):
        print(f"  city={r['city']}: {r['n']}")
    r = c.execute("SELECT * FROM scrape_runs ORDER BY run_id DESC LIMIT 1").fetchone()
    if r:
        print("  last run:", dict(r))

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["init", "run", "daemon", "status"])
    ap.add_argument("--db", default=DB)
    ap.add_argument("--city", default="1")
    ap.add_argument("--cat", default="light")
    ap.add_argument("--pages", type=int, default=2)
    ap.add_argument("--enrich", type=int, default=50)
    ap.add_argument("--recheck", type=int, default=50)
    ap.add_argument("--recheck-hours", type=int, default=12)
    ap.add_argument("--interval", type=int, default=300)
    args = ap.parse_args()
    c = connect(args.db)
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
        while True:
            try:
                cycle(c, args)
            except Exception:
                print(f"{now()} cycle failed:\n{traceback.format_exc()}", flush=True)
            time.sleep(args.interval + random.uniform(0, 30))

if __name__ == "__main__":
    main()
