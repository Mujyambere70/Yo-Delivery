"""Integration and transaction checks for Yo Delivery 2.2."""
from datetime import datetime, timedelta
import io
import unittest

from PIL import Image, ImageChops
from werkzeug.datastructures import FileStorage

import support
from core import ShopError
import images
from test_store import ADDR
from v2_2 import V22Mixin


class TestStudio(unittest.TestCase):
    def test_similarity(self):
        compare = V22Mixin.similarity
        self.assertEqual(compare("", ""), 0)
        self.assertAlmostEqual(compare("A blue BAG!", "a blue bag"), 1)
        self.assertLess(compare("A blue bag", "phone charger"), .8)

    def test_sentiment(self):
        score = V22Mixin.review_score
        self.assertLessEqual(score(2, "Broken charger"), -3)
        self.assertLessEqual(score(2, "Пришел брак"), -3)
        self.assertGreater(score(2, "not broken"), -3)
        self.assertGreater(score(5, "Хорошо"), 0)

    def test_watermark(self):
        photo = Image.new("RGB", (800, 800), "white")
        self.assertIs(V22Mixin.watermark_view(photo, {}), photo)
        stamped = V22Mixin.watermark_view(photo, {"watermark": 1, "shop_name": "Kigali"})
        self.assertTrue(ImageChops.difference(photo, stamped).getbbox())

    def test_image_disguise(self):
        buf = io.BytesIO()
        Image.new("RGB", (4, 4)).save(buf, "GIF")
        buf.seek(0)
        with self.assertRaises(ShopError):
            images._open(FileStorage(buf, filename="disguised.jpg"))


class TestRelease22(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = support.make_app()
        cls.s = cls.app.store
        cls.uid = cls.s.register("Test Buyer", "buyer22@example.com", "9891111122", "Secret123")
        cls.addClassCleanup(cls.s.database.close)

    def test_catalogue(self):
        self.assertEqual(self.s.spellcheck("wireles")["wireles"], "wireless")
        self.assertEqual(self.s.lookup_code("missing"), {})
        self.assertEqual(self.s.spellcheck("wireless"), {})

    def test_kit_filters(self):
        self.s.ensure_v22()
        self.assertEqual(len(self.s.meals()), 3)
        self.assertEqual(len(self.s.meals("vegan")), 2)
        self.assertEqual(self.s.meals(budget="0.01"), [])
        for bad in ("NaN", "-1", "1.234"):
            with self.assertRaises(ShopError):
                self.s.meals(budget=bad)

    def test_cart_rollback(self):
        items = self.s.meals("vegan")[0]["items_list"]
        self.s.save_cart(self.uid, {items[-1]["id"]: 10})
        with self.assertRaises(ShopError):
            self.s.add_meal(self.uid, "bread")
        self.assertEqual(self.s.get_cart(self.uid), {items[-1]["id"]: 10})
        self.s.save_cart(self.uid, {})
        self.s.add_meal(self.uid, "bread")
        self.assertEqual(self.s.get_cart(self.uid), {i["id"]: 1 for i in items})

    def test_fare_history(self):
        for i in range(1, 4):
            self.assertIn("Not enough", self.s.fare_hint(99991, 500, f"2026-03-0{i}"))
        self.assertIn("Below", self.s.fare_hint(99991, 400, "2026-03-04"))
        self.assertIn("Above", self.s.fare_hint(99991, 700, "2026-03-04"))
        self.assertIn("Not enough", self.s.fare_hint(99992, 700, "2026-03-04"))

    def test_review_once(self):
        tea = self.s.get_product(slug="teatime-assam-500g")
        with self.assertRaises(ShopError):
            self.s.add_review(self.uid, tea.id, 1, "Bad", "Broken item, refund")
        self.s.save_cart(self.uid, {tea.id: 1})
        number = self.s.place_order(self.uid, self.s.add_address(self.uid, ADDR), "cod")
        with self.s.db() as conn:
            conn.execute("UPDATE orders SET placed_at=? WHERE number=?",
                         ((datetime.now()-timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S"), number))
        self.s.add_review(self.uid, tea.id, 1, "Bad", "Broken item, refund")
        with self.s.db() as conn:
            rid = conn.execute("SELECT id FROM reviews WHERE user_id=?", (self.uid,)).fetchone()[0]
            self.assertIsNone(self.s.review_followup(conn, rid))
        self.assertEqual(len(self.s.my_support_tickets(self.uid)), 1)

    def test_games(self):
        play = self.s.play_daily
        start = datetime(2026, 8, 2, 9)
        points = self.s.points(self.uid)
        for kind in ("code", "typing", "word"):
            state = play(self.uid, kind, "", clock=start)
            with self.s.db() as conn:
                answer = conn.execute("SELECT answer FROM daily_games WHERE user_id=? AND kind=?",
                                      (self.uid, kind)).fetchone()[0]
            if kind == "typing":
                with self.assertRaises(ShopError):
                    play(self.uid, kind, "0", answer, start)
            for guess in dict.fromkeys(answer) if kind == "word" else [answer]:
                state = play(self.uid, kind, str(state["version"]), guess, start + timedelta(seconds=8))
            self.assertEqual(state["result"], "won")
            with self.assertRaises(ShopError):
                play(self.uid, kind, "0", answer, start)
        self.assertEqual(self.s.points(self.uid) - points, 15)

    def test_invalid_moves(self):
        for kind in ("unknown", "code", "word"):
            with self.assertRaises(ShopError):
                self.s.play_daily(self.uid, kind, "42", "fake")

    def test_protected_routes(self):
        c = self.app.test_client()
        self.assertEqual(c.get("/meals").status_code, 200)
        for path in ("/api/v2/spellcheck", "/rewards/games"):
            self.assertEqual(c.get(path).status_code, 302)
        for path in ("/meals", "/rewards/games", "/seller/products/check"):
            self.assertEqual(c.post(path).status_code, 400)
        support.login(c, "seller@example.com", "Seller@1234")
        self.assertEqual(c.get("/api/v2/spellcheck?text=wireles").json, {"wireles": "wireless"})
        r = c.get("/seller/products/new")
        self.assertIn(b"parcel_measure.js", r.data)
        self.assertIn("wasm-unsafe-eval", r.headers["Content-Security-Policy"])

    def test_version(self):
        self.assertEqual(self.app.test_client().get("/healthz").json["version"], "2.2")
