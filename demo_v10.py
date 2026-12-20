"""
demo_v10.py - the demo content of version 1.10, added once to a new database or to a database of an earlier version
(the same "claim a settings key" rule as demo_v3.py ... demo_v9.py). All people, firms and numbers are fictional;
the network addresses are documentation addresses (RFC 5737) and the e-mail addresses end with .example.

    * the demo customer: two signed-in devices, a saved test card (Visa 4242, test gateway), a price alert,
      an invitation code and a friend who joined with it
    * questions and answers on three products of the demo seller, one question still waiting
    * drawn photos (initials, not real faces) of four workers for the clock-in screen
    * files that the safety check let through or refused (one EICAR test file)
    * one courier step that was done without network and sent later
    * two drawn pictures in the gallery of pages (one used in the draft of the Returns page)
"""

import io
import random
from datetime import datetime, timedelta

from core import ShopError, now

QUESTIONS = [("Is this good for a long trip of 10 hours?", "Yes. Many customers use it on long trips; the battery lasts "
              "about 12 hours."),
             ("Can I return it if the size is wrong?", "Yes, within 7 days. Open the order and press Return this order."),
             ("Does it come with a bill for my company?", "Yes, a GST tax invoice is in the order page. Add your GSTIN "
              "before you pay."),
             ("Is the colour the same as in the picture?", "")]
AVATAR_COLOURS = [(255, 107, 53), (29, 43, 83), (46, 125, 50), (37, 99, 235)]


def ensure_v10(store):
    with store.db() as conn:
        claimed = conn.execute("INSERT INTO settings (key, value) VALUES ('v10_demo', ?) ON CONFLICT (key) DO NOTHING",
                               (now(),)).rowcount
        if not claimed:
            return False
    for part in (_customer, _questions, _photos, _scans, _offline, _pictures):
        try:
            part(store)
        except (ShopError, LookupError, TypeError, ValueError):     # the demo goes on without this part
            pass
    return True


def _uid(store, email):
    u = store.find_user(email)
    return u["id"] if u else None


def _ago(**kw):
    return (datetime.now() - timedelta(**kw)).strftime("%Y-%m-%d %H:%M:%S")


def _customer(store):
    uid = _uid(store, "demo@example.com")
    if not uid:
        return
    with store.db() as conn:
        for device, agent, net, how, days in (("Chrome on Windows", "Chrome/131 Windows", "203.0.113.0/24", "Password", 20),
                                              ("Safari on iPhone", "iPhone Safari/604", "198.51.100.0/24", "Passkey", 2)):
            conn.execute("INSERT INTO user_sessions (sid, user_id, how, device, agent, net, created_at, last_seen) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (f"demo-{device[:6].lower()}-{uid}", uid, how, device, agent, net,
                                                            _ago(days=days), _ago(hours=days)))
        conn.execute("INSERT INTO saved_cards (user_id, gateway, token, brand, last4, exp_month, exp_year, created_at) "
                     "VALUES (?, 'test', 'tcard_demo4242', 'Visa', '4242', 12, ?, ?)", (uid, datetime.now().year + 3, _ago(days=9)))
        p = conn.execute("SELECT id, price FROM products WHERE active = 1 AND approved = 1 ORDER BY rating_count DESC LIMIT 1").fetchone()
        if p:
            conn.execute("INSERT INTO product_watches (user_id, product_id, kind, price_then, created_at) VALUES "
                         "(?, ?, 'price', ?, ?)", (uid, p["id"], p["price"], _ago(days=3)))
    code = store.referral_code(uid)
    try:
        friend = store.register("Neha Joshi", "neha.joshi@friends.example", "9811230456", "Demo@1234", when=_ago(days=6))
    except ShopError:
        friend = _uid(store, "neha.joshi@friends.example")
    if friend:
        store.use_referral(friend, code)


def _questions(store):
    seller = _uid(store, "seller@example.com")
    shop = store.seller_of(seller) if seller else None
    if not shop:
        return
    with store.db() as conn:
        prods = [r["id"] for r in conn.execute("SELECT id FROM products WHERE seller_id = ? AND approved = 1 ORDER BY id LIMIT 3",
                                               (shop["id"],))]
        askers = [r["id"] for r in conn.execute("SELECT id FROM users WHERE email LIKE '%@example.com' AND is_admin = 0 "
                                                "AND id != ? ORDER BY id LIMIT 4", (seller,))]
    if not prods or not askers:
        return
    for i, (q, a) in enumerate(QUESTIONS):
        with store.db() as conn:
            qid = conn.execute("INSERT INTO product_questions (product_id, user_id, question, created_at) VALUES (?, ?, ?, ?)",
                               (prods[i % len(prods)], askers[i % len(askers)], q, _ago(days=8 - i))).lastrowid
        if a:
            store.answer_question(seller, qid, a)


