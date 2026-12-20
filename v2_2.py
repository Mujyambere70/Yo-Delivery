"""Yo Delivery 2.2. Shared listing tools, meal kits, fares and daily rewards."""
from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import csv
import difflib
import io
import json
import math
import re
import secrets

from PIL import Image, ImageDraw, ImageFont
from core import ShopError, now

V22_TABLES = ["listing_details", "review_cases", "meal_kits", "ticket_price_history", "daily_games"]
V22_SCHEMA = """
CREATE TABLE IF NOT EXISTS daily_games (user_id INTEGER NOT NULL, day TEXT NOT NULL, kind TEXT NOT NULL,
 answer TEXT NOT NULL, started INTEGER NOT NULL, turns TEXT NOT NULL DEFAULT '[]', result TEXT NOT NULL DEFAULT '',
 PRIMARY KEY(user_id,day,kind));
CREATE TABLE IF NOT EXISTS meal_kits (code TEXT PRIMARY KEY, name TEXT NOT NULL, diet TEXT NOT NULL, ingredients TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ticket_price_history (trip_id INTEGER NOT NULL, day TEXT NOT NULL, amount INTEGER NOT NULL, PRIMARY KEY(trip_id,day));
CREATE TABLE IF NOT EXISTS review_cases (review_id INTEGER PRIMARY KEY, number TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS listing_details (
    product_id INTEGER PRIMARY KEY REFERENCES products(id) ON DELETE CASCADE,
    sku TEXT NOT NULL, length_cm INTEGER NOT NULL, width_cm INTEGER NOT NULL,
    match_id INTEGER NOT NULL DEFAULT 0, similarity INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS listing_sku ON listing_details(sku);
"""


def words(text):
    return re.findall(r"[^\W\d_]+", text.casefold())


