import datetime, os, shutil, sys, tempfile, types, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import divar, tracker

def _row(token, price, red="", city="تهران"):
    return {"token": token, "title": "t", "price_raw": price, "top_desc": "",
            "bottom_desc": "", "red_text": red, "city": city, "district": "د",
            "image_count": 0}

class ParsePrice(unittest.TestCase):
    def test_cases(self):
        cases = [
            ("۱,۷۵۵,۰۰۰,۰۰۰ تومان", 1755000000),
            ("۱۰,۰۰۰ تومان", 10000),
            ("१२३", 123),                     # other unicode decimal digits: int() handles exactly
            ("توافقی", None),
            ("۱٫۵ تومان", None),               # decimal: never truncate money via float()
            ("123456789012345678 تومان", 123456789012345678),  # exact big int
            ("1e6 تومان", None),
            ("۱۰۰ تا ۲۰۰ تومان", None),        # range
            ("۱،۰۰۰", 1000),                   # U+060C separator
            ("١٢٣٤", 1234),                    # arabic-indic digits
            ("۳,۳۰۰,۰۰۰,۰۰۰ ریال", 330000000),        # Rial -> Toman 10:1 exact
            ("۳,۳۰۰,۰۰۰,۰۰۱ ریال", None),         # non-divisible Rial: never guess
            ("", None), (None, None),
        ]
        for raw, want in cases:
            self.assertEqual(tracker.parse_price(raw), want, raw)

class Flatten(unittest.TestCase):
    def test_dirty_titles_and_nesting(self):
        j = {"city": {"name": "تهران"}, "category": "light", "sections": [
            {"section_name": "TITLE", "widgets": [
                {"widget_type": "EXPANDABLE_SECTION", "data": {"widget_list": [
                    {"widget_type": "DESCRIPTION_ROW",
                     "data": {"text": "انتشار آگهی: امروز\nآخرین به‌روزرسانی: امروز"}}]}}]},
            {"section_name": "LIST_DATA", "widgets": [
                {"widget_type": "UNEXPANDABLE_ROW",
                 "data": {"title": "قیمت پایه\u200f", "value": "\u200f۱,۰۰۰ تومان"}},
                {"widget_type": "GROUP_INFO_ROW",
                 "data": {"items": [{"title": " رنگ\u200f", "value": "سفید"}]}}]},
        ]}
        f = divar.flatten_detail(j)
        self.assertEqual(f["price_raw"], "۱,۰۰۰ تومان")
        self.assertEqual(f["attributes"]["قیمت پایه"], "۱,۰۰۰ تومان")  # RLM stripped from values too
        self.assertEqual(f["attributes"]["رنگ"], "سفید")
        self.assertIn("انتشار آگهی", f["posted_text"])
        self.assertEqual(f["city"], "تهران")

class FlattenCondition(unittest.TestCase):
    def test_score_description_and_modal_features(self):
        j = {"city": {"name": "تهران"}, "category": "light", "sections": [
            {"section_name": "DESCRIPTION", "widgets": [
                {"widget_type": "DESCRIPTION_ROW", "data": {"text": "بی رنگ به شرط کارشناسی"}}]},
            {"section_name": "LIST_DATA", "widgets": [
                {"widget_type": "SCORE_ROW", "data": {"title": "موتور", "descriptive_score": "سالم"}},
                {"widget_type": "SCORE_ROW", "data": {"title": "بدنه", "descriptive_score": "سالم و بی‌خط و خش"}},
                {"widget_type": "SELECTOR_ROW", "data": {"title": "سایر ویژگی‌ها و امکانات",
                 "action": {"payload": {"modal_page": {"widget_list": [
                     {"widget_type": "UNEXPANDABLE_ROW", "data": {"title": "معاینه فنی", "value": "۱۲ ماه"}}]}}}}}]},
        ]}
        f = divar.flatten_detail(j)
        self.assertEqual(f["attributes"]["موتور"], "سالم")
        self.assertEqual(f["attributes"]["بدنه"], "سالم و بی‌خط و خش")
        self.assertEqual(f["attributes"]["معاینه فنی"], "۱۲ ماه")
        self.assertEqual(f["description"], "بی رنگ به شرط کارشناسی")