def _photos(store):
    from PIL import Image, ImageDraw
    with store.db() as conn:
        rows = conn.execute("SELECT s.id, u.name FROM staff s JOIN users u ON u.id = s.user_id WHERE s.status = 'Active' "
                            "ORDER BY s.id LIMIT 4").fetchall()
    for i, r in enumerate(rows):
        img = Image.new("RGB", (320, 320), AVATAR_COLOURS[i % len(AVATAR_COLOURS)])
        d = ImageDraw.Draw(img)
        initials = "".join(w[0] for w in r["name"].split()[:2]).upper()
        try:
            from PIL import ImageFont
            font = ImageFont.load_default(size=120)
        except (TypeError, OSError):
            font = None
        d.text((160, 160), initials, fill="white", anchor="mm", font=font)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=85)
        store.save_media(f"private/staff/{r['id']}.jpg", "image/jpeg", buf.getvalue())
        with store.db() as conn:
            conn.execute("INSERT INTO staff_photos (staff_id, media, face, by_user, at) VALUES (?, ?, 0, NULL, ?) "
                         "ON CONFLICT (staff_id) DO NOTHING", (r["id"], f"private/staff/{r['id']}.jpg", _ago(days=5)))


def _scans(store):
    # Reproducible sample, no credentials or private codes.
    rng = random.Random(10)  # nosec B311
    rows = [("help desk", "box-photo.jpg", 184_220, 1, "", "built-in"), ("/seller/import", "winter-stock.csv", 6_410, 1, "", "built-in"),
            ("help desk", "invoice.pdf", 92_118, 1, "", "built-in"),
            ("/seller/import", "eicar-test.csv", 68, 0, "The file contains the EICAR test virus.", "built-in"),
            ("/staff/photo", "me.png", 230_001, 1, "", "built-in"),
            ("/admin/site/upload", "setup.exe", 51_200, 0, "The file is a Windows program, not a document or a picture.", "built-in")]
    with store.db() as conn:
        for i, (what, name, size, ok, reason, engine) in enumerate(rows):
            conn.execute("INSERT INTO file_scans (what, name, size, ok, reason, engine, by_user, at) VALUES (?, ?, ?, ?, ?, ?, NULL, ?)",
                         (what, name, size, ok, reason, engine, _ago(days=6 - i, minutes=rng.randrange(600))))


def _offline(store):
    with store.db() as conn:
        s = conn.execute("SELECT s.number, s.courier_id FROM shipments s WHERE s.courier_id IS NOT NULL ORDER BY s.id LIMIT 1").fetchone()
    if s:
        store.courier_offline_step(s["courier_id"], "qdemo00offline1", s["number"], "pickup", _ago(days=1, minutes=12))
        store.courier_offline_result("qdemo00offline1", "Picked up. Drive safely!")


def _pictures(store):
    """Two simple drawn pictures (shapes only) for the gallery; the first is used in the draft of the Returns page."""
    from PIL import Image, ImageDraw
    for name, sky, ground in (("site/pic-demo-hub.jpg", (29, 43, 83), (255, 107, 53)),
                              ("site/pic-demo-van.jpg", (230, 240, 250), (46, 125, 50))):
        img = Image.new("RGB", (1200, 600), sky)
        d = ImageDraw.Draw(img)
        d.rectangle([0, 420, 1200, 600], fill=ground)
        d.rectangle([380, 220, 820, 430], fill=(245, 245, 245))                    # a building or a van
        d.polygon([(360, 230), (600, 120), (840, 230)], fill=(200, 200, 200))
        d.rectangle([560, 320, 640, 430], fill=(90, 90, 90))
        for x in (420, 700):
            d.rectangle([x, 260, x + 80, 310], fill=(255, 216, 20))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=80)
        store.save_media(name, "image/jpeg", buf.getvalue())
    with store.db() as conn:
        conn.execute("UPDATE site_pages SET draft_body = draft_body || ? WHERE slug = 'returns' AND lang = 'en' AND draft_body != ''",
                     ("\n\n![The Ambala hub, where returned shoes can be handed in](/img/site/pic-demo-hub.jpg)",))