class V22Mixin:
    @staticmethod
    def product_paise(value):
        try:
            number = Decimal(str(value))
            if not number.is_finite() or number.copy_abs() > Decimal("21474836.47"):
                raise ValueError
            return int((number * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        except InvalidOperation:
            raise ValueError from None


    @staticmethod
    def csv_text(header, rows):
        """Share escaping across downloads, keeping signed amounts numeric."""
        def cell(value):
            if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
                if not re.fullmatch(r"[+-]?[0-9]+(?:[.][0-9]+)?", value):
                    return "'" + value
            return value

        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(header)
        writer.writerows(map(cell, row) for row in rows)
        return output.getvalue()


    def _count_rate_hit(self, name, who, limit, slot, network=False):
        """One increment per request, including simultaneous first visits."""
        prefix = name + ("@" if network else ":")
        bucket = (prefix + str(who))[:120]
        with self.db() as conn:
            hits = conn.execute(
                "INSERT INTO rate_hits (bucket, slot, n) VALUES (?, ?, 1) "
                "ON CONFLICT (bucket, slot) DO UPDATE SET n = rate_hits.n + 1 RETURNING n",
                (bucket, slot)).fetchone()[0]
            if hits == 1 and slot % 7 == 0:
                # A slot number only has meaning within its own window length.
                conn.execute("DELETE FROM rate_hits WHERE bucket LIKE ? AND slot < ?",
                             (prefix + "%", slot - 2))
            if hits == limit + 1:
                what = name + " (network)" if network else name
                conn.execute("INSERT INTO rate_blocks (what, who, at) VALUES (?, ?, ?)",
                             (what, str(who)[:80], now()))
            return hits <= limit

    @staticmethod
    def visible_tables(conn):
        return sorted(t for t in conn.tables() if not t.startswith("sqlite_")
                      and re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", t))

    def tables(self):
        # Table identifiers come only from the validated schema. Chunk for SQLite's compound limit.
        with self.db() as conn:
            names = self.visible_tables(conn)
            counts = []
            for offset in range(0, len(names), 100):
                group = names[offset:offset + 100]
                # Schema names checked against identifier pattern and visibility rules.
                sql = " UNION ALL ".join('SELECT ?, COUNT(*) FROM "' + name + '"' for name in group)  # nosec B608
                counts.extend((r[0], r[1]) for r in conn.execute(sql, group))
            return sorted(counts)

    def listing_details(self, pid):
        with self.db() as conn:
            row = conn.execute("SELECT * FROM listing_details WHERE product_id=?", (pid,)).fetchone()
        return dict(row) if row else {}

    def lookup_code(self, sku):
        with self.db() as conn:
            row = conn.execute("SELECT p.name,p.category FROM listing_details d JOIN products p ON p.id=d.product_id "
                               "JOIN sellers s ON s.id=p.seller_id WHERE d.sku=? AND p.active=1 AND p.approved=1 "
                               "AND s.status='Approved' ORDER BY p.id LIMIT 1", (sku,)).fetchone()
        return dict(row) if row else {}

    def spellcheck(self, text):
        vocab = set(words("delivery original wireless bluetooth portable charger charging battery cotton premium "
                          "waterproof comfortable quality lightweight product warranty included adjustable "
                          "stainless steel smartphone headphones storage packaging rechargeable"))
        with self.db() as conn:
            for row in conn.execute("SELECT name,brand,tags FROM products WHERE approved=1 AND active=1"):
                vocab.update(words(" ".join((row["name"], row["brand"], row["tags"] or ""))))
        choices = sorted(vocab)
        result = {}
        for word in dict.fromkeys(words(text[:2000])):
            if 5 <= len(word) <= 32 and word not in vocab:
                matches = difflib.get_close_matches(word, choices, n=1, cutoff=.82)
                if matches:
                    result[word] = matches[0]
            if len(result) == 8:
                break
        return result

    def save_seller_product(self, seller_id, f, product_id=None):
        sku = f.get("sku", "").strip()
        if len(sku) > 80 or not sku.isprintable():
            raise ShopError("Invalid product code.")
        try:
            length, width = (int(f.get(k) or 0) for k in ("length_cm", "width_cm"))
            if not (0 <= width <= 120 and 0 <= length <= 120):
                raise ValueError
        except ValueError:
            raise ShopError("Check parcel dimensions.") from None
        slug = super().save_seller_product(seller_id, f, product_id)
        match, score = self.closest_listing(seller_id, f.get("about", ""))
        with self.db() as conn:
            pid = conn.execute("SELECT id FROM products WHERE slug=? AND seller_id=?", (slug, seller_id)).fetchone()[0]
            conn.execute("INSERT INTO listing_details(product_id,sku,length_cm,width_cm,match_id,similarity) VALUES(?,?,?,?,?,?) "
                         "ON CONFLICT(product_id) DO UPDATE SET sku=excluded.sku,length_cm=excluded.length_cm,"
                         "width_cm=excluded.width_cm,match_id=excluded.match_id,similarity=excluded.similarity",
                         (pid, sku, length, width, match, score))
        return slug

    def update_shop(self, seller_id, f):
        super().update_shop(seller_id, f)
        with self.db() as conn:
            conn.execute("UPDATE sellers SET watermark=? WHERE id=?", (int(f.get("watermark") == "yes"), seller_id))

    @staticmethod
    def watermark_view(view, shop):
        if not shop or not shop.get("watermark"):
            return view
        text = shop["shop_name"][:60]
        layer = Image.new("RGBA", view.size)
        draw = ImageDraw.Draw(layer)
        size = min(view.width // 19, int(view.width * .86 / max(len(text), 1)))
        try:
            font = ImageFont.truetype("DejaVuSans.ttf", max(10, size))
        except OSError:
            font = ImageFont.load_default(size=max(10, size))
        draw.text((view.width // 2, view.height * .92), text, anchor="mm", font=font,
                  fill=(255, 255, 255, 125), stroke_width=1, stroke_fill=(0, 0, 0, 105))
        return Image.alpha_composite(view.convert("RGBA"), layer).convert("RGB")

    @staticmethod
    def similarity(left, right):
        a, b = words(left), words(right)
        if not a or not b:
            return 0
        x, y = Counter(a), Counter(b)
        dot = sum(n * y[w] for w, n in x.items())
        cosine = dot / math.sqrt(sum(n*n for n in x.values()) * sum(n*n for n in y.values()))
        order = difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()
        return (cosine + order) / 2

    def closest_listing(self, seller_id, description):
        with self.db() as conn:
            rows = conn.execute("SELECT p.id,p.about FROM products p JOIN sellers s ON s.id=p.seller_id "
                                "WHERE p.seller_id<>? AND p.active=1 AND p.approved=1 AND s.status='Approved' "
                                "ORDER BY p.id", (seller_id,)).fetchall()
        best, match = .8, 0
        for row in rows:
            score = self.similarity(description, " ".join(json.loads(row["about"])))
            if score > best:
                best, match = score, row["id"]
        return match, math.ceil(best * 100) if match else 0

    def copied_listings(self):
        with self.db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT d.*,p.name FROM listing_details d JOIN products p ON p.id=d.product_id "
                "WHERE d.similarity>80 AND p.approved=0 ORDER BY d.similarity DESC")]

    @staticmethod
    def review_score(stars, text):
        negative = {"broken", "terrible", "awful", "bad", "damaged", "defective", "refund", "useless",
                    "плохо", "ужасно", "брак", "сломан", "сломано", "поврежден", "возврат", "ужасный"}
        positive = {"good", "great", "excellent", "perfect", "отлично", "хорошо", "прекрасно"}
        tokens = words(text)
        score = 2 * (stars - 3)
        for i, word in enumerate(tokens):
            delta = int(word in positive) - int(word in negative)
            score += -delta if i and tokens[i-1] in ("not", "не") else delta
        return score

    def review_followup(self, conn, review_id):
        row = conn.execute("SELECT * FROM reviews WHERE id=? AND verified=1 AND user_id IS NOT NULL",
                           (review_id,)).fetchone()
        if not row or row["rating"] > 2 or self.review_score(row["rating"], row["title"]+" "+row["body"]) > -3:
            return
        if not conn.execute("INSERT INTO review_cases(review_id) VALUES(?) ON CONFLICT(review_id) DO NOTHING",
                            (review_id,)).rowcount:
            return
        number = self._insert_support(conn, row["user_id"], "order", row["title"], row["body"],
                                      f"REVIEW {review_id}", "Urgent", now())
        conn.execute("UPDATE review_cases SET number=? WHERE review_id=?", (number, review_id))
        return number
    def ensure_v22(self):
        recipes = [
            ("fruit", "Apple and banana salad", "vegan", "farmfresh-apples-1kg farmfresh-bananas"),
            ("rice", "Banana rice pudding", "vegetarian", "farmfresh-basmati-5kg dailydairy-milk-1l farmfresh-bananas"),
            ("bread", "Pan flatbread", "vegan", "farmfresh-atta-10kg golddrop-sunflower-1l"),
        ]
        with self.db() as conn:
            conn.executemany("INSERT INTO meal_kits(code,name,diet,ingredients) VALUES(?,?,?,?) "
                             "ON CONFLICT(code) DO NOTHING", recipes)

    @staticmethod
    def _kits(conn):
        items = {r["slug"]: dict(r) for r in conn.execute(
            "SELECT p.id,p.slug,p.name,p.price,p.stock FROM products p LEFT JOIN sellers s ON s.id=p.seller_id "
            "WHERE p.category='grocery' AND p.active=1 AND p.approved=1 AND p.stock>0 "
            "AND (p.seller_id IS NULL OR s.status='Approved')")}
        for kit in conn.execute("SELECT * FROM meal_kits ORDER BY code"):
            ingredients = kit["ingredients"].split()
            if ingredients and all(slug in items for slug in ingredients):
                yield dict(code=kit["code"], name=kit["name"], diet=kit["diet"],
                           items_list=[items[k] for k in ingredients], price=sum(items[k]["price"] for k in ingredients))

    def meals(self, diet="", budget=""):
        if budget and not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,2})?", budget):
            raise ShopError("Check your budget.")
        limit = int(Decimal(budget) * 100) if budget else None
        with self.db() as conn:
            return [k for k in self._kits(conn) if (not diet or k["diet"] == diet)
                    and (limit is None or k["price"] <= limit)]

    def add_meal(self, uid, code):
        from store import MAX_QTY
        with self.db() as conn:
            # Lock the buyer first. Recheck every quantity when the kit is added.
            conn.execute("UPDATE users SET id=id WHERE id=?", (uid,))
            kit = next((k for k in self._kits(conn) if k["code"] == code), None)
            if not kit:
                raise ShopError("Meal unavailable.")
            for item in kit["items_list"]:
                if not conn.execute("INSERT INTO cart(user_id, product_id, qty) VALUES(?,?,1) "
                                    "ON CONFLICT(user_id,product_id) DO UPDATE SET qty=cart.qty+1 WHERE cart.qty<?",
                                    (uid, item["id"], min(item["stock"], MAX_QTY))).rowcount:
                    raise ShopError("Meal unavailable.")
            conn.execute("INSERT INTO cart_touch(user_id,at) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET "
                         "at=excluded.at", (uid, now()))

    def fare_hint(self, trip_id, amount, day):
        with self.db() as conn:
            conn.execute("INSERT INTO ticket_price_history(trip_id,day,amount) VALUES(?,?,?) "
                         "ON CONFLICT(trip_id,day) DO UPDATE SET amount=excluded.amount WHERE "
                         "ticket_price_history.amount<>excluded.amount", (trip_id, day, amount))
            previous = [r[0] for r in conn.execute("SELECT amount FROM ticket_price_history WHERE trip_id=? "
                                                   "AND day<? ORDER BY day DESC LIMIT 7", (trip_id, day))]
        if len(previous) < 3:
            return "Not enough price history."
        difference = amount * len(previous) - sum(previous)
        if abs(difference) * 100 <= sum(previous) * 2:
            return "Near the recent average"
        return "Below the recent average" if difference < 0 else "Above the recent average"

    def seat_map(self, trip_id, at=None):
        trip, sections = super().seat_map(trip_id, at)
        if trip["bookable"]:
            trip["hint"] = self.fare_hint(trip_id, trip["cheapest"], (at or datetime.now()).date().isoformat())
        return trip, sections

    def play_daily(self, uid, kind, version, guess="", clock=None):
        """One persistent puzzle of each kind per day. Compare-and-swap each turn."""
        if kind not in ("code", "word", "typing"):
            raise ShopError("Invalid move.")
        clock = clock or datetime.now()
        day = clock.date().isoformat()
        instant = int(clock.timestamp())
        with self.db() as conn:
            if version == "":
                if kind == "code":
                    secret = "".join(secrets.choice("123456") for _ in range(4))
                elif kind == "word":
                    secret = secrets.choice(("parcel", "driver", "market", "ticket", "wallet", "basket", "travel"))
                else:
                    secret = " ".join(secrets.choice(("blue", "green", "home", "shop", "post", "road", "ship"))
                                      for _ in range(7))
                conn.execute("INSERT INTO daily_games(user_id,day,kind,answer,started) VALUES(?,?,?,?,?) "
                             "ON CONFLICT(user_id,day,kind) DO NOTHING", (uid, day, kind, secret, instant))
            row = conn.execute("SELECT * FROM daily_games WHERE user_id=? AND day=? AND kind=?",
                               (uid, day, kind)).fetchone()
            if not row:
                raise ShopError("Invalid move.")
            answer = row["answer"]
            turns = json.loads(row["turns"])
            result = row["result"]
            if version != "":
                if result or str(len(turns)) != version:
                    raise ShopError("Invalid move.")
                guess = guess.strip().lower()
                if kind == "code":
                    if not re.fullmatch("[1-6]{4}", guess):
                        raise ShopError("Invalid move.")
                    exact = sum(a == b for a, b in zip(answer, guess))
                    partial = sum((Counter(answer) & Counter(guess)).values()) - exact
                    turns.append(f"{guess} · {exact} / {partial}")
                    won, lost = exact == 4, len(turns) >= 10
                elif kind == "word":
                    if not re.fullmatch("[a-z]", guess) or guess in turns:
                        raise ShopError("Invalid move.")
                    turns.append(guess)
                    won, lost = set(answer) <= set(turns), len(set(turns) - set(answer)) >= 6
                else:
                    elapsed = instant - row["started"]
                    if elapsed < 2:
                        raise ShopError("Invalid move.")
                    turns.append(str(elapsed))
                    won, lost = guess == answer and elapsed <= 45, True
                result = "won" if won else "lost" if lost else ""
                if not conn.execute("UPDATE daily_games SET turns=?,result=? WHERE user_id=? AND day=? AND kind=? "
                                    "AND result='' AND turns=?", (json.dumps(turns), result, uid, day, kind,
                                                                  row["turns"])).rowcount:
                    raise ShopError("Invalid move.")
                if won:
                    self.add_points(conn, uid, 5, "Daily games", day + "/" + kind, once=True)
            prompt = ""
            if kind == "typing" or result:
                prompt = answer
            elif kind == "word":
                prompt = " ".join(c if c in turns else "_" for c in answer)
            return dict(version=len(turns), prompt=prompt, turns=turns, result=result,
                        remaining=max(0, 45 - (instant - row["started"])) if kind == "typing" else None)

    def housekeeping(self, today=None):
        done = super().housekeeping(today)
        if done is not None and self.claim_period("last_v22_cleanup", datetime.now().date().isoformat()):
            with self.db() as conn:
                cutoff = (datetime.now().date() - timedelta(days=90)).isoformat()
                conn.execute("DELETE FROM daily_games WHERE day<?", (cutoff,))
                conn.execute("DELETE FROM ticket_price_history WHERE day<?", (cutoff,))
        return done