class JalaliParse(unittest.TestCase):
    def test_anchors(self):
        self.assertEqual(tracker.jalali_to_gregorian(1405, 9, 23), datetime.date(2026, 12, 14))
        self.assertEqual(tracker.jalali_to_gregorian(1403, 1, 29), datetime.date(2024, 4, 17))
        self.assertEqual(tracker.jalali_to_gregorian(1403, 1, 1), datetime.date(2024, 3, 20))
        posted, bump = tracker.parse_posted_text("انتشار آگهی: ۲۳ آذر ۱۴۰۵، ۱۹:۲۰\nآخرین نردبان: ۲۳ آذر ۱۴۰۵، ۲۰:۰۰\nآخرین به‌روزرسانی: ۲۳ آذر ۱۴۰۵، ۲۰:۰۰")
        self.assertEqual(posted, "2026-12-14T15:50:00Z")  # Tehran UTC+03:30
        self.assertEqual(bump, "2026-12-14T16:30:00Z")
        self.assertEqual(tracker.parse_posted_text("garbage"), (None, None))
        self.assertEqual(tracker.parse_posted_text(None), (None, None))

class Lifecycle(unittest.TestCase):
    def setUp(self):
        self._orig_search = tracker.divar.search_page
        self._dir = tempfile.mkdtemp()
        self.c = tracker.connect(os.path.join(self._dir, "t.db"))
        self.pages = [([_row("tok1", "توافقی", red="نردبان شده")], {})]
        tracker.divar.search_page = lambda cat, city, pag: self.pages.pop(0) if self.pages else ([], {})

    def tearDown(self):
        tracker.divar.search_page = self._orig_search
        self.c.close()
        shutil.rmtree(self._dir, ignore_errors=True)

    def events(self, token, etype):
        return self.c.execute("SELECT COUNT(*) FROM listing_events WHERE token=? AND event_type=?",
                              (token, etype)).fetchone()[0]

    def test_first_seen_bumped_and_price_none_transitions(self):
        tracker.discover(self.c, "light", "1", 1)
        self.assertEqual(self.events("tok1", "bumped"), 1, "first-seen-red must fire bumped")
        listing = self.c.execute("SELECT * FROM listings WHERE token='tok1'").fetchone()
        self.assertIsNone(listing["initial_price"]); self.assertEqual(listing["city"], "تهران")

        self.pages = [([_row("tok1", "۱,۰۰۰ تومان")], {})]
        tracker.discover(self.c, "light", "1", 1)
        listing = self.c.execute("SELECT * FROM listings WHERE token='tok1'").fetchone()
        self.assertEqual(listing["initial_price"], 1000)
        self.assertEqual(self.events("tok1", "price_change"), 1, "توافقی->numeric must fire")

        self.pages = [([_row("tok1", "توافقی")], {})]
        tracker.discover(self.c, "light", "1", 1)
        listing = self.c.execute("SELECT * FROM listings WHERE token='tok1'").fetchone()
        self.assertIsNone(listing["latest_price"], "numeric->توافقی must not leave stale price")
        self.assertEqual(self.events("tok1", "price_change"), 2)

    def test_leaked_city_skipped_and_urgent_red_not_bumped(self):
        teh = _row("tokTeh", "۱,۰۰۰,۰۰۰,۰۰۰ تومان", city="تهران"); teh["top_desc"] = "کارکرد نمونه"
        self.pages = [([teh, _row("tokMash", "۱,۰۰۰,۰۰۰,۰۰۰ تومان", city="مشهد"),
                        _row("tokUrgent", "۱,۰۰۰,۰۰۰,۰۰۰ تومان", red="فوری")], {})]
        tracker.discover(self.c, "light", "1", 1)
        q = lambda t: self.c.execute("SELECT * FROM listings WHERE token=?", (t,)).fetchone()
        self.assertIsNotNone(q("tokTeh")); self.assertEqual(q("tokTeh")["top_desc"], "کارکرد نمونه")
        self.assertEqual(q("tokTeh")["target_city"], "1")
        self.assertIsNone(q("tokMash"), "leaked non-Tehran row must be skipped for target city 1")
        self.assertIsNotNone(q("tokUrgent"))
        self.assertEqual(self.events("tokUrgent", "bumped"), 0, "فوری badge is not a نردبان bump")
        snap = self.c.execute("SELECT leaked_skipped FROM market_snapshots ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(snap[0], 1)

    def test_relisted_after_removal(self):
        self.pages = [([_row("tok1", "۱,۰۰۰ تومان")], {})]
        tracker.discover(self.c, "light", "1", 1)
        tracker._apply_detail(self.c, "tok1", None)
        self.pages = [([_row("tok1", "۱,۰۰۰ تومان")], {})]
        tracker.discover(self.c, "light", "1", 1)
        self.assertEqual(self.events("tok1", "relisted"), 1)
        self.assertEqual(self.c.execute("SELECT status FROM listings WHERE token='tok1'").fetchone()[0], "active")

    def test_double_404_single_removed_event(self):
        self.pages = [([_row("tok1", "۱,۰۰۰ تومان")], {})]
        tracker.discover(self.c, "light", "1", 1)
        tracker._apply_detail(self.c, "tok1", None)
        tracker._apply_detail(self.c, "tok1", None)
        self.assertEqual(self.events("tok1", "removed"), 1)

class OldDbMigration(unittest.TestCase):
    def test_connect_migrates_preexisting_db(self):
        import sqlite3 as _s3
        d = tempfile.mkdtemp(); path = os.path.join(d, "old.db")
        raw = _s3.connect(path)
        raw.executescript("""
        CREATE TABLE listings(token TEXT PRIMARY KEY, category TEXT, city TEXT, district TEXT, title TEXT,
          first_seen_at TEXT, last_seen_at TEXT, disappeared_at TEXT, status TEXT DEFAULT 'active',
          initial_price INTEGER, latest_price INTEGER, price_raw TEXT, attributes TEXT,
          is_business INTEGER, red_text TEXT, last_detail_at TEXT, posted_text TEXT);
        CREATE TABLE listing_events(id INTEGER PRIMARY KEY, token TEXT, detected_at TEXT, event_type TEXT, old_value TEXT, new_value TEXT);
        CREATE TABLE market_snapshots(id INTEGER PRIMARY KEY, recorded_at TEXT, category TEXT, city TEXT, total_active_seen INTEGER, new_listings_count INTEGER);
        CREATE TABLE scrape_runs(run_id INTEGER PRIMARY KEY, started_at TEXT, ended_at TEXT, phase TEXT, category TEXT, city TEXT, items_fetched INTEGER DEFAULT 0, http_errors INTEGER DEFAULT 0, status TEXT);
        CREATE INDEX idx_listings_status_detail ON listings(status, last_detail_at);
        INSERT INTO listings(token,category,city,title,first_seen_at,last_seen_at,latest_price,posted_text)
          VALUES('old1','light','تهران','t','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z',1000,'انتشار آگهی: ۲۳ آذر ۱۴۰۵، ۱۹:۲۰');
        """)
        raw.commit(); raw.close()
        c = tracker.connect(path)
        try:
            cols = {r[1] for r in c.execute("PRAGMA table_info(listings)")}
            self.assertIn("target_city", cols); self.assertIn("posted_at", cols)
            row = c.execute("SELECT target_city, target_cat, posted_at, price_suspect FROM listings WHERE token='old1'").fetchone()
            self.assertEqual(tuple(row), ("1", "light", "2026-12-14T15:50:00Z", 1))
            idx = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertIn("idx_listings_target_detail", idx); self.assertIn("idx_events_token", idx)
        finally:
            c.close(); shutil.rmtree(d, ignore_errors=True)

class QueueScoping(unittest.TestCase):
    def setUp(self):
        self._orig_detail = tracker.divar.detail
        self._dir = tempfile.mkdtemp()
        self.c = tracker.connect(os.path.join(self._dir, "t.db"))

    def tearDown(self):
        tracker.divar.detail = self._orig_detail
        self.c.close()
        shutil.rmtree(self._dir, ignore_errors=True)

    def _insert(self, token, last_detail, next_retry=None, target_city="1", target_cat="light"):
        self.c.execute("INSERT INTO listings(token,category,city,title,first_seen_at,last_seen_at,status,last_detail_at,next_retry_at,target_cat,target_city) VALUES(?,?,?,?,?,?,'active',?,?,?,?)",
                       (token, target_cat, "تهران", "t", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", last_detail, next_retry, target_cat, target_city))
        self.c.commit()

    def _ld(self, token):
        return self.c.execute("SELECT last_detail_at FROM listings WHERE token=?", (token,)).fetchone()[0]

    def test_recheck_excludes_null_retry_and_other_target(self):
        old = "2020-01-01T00:00:00Z"
        self._insert("old", old)
        self._insert("nullt", None)
        self._insert("retryt", old, next_retry="2999-01-01T00:00:00Z")
        self._insert("othert", old, target_city="3")
        tracker.divar.detail = lambda tok: {"city": {"name": "تهران"}, "category": "light", "sections": []}
        done, errors, st = tracker.recheck(self.c, 10, 12, "light", "1")
        self.assertEqual((done, errors), (1, 0))
        self.assertNotEqual(self._ld("old"), old)
        self.assertEqual(self._ld("othert"), old)
        self.assertIsNone(self._ld("nullt"))

    def test_enrich_failure_backoff_poison_pill(self):
        self._insert("bad", None)
        def boom(tok):
            raise RuntimeError("boom")
        tracker.divar.detail = boom
        done, errors, st = tracker.enrich(self.c, 10, "light", "1")
        self.assertEqual((done, errors), (0, 1))
        row = self.c.execute("SELECT detail_errors, next_retry_at FROM listings WHERE token='bad'").fetchone()
        self.assertEqual(row[0], 1)
        self.assertIsNotNone(row[1]); self.assertGreater(row[1], tracker.now())
        done2, errors2, st2 = tracker.enrich(self.c, 10, "light", "1")
        self.assertEqual((done2, errors2), (0, 0), "backed-off token must not be retried next cycle")

    def test_cycle_multiple_cities(self):
        self.assertEqual(tracker.CITY_NAME_BY_ID["2"], "کرج")
        self.assertEqual(tracker.CITY_NAME_BY_ID["762"], "مراغه")
        orig = (tracker.discover, tracker.enrich, tracker.recheck)
        calls = []
        def fake_d(c, cat, city, pages):
            calls.append(("discover", city)); return (0, 48, "ok")
        def fake_e(c, limit, cat, city):
            calls.append(("enrich", city)); return (0, 0, "ok")
        def fake_r(c, limit, hours, cat, city):
            calls.append(("recheck", city)); return (0, 0, "ok")
        try:
            tracker.discover, tracker.enrich, tracker.recheck = fake_d, fake_e, fake_r
            args = types.SimpleNamespace(cat="light", city="1", cities=["1", "2", "762"], pages=6, enrich=80, recheck=100, recheck_hours=72)
            self.assertEqual(tracker.cycle(self.c, args), "ok")
            self.assertEqual(calls, [("discover", "1"), ("enrich", "1"), ("recheck", "1"),
                                     ("discover", "2"), ("enrich", "2"), ("recheck", "2"),
                                     ("discover", "762"), ("enrich", "762"), ("recheck", "762")])
        finally:
            tracker.discover, tracker.enrich, tracker.recheck = orig

    def test_cycle_rate_limited_skips_recheck(self):
        orig = (tracker.discover, tracker.enrich, tracker.recheck)
        called = []
        try:
            tracker.discover = lambda c, cat, city, pages: (0, 48, "ok")
            tracker.enrich = lambda c, limit, cat, city: (0, 1, "rate_limited")
            tracker.recheck = lambda *a: called.append(1)
            args = types.SimpleNamespace(cat="light", city="1", pages=6, enrich=80, recheck=100, recheck_hours=72)
            self.assertEqual(tracker.cycle(self.c, args), "rate_limited")
            self.assertEqual(called, [])
        finally:
            tracker.discover, tracker.enrich, tracker.recheck = orig

if __name__ == "__main__":
    unittest.main()
