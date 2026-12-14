import os, sys, tempfile, unittest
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
        self.assertEqual(f["attributes"]["قیمت پایه"], "\u200f۱,۰۰۰ تومان")
        self.assertEqual(f["attributes"]["رنگ"], "سفید")
        self.assertIn("انتشار آگهی", f["posted_text"])
        self.assertEqual(f["city"], "تهران")

class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.c = tracker.connect(os.path.join(tempfile.mkdtemp(), "t.db"))
        self.pages = [([_row("tok1", "توافقی", red="نردبان شده")], {})]
        tracker.divar.search_page = lambda cat, city, pag: self.pages.pop(0) if self.pages else ([], {})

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

    def test_double_404_single_removed_event(self):
        self.pages = [([_row("tok1", "۱,۰۰۰ تومان")], {})]
        tracker.discover(self.c, "light", "1", 1)
        tracker._apply_detail(self.c, "tok1", None)
        tracker._apply_detail(self.c, "tok1", None)
        self.assertEqual(self.events("tok1", "removed"), 1)

if __name__ == "__main__":
    unittest.main()
