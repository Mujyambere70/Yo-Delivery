"""
v10.py - version 1.10 (mixin class used by Store): the steps that came out of the review of version 1.9.

Sign-in   1 sign in or create an account with Google, Microsoft, Apple, Facebook, Yandex or GitHub (sso.py)
          2 passkeys - fingerprint, face or PIN of the device instead of a password (passkeys.py)
          3 the list of signed-in devices, "sign out everywhere else" and an alert for a new device
Help desk 4 live chat over a WebSocket (the 5-second check stays as the fallback)
          5 every uploaded file is checked for viruses and hidden programs (filescan.py, ClamAV when there is one)
          6 help search by meaning (a small LSA model with numpy) and with words of the same meaning
Search    7 words of the same meaning that the staff can edit; typing mistakes in every alphabet (Cyrillic,
            Devanagari ...); search inside the descriptions and the translated product texts
Money     8 saved cards (only a token of the payment provider) and paying with one click
Maps      9 the expected arrival time on the parcel map and the ticket map
          10 the courier app keeps the steps done without network and sends them later
People    11 working-time rules of each country, checked for planned shifts and swaps
          12 first-days checklist by job (courier, help desk, finance, hub ...)
          13 public holidays read from an official calendar service (Nager.Date)
          14 the photo of the worker on the clock-in screen
Sellers   15 a CSV file can also change existing products; pictures by web address (checked, no internal addresses)
          16 a second person approves a page draft before it is published; a gallery of pictures
Quality   17 the restore test of the backup also works on PostgreSQL (in a temporary schema)
          18 every machine reports itself to the status page; limits also per network (not only per address)
          19 the release check runs in the deploy workflow before the new version goes live
Extras    20 "tell me when the price drops" and "tell me when it is back in stock"
          21 a reminder for a cart that was left   22 questions and answers on product pages   23 invite a friend
"""


import logging
import csv
import hashlib
import http.client
import io
import ipaddress
import json
import math
import re
import secrets
import socket
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

import filescan
import passkeys as PK
import sso
import v9 as V9
from core import ShopError, now

RELEASE = "1.10"            # release names: 1.1 ... 1.10, then 2.1 ... 2.10 (see README)

V10_SCHEMA = """
CREATE TABLE IF NOT EXISTS user_identities (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id), provider TEXT NOT NULL,
    subject TEXT NOT NULL, email TEXT NOT NULL DEFAULT '', name TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
    last_used TEXT NOT NULL DEFAULT '', UNIQUE (provider, subject)
);
CREATE INDEX IF NOT EXISTS idx_identities_user ON user_identities(user_id);
CREATE TABLE IF NOT EXISTS passkeys (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id), cred_id TEXT NOT NULL UNIQUE,
    public_key TEXT NOT NULL, sign_count INTEGER NOT NULL DEFAULT 0, name TEXT NOT NULL, created_at TEXT NOT NULL,
    last_used TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS user_sessions (
    sid TEXT PRIMARY KEY, user_id INTEGER NOT NULL, how TEXT NOT NULL, device TEXT NOT NULL, agent TEXT NOT NULL,
    net TEXT NOT NULL, created_at TEXT NOT NULL, last_seen TEXT NOT NULL, revoked INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON user_sessions(user_id);
CREATE TABLE IF NOT EXISTS saved_cards (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id), gateway TEXT NOT NULL,
    token TEXT NOT NULL, customer TEXT NOT NULL DEFAULT '', brand TEXT NOT NULL, last4 TEXT NOT NULL,
    exp_month INTEGER NOT NULL, exp_year INTEGER NOT NULL, created_at TEXT NOT NULL, last_used TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS search_synonyms (
    id INTEGER PRIMARY KEY AUTOINCREMENT, words TEXT NOT NULL, added_by INTEGER, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS work_rules (
    country TEXT PRIMARY KEY, day_hours REAL NOT NULL, week_hours REAL NOT NULL, rest_hours REAL NOT NULL,
    note TEXT NOT NULL DEFAULT '', updated_by INTEGER, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS staff_photos (
    staff_id INTEGER PRIMARY KEY, media TEXT NOT NULL, face INTEGER NOT NULL DEFAULT 0, by_user INTEGER,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS file_scans (
    id INTEGER PRIMARY KEY AUTOINCREMENT, what TEXT NOT NULL, name TEXT NOT NULL, size INTEGER NOT NULL,
    ok INTEGER NOT NULL, reason TEXT NOT NULL DEFAULT '', engine TEXT NOT NULL, by_user INTEGER, at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS courier_offline (
    client_id TEXT PRIMARY KEY, courier_id INTEGER NOT NULL, number TEXT NOT NULL, action TEXT NOT NULL,
    done_at TEXT NOT NULL, synced_at TEXT NOT NULL, result TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS draft_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT, slug TEXT NOT NULL, lang TEXT NOT NULL, author_id INTEGER,
    status TEXT NOT NULL DEFAULT 'Waiting', reviewer_id INTEGER, note TEXT NOT NULL DEFAULT '', asked_at TEXT NOT NULL,
    decided_at TEXT NOT NULL DEFAULT '', UNIQUE (slug, lang)
);
CREATE TABLE IF NOT EXISTS machine_beats (
    machine TEXT PRIMARY KEY, region TEXT NOT NULL, version TEXT NOT NULL, started_at TEXT NOT NULL,
    last_seen TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS product_watches (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, product_id INTEGER NOT NULL, kind TEXT NOT NULL,
    price_then INTEGER NOT NULL, created_at TEXT NOT NULL, done_at TEXT NOT NULL DEFAULT '',
    UNIQUE (user_id, product_id, kind)
);
CREATE TABLE IF NOT EXISTS cart_touch (
    user_id INTEGER PRIMARY KEY, at TEXT NOT NULL, reminded_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS product_questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER NOT NULL, user_id INTEGER NOT NULL, question TEXT NOT NULL,
    answer TEXT NOT NULL DEFAULT '', answered_by INTEGER, answered_at TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'Waiting', created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_questions_product ON product_questions(product_id);
CREATE TABLE IF NOT EXISTS referral_codes (
    user_id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS referral_uses (
    id INTEGER PRIMARY KEY AUTOINCREMENT, inviter_id INTEGER NOT NULL, invitee_id INTEGER NOT NULL UNIQUE,
    created_at TEXT NOT NULL, rewarded_at TEXT NOT NULL DEFAULT ''
);
"""
V10_COLUMNS = {"users": [("password_set", "INTEGER NOT NULL DEFAULT 1")]}
V10_TABLES = ["user_identities", "passkeys", "user_sessions", "saved_cards", "search_synonyms", "work_rules",
              "staff_photos", "file_scans", "courier_offline", "draft_reviews", "product_watches", "cart_touch",
              "product_questions", "referral_codes", "referral_uses"]          # machine_beats: not in backups

VERSION = "10"
V9.LIMITS.update({"question": (5, 86400), "signin": (20, 600), "signup": (5, 3600)})
NET_TIMES = 4                     # a whole network (/24, or /64 for IPv6) may do 4 times what one address may

# ------------------------------------------------------------------ 3. devices
_BROWSERS = (("Edg/", "Edge"), ("OPR/", "Opera"), ("YaBrowser", "Yandex Browser"), ("SamsungBrowser", "Samsung Internet"),
             ("Firefox/", "Firefox"), ("Chrome/", "Chrome"), ("Safari/", "Safari"))
_SYSTEMS = (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Windows", "Windows"),
            ("Mac OS X", "Mac"), ("CrOS", "Chromebook"), ("Linux", "Linux"))


def device_name(agent):
    """'Chrome on Android' from the User-Agent text (good enough to recognise one's own devices)."""
    agent = str(agent or "")
    b = next((n for k, n in _BROWSERS if k in agent), "Browser")
    s = next((n for k, n in _SYSTEMS if k in agent), "a computer")
    return f"{b} on {s}"


def network_of(ip):
    """'203.0.113.0/24' - the network part of an address (IPv6: /64). '' when it is not an address."""
    try:
        a = ipaddress.ip_address(str(ip or "").strip())
    except ValueError:
        return ""
    return str(ipaddress.ip_network(f"{a}/{24 if a.version == 4 else 64}", strict=False))


# ------------------------------------------------------------------ 6 + 7. words in every alphabet
_WORD = re.compile(r"[\ẁ-ًͯ-ٟऀ-෿]+")
_RU_ENDINGS = sorted("ами ями ого его ому ему ыми ими ах ях ой ей ом ем ов ев ам ям ую юю ая яя ое ее ые ие ый ий "
                     "а я ы и у ю е о ь".split(), key=len, reverse=True)
_SAMPLE_SYNONYMS = ["phone, mobile, smartphone, cellphone, телефон, смартфон, téléphone, teléfono, telefoni",
                    "laptop, notebook, ноутбук, portable, portátil", "tv, television, телевизор, télévision, televisor",
                    "shoes, footwear, sneakers, trainers, обувь, кроссовки, chaussures, zapatos, inkweto",
                    "watch, wristwatch, часы, montre, reloj", "headphones, earphones, headset, earbuds, наушники",
                    "fridge, refrigerator, холодильник", "parcel, package, посылка, colis, paquete",
                    "refund, reimbursement, возврат, remboursement, reembolso",
                    "delivery, shipping, доставка, livraison, envío", "bag, backpack, рюкзак, сумка, sac, mochila"]


STOP = set("the a an and or of to in on at for from by with is are was be do does did can could i me my you your we our "
           "it this that how what when where why who which not no yes please about into get got want have has "
           "и в во на не что как я мой моя мне вы ваш это по с со к у о из за ли".split())
try:
    from stemmers import STOP_MORE as _STOP_MORE                # version 2.1: French, Spanish, Arabic, Chinese, Kinyarwanda
    STOP |= _STOP_MORE
except ImportError:                                            # pragma: no cover
    pass


def words(text):
    """The words of a text; version 2.1 adds pairs of characters for Chinese, which has no spaces (stemmers.py)."""
    import stemmers
    out = [w for w in _WORD.findall(str(text or "").replace("_", " ").lower()) if not w.isdigit()]
    return out + [x for x in stemmers.words_zh(text) if x not in out]


def stem(w):
    """Version 2.1: the Snowball stemmer of the word's language (stemmers.py); the old small one is the fallback."""
    import stemmers
    return stemmers.stem(w, _small_stem)


def _small_stem(w):
    """Very small stemmer: English -s/-es/-ed/-ing and the most common Russian endings (words of 5+ letters)."""
    if re.fullmatch(r"[a-z]+", w):
        for end in ("ing", "ed", "es", "s"):
            if len(w) > len(end) + 3 and w.endswith(end):
                return w[:-len(end)]
        return w
    if re.search(r"[а-яё]", w) and len(w) >= 5:
        for end in _RU_ENDINGS:
            if w.endswith(end) and len(w) - len(end) >= 3:
                return w[:-len(end)]
    return w


# ------------------------------------------------------------------ 8. card brands
def card_brand(number):
    n = "".join(ch for ch in str(number) if ch.isdigit())
    if n[:1] == "4":
        return "Visa"
    if n[:2] in ("34", "37"):
        return "American Express"
    if n[:4] in ("2200", "2201", "2202", "2203", "2204"):
        return "Mir"
    if 51 <= int(n[:2] or 0) <= 55 or 2221 <= int(n[:4] or 0) <= 2720:
        return "Mastercard"
    if n[:2] in ("60", "65", "81", "82") or n[:3] == "508":
        return "RuPay"
    return "Card"


# ------------------------------------------------------------------ 11. working-time rules (examples, editable)
WORK_RULES = {  # country: (hours a day, hours a week, rest hours between two shifts, where the example comes from)
    "IN": (10, 60, 11, "Example: 9 h a day and 48 h a week (Factories Act 1948) plus the allowed overtime"),
    "RU": (12, 40, 12, "Example: 40 h a week (Labour Code, article 91)"),
    "RW": (10, 45, 11, "Example: 45 h a week (Labour Law of 2018)"),
    "FR": (10, 48, 11, "Example: EU Working Time Directive 2003/88 (48 h a week, 11 h rest); 10 h a day in France"),
    "ES": (9, 48, 12, "Example: EU directive; 9 h a day and 12 h rest (Estatuto de los Trabajadores)"),
    "AE": (9, 48, 11, "Example: 8 h a day, 48 h a week (Labour Law 2021) plus 1 h overtime"),
    "CN": (11, 44, 11, "Example: 8 h a day, 44 h a week (Labour Law) plus the allowed overtime"),
    "*": (12, 60, 11, "Example for countries without their own rule"),
}

# ------------------------------------------------------------------ 12. first days by job
ROLE_ONBOARDING = {
    "courier": [("app", "Courier app installed, location allowed"), ("kit", "Bag, helmet and rain jacket received"),
                ("ride", "Rode one practice route with a colleague")],
    "courier_lead": [("app", "Courier app installed, location allowed"), ("plan", "Planned the routes of one day")],
    "support": [("kb", "Read the 20 most-read help articles"), ("tone", "Answered 3 practice questions with a colleague")],
    "finance": [("refunds", "Knows which refunds need a second person"), ("close", "Saw how a month is closed")],
    "catalog": [("pictures", "Read the picture rules for products")],
    "moderator": [("rules", "Read the rules for reviews and chat")],
    "hub": [("scanner", "Scanner and label printer tested"), ("safety", "Was shown the fire exits and the first-aid box")],
    "conductor": [("scan", "Scanned a test ticket with the phone")],
    "ticket_desk": [("cash", "Knows how to close the ticket desk")],
    "office_manager": [("approvals", "Knows what to approve every day"), ("rota", "Planned one week of shifts")],
    "country_manager": [("approvals", "Knows what to approve every day"), ("holidays", "Checked the holidays of the year")],
    "transport_manager": [("timetable", "Checked the timetables of the coming week")],
}

# ------------------------------------------------------------------ 15. pictures by web address
MAX_PICTURE = 3_000_000


class _PinnedHTTPS(http.client.HTTPSConnection):
    """Connect to the address that was checked (no second DNS answer can send us to an internal machine)."""

    def __init__(self, host, ip, **kw):
        super().__init__(host, **kw)
        self._ip = ip

    def connect(self):
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def safe_fetch(url, limit=MAX_PICTURE, hops=2):
    """(mime, bytes) of a public https address. Refused: http, user:password@, ports other than 443, names that point
    to private, local or cloud-metadata addresses, more than 2 redirects, files over 3 MB."""
    for _ in range(hops + 1):
        u = urllib.parse.urlsplit(str(url or "").strip())
        if u.scheme != "https" or not u.hostname or u.username or (u.port not in (None, 443)):
            raise ShopError("Only https:// addresses of public websites are accepted.")
        try:
            infos = socket.getaddrinfo(u.hostname, 443, proto=socket.IPPROTO_TCP)
        except OSError:
            raise ShopError("This website cannot be found.")
        ips = [i[4][0] for i in infos]
        if not ips or any(not ipaddress.ip_address(ip.split("%")[0]).is_global for ip in ips):
            raise ShopError("This address points to a private network and is not allowed.")
        conn = _PinnedHTTPS(u.hostname, ips[0], timeout=10)
        try:
            conn.request("GET", (u.path or "/") + (("?" + u.query) if u.query else ""),
                         headers={"User-Agent": "YoDelivery-PictureFetch/10", "Accept": "image/*"})
            resp = conn.getresponse()
            if resp.status in (301, 302, 303, 307, 308) and resp.getheader("Location"):
                url = urllib.parse.urljoin(url, resp.getheader("Location"))
                continue
            if resp.status != 200:
                raise ShopError(f"The website answered {resp.status}.")
            mime = (resp.getheader("Content-Type") or "").split(";")[0].strip().lower()
            blob = resp.read(limit + 1)
        except OSError:
            raise ShopError("The picture could not be downloaded.")
        finally:
            conn.close()
        if len(blob) > limit:
            raise ShopError("The picture is larger than 3 MB.")
        return mime, blob
    raise ShopError("Too many redirects.")


class V10Mixin:
    url_fetcher = None            # tests: a function (url) -> (mime, bytes)
    _touch = {}

    # ================================================================ first start
    def ensure_v10(self):
        with self.db() as conn:
            if not conn.execute("SELECT 1 FROM search_synonyms").fetchone():
                for line in _SAMPLE_SYNONYMS:
                    conn.execute("INSERT INTO search_synonyms (words, added_by, created_at) VALUES (?, NULL, ?)", (line, now()))
            have = {r["country"] for r in conn.execute("SELECT country FROM work_rules")}
            for c, (d, w, r, note) in WORK_RULES.items():
                if c not in have:
                    conn.execute("INSERT INTO work_rules (country, day_hours, week_hours, rest_hours, note, updated_by, "
                                 "updated_at) VALUES (?, ?, ?, ?, ?, NULL, ?)", (c, d, w, r, note, now()))

    # ================================================================ 1. social sign-in
    def sso_providers(self):
        return sso.enabled(self.env)

    def sso_config(self, provider):
        cfg = sso.config(self.env, provider)
        if not cfg:
            raise ShopError("This way of signing in is not switched on.")
        return cfg

    def sso_finish(self, provider, saved, args, redirect_uri):
        try:
            return sso.finish(self.sso_config(provider), saved, args, redirect_uri, self.http)
        except sso.SignInError as e:
            raise ShopError(str(e))
        except OSError:
            raise ShopError("The sign-in service cannot be reached right now. Please try again.")

    def sso_resolve(self, provider, who):
        """("user", id) for a known identity; ("link", id) when the provider confirmed the e-mail of an existing
        account (it is linked now and the owner gets a message); ("new", None) otherwise."""
        with self.db() as conn:
            r = conn.execute("SELECT user_id FROM user_identities WHERE provider = ? AND subject = ?",
                             (provider, who["subject"])).fetchone()
            if r:
                conn.execute("UPDATE user_identities SET last_used = ?, email = ? WHERE provider = ? AND subject = ?",
                             (now(), who.get("email", ""), provider, who["subject"]))
                return "user", r["user_id"]
            if who.get("verified") and who.get("email"):
                u = conn.execute("SELECT id FROM users WHERE email = ?", (who["email"],)).fetchone()
                if u:
                    self._add_identity(conn, u["id"], provider, who)
                    name = sso.PROVIDERS[provider]["name"]
                    self.notify(conn, u["id"], "{0} was linked to your account".replace("{0}", name),
                                "You can now sign in with {0}. If this was not you, open Sign-in methods and remove it, "
                                "then change your password.".replace("{0}", name), url="/account/sign-in")
                    return "link", u["id"]
        return "new", None

    def _add_identity(self, conn, user_id, provider, who):
        conn.execute("INSERT INTO user_identities (user_id, provider, subject, email, name, created_at, last_used) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?)", (user_id, provider, who["subject"], who.get("email", "")[:120],
                                                      who.get("name", "")[:80], now(), now()))

    def link_identity(self, user_id, provider, who):
        with self.db() as conn:
            r = conn.execute("SELECT user_id FROM user_identities WHERE provider = ? AND subject = ?",
                             (provider, who["subject"])).fetchone()
            if r and r["user_id"] != user_id:
                raise ShopError("This {0} account is already used by another Yo account.".replace(
                    "{0}", sso.PROVIDERS[provider]["name"]))
            if r:
                return False
            self._add_identity(conn, user_id, provider, who)
        return True

    def register_social(self, provider, who, country, mobile, lang="en", name=""):
        """A new account from a provider: the person adds a country and a mobile number (needed for deliveries).
        The account gets a random password nobody knows (password_set = 0); a real one can be chosen later."""
        if not who or not who.get("subject"):
            raise ShopError("Please start the sign-in again.")
        email = who.get("email") or ""
        if not email:
            raise ShopError("{0} did not give an e-mail address. Please create the account with your e-mail."
                            .replace("{0}", sso.PROVIDERS[provider]["name"]))
        pw = secrets.token_urlsafe(18) + "aA1!"
        uid = self.register(name or who.get("name") or email.split("@")[0], email, mobile, pw, country=country, lang=lang)
        with self.db() as conn:
            conn.execute("UPDATE users SET password_set = 0 WHERE id = ?", (uid,))
            self._add_identity(conn, uid, provider, who)
        return uid

    def sign_in_methods(self, user_id):
        with self.db() as conn:
            ids = [dict(r) for r in conn.execute("SELECT id, provider, email, created_at, last_used FROM user_identities "
                                                 "WHERE user_id = ? ORDER BY id", (user_id,))]
            keys = [dict(r) for r in conn.execute("SELECT id, name, created_at, last_used FROM passkeys WHERE user_id = ? "
                                                  "ORDER BY id", (user_id,))]
            pw = conn.execute("SELECT password_set FROM users WHERE id = ?", (user_id,)).fetchone()
        for i in ids:
            i["name"] = sso.PROVIDERS.get(i["provider"], {}).get("name", i["provider"])
        return {"identities": ids, "passkeys": keys, "password": bool(pw and pw["password_set"])}

    def unlink_identity(self, user_id, identity_id):
        m = self.sign_in_methods(user_id)
        if not any(i["id"] == int(identity_id) for i in m["identities"]):
            raise ShopError("This sign-in method is not yours.")
        if not m["password"] and len(m["identities"]) + len(m["passkeys"]) <= 1:
            raise ShopError("Choose a password or add a passkey first, so you can still sign in.")
        with self.db() as conn:
            conn.execute("DELETE FROM user_identities WHERE id = ? AND user_id = ?", (identity_id, user_id))

    def set_first_password(self, user_id, password):
        """For accounts made with Google & co: the first own password (no old password exists)."""
        from store import check_password
        from werkzeug.security import generate_password_hash
        if self.sign_in_methods(user_id)["password"]:
            raise ShopError("Your account already has a password. Use Change password.")
        check_password(password)
        with self.db() as conn:
            conn.execute("UPDATE users SET password = ?, password_set = 1 WHERE id = ?",
                         (generate_password_hash(password), user_id))

    def change_password(self, user_id, old, new):
        self.change_password_basic(user_id, old, new)           # (the method of Store itself)
        with self.db() as conn:
            conn.execute("UPDATE users SET password_set = 1 WHERE id = ?", (user_id,))

    def reset_password(self, token, password):
        uid = super().reset_password(token, password)
        with self.db() as conn:
            conn.execute("UPDATE users SET password_set = 1 WHERE id = ?", (uid,))
        self.revoke_session(uid, keep="")                  # a new password signs out every device
        return uid

    # ================================================================ 2. passkeys
    def passkey_register_options(self, user_id, rp_id, challenge):
        u = self.get_user(user_id)
        with self.db() as conn:
            have = [r["cred_id"] for r in conn.execute("SELECT cred_id FROM passkeys WHERE user_id = ?", (user_id,))]
        return {"challenge": challenge, "rp": {"id": rp_id, "name": "Yo Delivery"},
                "user": {"id": PK.b64url(f"yo-user-{user_id}".encode()), "name": u["email"], "displayName": u["name"]},
                "pubKeyCredParams": [{"type": "public-key", "alg": -7}, {"type": "public-key", "alg": -257}],
                "timeout": 120000, "attestation": "none",
                "authenticatorSelection": {"residentKey": "preferred", "userVerification": "preferred"},
                "excludeCredentials": [{"type": "public-key", "id": c} for c in have]}

    def add_passkey(self, user_id, resp, challenge, origin, rp_id, name=""):
        try:
            k = PK.check_registration(resp, challenge, origin, rp_id)
        except PK.PasskeyError as e:
            raise ShopError(str(e))
        with self.db() as conn:
            if conn.execute("SELECT 1 FROM passkeys WHERE cred_id = ?", (k["cred_id"],)).fetchone():
                raise ShopError("This passkey is already saved.")
            if conn.execute("SELECT COUNT(*) FROM passkeys WHERE user_id = ?", (user_id,)).fetchone()[0] >= 10:
                raise ShopError("You can keep 10 passkeys at most.")
            conn.execute("INSERT INTO passkeys (user_id, cred_id, public_key, sign_count, name, created_at) VALUES "
                         "(?, ?, ?, ?, ?, ?)", (user_id, k["cred_id"], k["public_key"], k["count"],
                                                " ".join(str(name or "").split())[:40] or "Passkey", now()))
            self.notify(conn, user_id, "A passkey was added to your account",
                        "If this was not you, remove it under Sign-in methods and change your password.",
                        url="/account/sign-in")
        return k["cred_id"]

    def passkey_login(self, resp, challenge, origin, rp_id):
        """The user id of a correct passkey answer."""
        cred = str((resp or {}).get("id", ""))
        with self.db() as conn:
            r = conn.execute("SELECT * FROM passkeys WHERE cred_id = ?", (cred,)).fetchone()
        if r is None:
            raise ShopError("This passkey is not known here. Sign in with your password and add it again.")
        try:
            count = PK.check_assertion(resp, challenge, origin, rp_id, r["public_key"], r["sign_count"])
        except PK.PasskeyError as e:
            raise ShopError(str(e))
        with self.db() as conn:
            conn.execute("UPDATE passkeys SET sign_count = ?, last_used = ? WHERE id = ?", (count, now(), r["id"]))
        u = self.get_user(r["user_id"])
        if u is None or u["blocked"]:
            raise ShopError("This account has been blocked. Please contact Yo Delivery customer support.")
        return u["id"]

    def remove_passkey(self, user_id, key_id):
        m = self.sign_in_methods(user_id)
        if not any(k["id"] == int(key_id) for k in m["passkeys"]):
            raise ShopError("This passkey is not yours.")
        if not m["password"] and len(m["identities"]) + len(m["passkeys"]) <= 1:
            raise ShopError("Choose a password first, so you can still sign in.")
        with self.db() as conn:
            conn.execute("DELETE FROM passkeys WHERE id = ? AND user_id = ?", (key_id, user_id))

    # ================================================================ 3. devices and sessions
    def open_session(self, user_id, how, agent, ip):
        """A new signed-in browser. Returns (sid, new_device). A new device (not seen in 180 days, other network or
        browser) gets an alert, unless it is the very first sign-in of the account."""
        sid, device, net = secrets.token_urlsafe(24), device_name(agent), network_of(ip)
        since = (datetime.now() - timedelta(days=180)).strftime("%Y-%m-%d %H:%M:%S")
        with self.db() as conn:
            before = conn.execute("SELECT COUNT(*) FROM user_sessions WHERE user_id = ?", (user_id,)).fetchone()[0]
            known = conn.execute("SELECT 1 FROM user_sessions WHERE user_id = ? AND device = ? AND net = ? AND "
                                 "created_at >= ?", (user_id, device, net, since)).fetchone()
            conn.execute("INSERT INTO user_sessions (sid, user_id, how, device, agent, net, created_at, last_seen) VALUES "
                         "(?, ?, ?, ?, ?, ?, ?, ?)", (sid, user_id, how[:20], device, str(agent or "")[:200], net, now(), now()))
            new = bool(before) and not known
            if new:
                self.notify(conn, user_id, "New sign-in: {0}".replace("{0}", device),
                            "Your account was opened on {0} ({1}). If this was not you, open Devices, sign out "
                            "everywhere and change your password.".replace("{0}", device).replace("{1}", how),
                            url="/account/devices")
        return sid, new

    def session_ok(self, sid, user_id):
        """False when the session was signed out from another device. The time of use is written at most every minute."""
        key = (sid, user_id)
        seen = self._touch.get(key, 0)
        if time.time() - seen < 60:
            return True
        with self.db() as conn:
            r = conn.execute("SELECT revoked FROM user_sessions WHERE sid = ? AND user_id = ?", (sid, user_id)).fetchone()
            if r is None or r["revoked"]:
                self._touch.pop(key, None)
                return False
            conn.execute("UPDATE user_sessions SET last_seen = ? WHERE sid = ?", (now(), sid))
        self._touch[key] = time.time()
        return True

    def sessions_of(self, user_id):
        with self.db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT sid, how, device, net, created_at, last_seen FROM user_sessions WHERE user_id = ? AND revoked = 0 "
                "ORDER BY last_seen DESC LIMIT 30", (user_id,))]

    def revoke_session(self, user_id, sid=None, keep=None):
        """Sign out one device (sid) or every device except `keep`."""
        with self.db() as conn:
            if sid:
                n = conn.execute("UPDATE user_sessions SET revoked = 1 WHERE user_id = ? AND sid = ?", (user_id, sid)).rowcount
            else:
                n = conn.execute("UPDATE user_sessions SET revoked = 1 WHERE user_id = ? AND sid != ? AND revoked = 0",
                                 (user_id, keep or "")).rowcount
        for k in [k for k in self._touch if k[1] == user_id and k[0] != keep]:
            self._touch.pop(k, None)
        return n

    # ================================================================ 5. file safety
    def scan_file(self, what, name, blob, mime, user_id=None):
        """Every uploaded file passes here. A refused file raises ShopError; each check is written down."""
        res = filescan.scan(blob, mime, self.env)
        with self.db() as conn:
            conn.execute("INSERT INTO file_scans (what, name, size, ok, reason, engine, by_user, at) VALUES "
                         "(?, ?, ?, ?, ?, ?, ?, ?)", (what, str(name or "")[:80], len(blob), 1 if res["ok"] else 0,
                                                      res["reason"][:160], res["engine"], user_id, now()))
        if not res["ok"]:
            raise ShopError("The file was refused by the safety check: " + res["reason"])
        return res

    def file_scans(self, limit=50):
        with self.db() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM file_scans ORDER BY id DESC LIMIT ?", (limit,))]
            refused = conn.execute("SELECT COUNT(*) FROM file_scans WHERE ok = 0").fetchone()[0]
            total = conn.execute("SELECT COUNT(*) FROM file_scans").fetchone()[0]
        return {"rows": rows, "refused": refused, "total": total,
                "clamav": bool(self.env.get("CLAMAV_HOST"))}

    def add_support_file(self, user_id, number, filename, mime, blob):
        if mime in V9.FILE_TYPES and 0 < len(blob) <= V9.MAX_FILE:
            self.scan_file("help desk", filename, blob, mime, user_id)
        return super().add_support_file(user_id, number, filename, mime, blob)

    # ================================================================ 6. help search by meaning
    _lsa = None

    def _kb_docs(self):
        arts = self.kb_articles()
        extra = {}
        with self.db() as conn:
            for r in conn.execute("SELECT ref, value FROM content_texts WHERE kind = 'kb'"):
                extra.setdefault(str(r["ref"]), []).append(r["value"])
        return arts, [" ".join([a["question"]] * 3 + [a["words"], a["topic"], a["answer"]] + extra.get(str(a["id"]), []))
                      for a in arts]

    def _expand(self, ws):
        groups = self.synonym_groups()
        out = []
        for w in ws:
            out.append(w)
            for g in groups:
                stems = {stem(x) for x in g}                        # version 2.1: the words of a group match by stem
                if w in g or w in stems:
                    out += [x for x in set(g) | stems if x != w and " " not in x]
        return out

    def _lsa_model(self, arts, docs):
        import numpy as np
        key = hashlib.sha256("\x00".join(docs).encode()).hexdigest()
        if self._lsa and self._lsa[0] == key:
            return self._lsa[1]
        vocab, rows = {}, []
        for d in docs:
            cnt = {}
            for w in self._expand([stem(x) for x in words(d) if x not in STOP]):
                cnt[w] = cnt.get(w, 0) + 1
            rows.append(cnt)
            for w in cnt:
                vocab.setdefault(w, len(vocab))
        if not vocab:
            return None
        m = np.zeros((len(docs), len(vocab)))
        for i, cnt in enumerate(rows):
            for w, c in cnt.items():
                m[i, vocab[w]] = 1 + math.log(c)
        idf = np.log((1 + len(docs)) / (1 + (m > 0).sum(axis=0))) + 1
        m *= idf
        k = max(1, min(40, len(docs) - 1))
        u, s, vt = np.linalg.svd(m, full_matrices=False)
        k = min(k, len(s))
        topics = vt[:k]                                              # word -> topic
        doc_vecs = (m @ topics.T)
        doc_vecs /= (np.linalg.norm(doc_vecs, axis=1, keepdims=True) + 1e-9)
        model = {"vocab": vocab, "idf": idf, "topics": topics, "docs": doc_vecs}
        self._lsa = (key, model)
        return model

    def kb_meaning(self, q, limit=5, min_score=0.25):
        """[(score, article)] by meaning: the question and the articles are compared as topic vectors (LSA)."""
        import numpy as np
        arts, docs = self._kb_docs()
        if not arts:
            return []
        model = self._lsa_model(arts, docs)
        if model is None:
            return []
        v = np.zeros(len(model["vocab"]))
        meaningful = [x for x in words(q) if x not in STOP and len(x) > 2]
        if not meaningful:
            return []
        for w in self._expand([stem(x) for x in meaningful]):
            if w in model["vocab"]:
                v[model["vocab"][w]] += 1
        if not v.any():
            return []
        v *= model["idf"]
        qv = model["topics"] @ v
        qv /= (np.linalg.norm(qv) + 1e-9)
        scores = model["docs"] @ qv
        best = sorted(((float(scores[i]), arts[i]) for i in range(len(arts))), key=lambda x: -x[0])
        return [(round(s, 3), a) for s, a in best[:limit] if s >= min_score]

    def kb_search(self, q, limit=5):
        """Version 1.10: the word match of version 1.8 first; then articles that mean the same (other words, other
        language, words of the same meaning)."""
        found = super().kb_search(q, limit)
        if len(found) >= limit:
            return found
        ids = {a["id"] for a in found}
        for _, a in self.kb_meaning(q, limit=limit):
            if a["id"] not in ids and len(found) < limit:
                ids.add(a["id"])
                found.append(a)
        return found

    # ================================================================ 7. product search
    def synonym_groups(self):
        with self.db() as conn:
            rows = [r["words"] for r in conn.execute("SELECT words FROM search_synonyms ORDER BY id")]
        return [[w.strip().lower() for w in line.split(",") if w.strip()] for line in rows]

    def synonyms(self):
        with self.db() as conn:
            return [dict(r) for r in conn.execute("SELECT id, words, created_at FROM search_synonyms ORDER BY id")]

    def save_synonyms(self, actor_id, synonym_id, line):
        if not self.can(actor_id, "site.manage") and not self.can(actor_id, "catalog.manage"):
            raise ShopError("You do not have the ability to change the search.")
        group = []
        for w in str(line or "").split(","):
            w = " ".join(w.lower().split())[:40]
            if w and w not in group:
                group.append(w)
        with self.db() as conn:
            if synonym_id and not group:
                conn.execute("DELETE FROM search_synonyms WHERE id = ?", (synonym_id,))
                return None
            if len(group) < 2:
                raise ShopError("Write at least two words, separated by commas.")
            text = ", ".join(group[:20])
            if synonym_id:
                conn.execute("UPDATE search_synonyms SET words = ? WHERE id = ?", (text, synonym_id))
                return int(synonym_id)
            return conn.execute("INSERT INTO search_synonyms (words, added_by, created_at) VALUES (?, ?, ?)",
                                (text, actor_id, now())).lastrowid

    def _product_haystacks(self):
        """id -> {"name": ..., "other": ...} with the texts of every language (lower case, any alphabet)."""
        with self.db() as conn:
            rows = conn.execute("SELECT id, name, brand, tags, category, about FROM products WHERE active = 1 AND approved = 1")
            out = {}
            for r in rows:
                try:
                    about = " ".join(json.loads(r["about"])) if r["about"].startswith("[") else r["about"]
                except ValueError:
                    about = r["about"]
                out[r["id"]] = {"name": r["name"].lower(), "other": f"{r['brand']} {r['tags']} {r['category']}".lower(),
                                "about": about.lower()}
            for r in conn.execute("SELECT product_id, name, about FROM product_texts"):
                if r["product_id"] in out:
                    out[r["product_id"]]["name"] += " " + str(r["name"] or "").lower()
                    out[r["product_id"]]["about"] += " " + str(r["about"] or "").lower()
        return out

    def search(self, q="", category="", brands=(), min_price=None, max_price=None, min_rating=0,
               min_discount=0, sort="relevance"):
        """Version 1.10: every word (or a word of the same meaning) must be in the name, brand, tags, category,
        description or a translation of the product - in any alphabet. The best matches come first."""
        ws = [w for w in words(q)][:6]
        if not ws:
            return self.search_basic(q, category, brands, min_price, max_price, min_rating, min_discount, sort)
        groups = self.synonym_groups()
        hay = self._product_haystacks()
        score = {}
        for pid, h in hay.items():
            total = 0
            for w in ws:
                alts = {w, stem(w)} | {x for g in groups if w in g for x in g}
                best = max((3 if a in h["name"] else 2 if a in h["other"] else 1 if a in h["about"] else 0) for a in alts)
                if not best:
                    total = 0
                    break
                total += best
            if total:
                score[pid] = total
        if not score:
            return []
        base = self.search_basic("", category, brands, min_price, max_price, min_rating, min_discount, sort)
        found = [p for p in base if p.id in score]
        if sort in ("", "relevance"):
            order = {p.id: i for i, p in enumerate(found)}
            found.sort(key=lambda p: (-score[p.id], order[p.id]))
        return found

    def search_vocabulary(self):
        """Version 1.10: words in every alphabet, also from the translated product texts and help articles."""
        base = set(super().search_vocabulary())
        with self.db() as conn:
            text = " ".join(f"{r['name']} {r['about']}" for r in conn.execute("SELECT name, about FROM product_texts"))
            text += " " + " ".join(r["value"] for r in conn.execute("SELECT value FROM content_texts WHERE kind = 'kb'"))
            text += " " + " ".join(r["name"] + " " + r["brand"] for r in conn.execute(
                "SELECT name, brand FROM products WHERE active = 1 AND approved = 1"))
        base |= {w for w in words(text) if len(w) >= 3}
        for g in self.synonym_groups():
            base |= {w for w in g if " " not in w}
        return sorted(base)

    def find_everything(self, user_id, q, lang="en", record=True):
        q = " ".join(str(q or "").split())[:80]
        ws = words(q)
        if not ws or all(re.fullmatch(r"[a-z0-9]+", w) for w in ws):
            return super().find_everything(user_id, q, lang, record)
        vocab = self.search_vocabulary()                  # Cyrillic, Devanagari, Arabic ... typing mistakes
        fixed = " ".join(V9.fix_word(w, vocab) for w in ws)
        if fixed == " ".join(ws):
            return super().find_everything(user_id, q, lang, record)
        out = super().find_everything(user_id, fixed, lang, record=False)
        if not out["total"]:
            out = super().find_everything(user_id, q, lang, record=False)
        else:
            out["fixed"] = fixed
        out["q"] = q
        if record:
            with self.db() as conn:
                conn.execute("INSERT INTO search_log (q, hits, fixed, signed_in, at) VALUES (?, ?, ?, ?, ?)",
                             (q.lower()[:80], out["total"], out["fixed"], 1 if user_id else 0, now()))
        return out

    # ================================================================ 8. saved cards and one-click pay
    def saved_cards(self, user_id):
        today = date.today()
        with self.db() as conn:
            rows = [dict(r) for r in conn.execute("SELECT id, gateway, brand, last4, exp_month, exp_year, created_at, "
                                                  "last_used FROM saved_cards WHERE user_id = ? ORDER BY id", (user_id,))]
        for r in rows:
            r["expired"] = (r["exp_year"], r["exp_month"]) < (today.year, today.month)
            r["label"] = f"{r['brand']} •••• {r['last4']}"
        return rows

    def _save_card(self, user_id, gateway, token, brand, last4, month, year, customer=""):
        with self.db() as conn:
            if conn.execute("SELECT 1 FROM saved_cards WHERE user_id = ? AND gateway = ? AND last4 = ? AND exp_month = ? "
                            "AND exp_year = ?", (user_id, gateway, last4, month, year)).fetchone():
                return None
            if conn.execute("SELECT COUNT(*) FROM saved_cards WHERE user_id = ?", (user_id,)).fetchone()[0] >= 5:
                raise ShopError("You can save 5 cards at most. Remove one first.")
            cid = conn.execute("INSERT INTO saved_cards (user_id, gateway, token, customer, brand, last4, exp_month, "
                               "exp_year, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                               (user_id, gateway, token, customer, brand, last4, month, year, now())).lastrowid
            self.notify(conn, user_id, "A card was saved: {0} •••• {1}".replace("{0}", brand).replace("{1}", last4),
                        "Only a token of the payment service is kept, never the card number.", url="/account/cards")
        return cid

    def pay_with_test_card(self, user_id, number, card, expiry, cvc, name, save=False):
        ok, message = super().pay_with_test_card(user_id, number, card, expiry, cvc, name)
        if ok and save:
            digits = "".join(ch for ch in str(card) if ch.isdigit())
            month, year = (int(x) for x in str(expiry).replace(" ", "").split("/"))
            year += 2000 if year < 100 else 0
            self._save_card(user_id, "test", "tcard_" + secrets.token_hex(12), card_brand(digits), digits[-4:], month, year)
        return ok, message

    def start_card_payment(self, user_id, number, base_url, save=False):
        if not save or self.gateway() != "stripe":
            return super().start_card_payment(user_id, number, base_url)
        real, own = self._stripe, self.__dict__.get("_stripe")

        def with_save(method, path, data=None):            # Checkout asks Stripe to keep the card for later
            if path == "/checkout/sessions" and data is not None:
                data = dict(data, **{"customer_creation": "always", "payment_intent_data[setup_future_usage]": "off_session",
                                     "metadata[save_card]": "1", "metadata[user]": str(user_id)})
            return real(method, path, data)
        self._stripe = with_save
        try:
            return super().start_card_payment(user_id, number, base_url)
        finally:
            if own is None:
                del self._stripe
            else:
                self._stripe = own

    def finish_stripe(self, number, session_id):
        paid = super().finish_stripe(number, session_id)
        if paid:
            try:
                s = self._stripe("GET", "/checkout/sessions/" + urllib.parse.quote(session_id) +
                                 "?expand[]=payment_intent.payment_method")
                meta, pi = s.get("metadata") or {}, s.get("payment_intent") or {}
                pm = pi.get("payment_method") if isinstance(pi, dict) else None
                if meta.get("save_card") == "1" and isinstance(pm, dict) and pm.get("card"):
                    c = pm["card"]
                    self._save_card(int(meta.get("user")), "stripe", pm["id"], str(c.get("brand", "card")).title(),
                                    str(c.get("last4", "")), int(c.get("exp_month", 1)), int(c.get("exp_year", 2000)),
                                    customer=s.get("customer") or "")
            except (ShopError, ValueError, TypeError):
                pass                                   # the order is paid; only saving the card did not work
        return paid

    def pay_with_saved_card(self, user_id, number, card_id):
        """One click: the saved card pays the order (test gateway, or Stripe off-session with the saved method)."""
        o = self.get_order(user_id, number)
        if o["payment_method"] != "Card" or o["cancelled_at"] or o["payment_status"] == "Paid":
            raise ShopError("This order cannot be paid now.")
        with self.db() as conn:
            c = conn.execute("SELECT * FROM saved_cards WHERE id = ? AND user_id = ?", (card_id, user_id)).fetchone()
        if c is None:
            raise ShopError("This card is not saved in your account.")
        today = date.today()
        if (c["exp_year"], c["exp_month"]) < (today.year, today.month):
            raise ShopError("This card has expired. Please remove it and pay with another card.")
        if c["gateway"] == "test":
            ref = "tst_" + secrets.token_hex(8)
            with self.db() as conn:
                conn.execute("INSERT INTO payments (order_number, gateway, payment_ref, currency, amount, status, message, "
                             "created_at) VALUES (?, 'test', ?, ?, ?, 'Succeeded', ?, ?)",
                             (number, ref, o["currency"], o["total_local"], f"saved card ending {c['last4']}", now()))
            self.mark_paid(number, ref, f"Saved {c['brand']} ending {c['last4']} - test gateway (no real money)")
        else:
            if self.gateway() != "stripe":
                raise ShopError("Card payments are not switched on.")
            pi = self._stripe("POST", "/payment_intents", {
                "amount": self.gateway_amount(o["total_local"], o["currency"]), "currency": o["currency"].lower(),
                "customer": c["customer"], "payment_method": c["token"], "off_session": "true", "confirm": "true",
                "metadata[order]": number})
            if pi.get("status") != "succeeded":
                raise ShopError("Your bank wants to check this payment. Please pay with the card form once.")
            self.mark_paid(number, pi["id"], f"Saved {c['brand']} ending {c['last4']} - Stripe test mode")
        with self.db() as conn:
            conn.execute("UPDATE saved_cards SET last_used = ? WHERE id = ?", (now(), card_id))
        return True

    def remove_card(self, user_id, card_id):
        with self.db() as conn:
            c = conn.execute("SELECT * FROM saved_cards WHERE id = ? AND user_id = ?", (card_id, user_id)).fetchone()
            if c is None:
                raise ShopError("This card is not saved in your account.")
            conn.execute("DELETE FROM saved_cards WHERE id = ?", (card_id,))
        if c["gateway"] == "stripe" and self.gateway() == "stripe":
            try:
                self._stripe("POST", f"/payment_methods/{c['token']}/detach", {})
            except ShopError:
                pass

    # ================================================================ 9. expected arrival time
    @staticmethod
    def _km(a, b):
        import places
        return places.haversine_km(a, b)

    def _left_km(self, here, road, target):
        """Kilometres still to drive: along the road line when there is one, else 1.3 x the straight line."""
        if road and len(road) > 1:
            near = min(range(len(road)), key=lambda i: self._km(here, road[i]))
            rest = [here] + [tuple(p) for p in road[near:]]
            return sum(self._km(rest[i], rest[i + 1]) for i in range(len(rest) - 1)) + self._km(rest[-1], target)
        return self._km(here, target) * 1.3

    def live(self, number, user_id=None, at=None):
        d = super().live(number, user_id, at)
        d["eta"] = None
        c = d.get("courier")
        if d.get("done") or not c:
            return d
        going = d.get("pickup") if d.get("status") == "Assigned" else d.get("drop")
        if not going or going.get("lat") is None:
            return d
        km = self._left_km((c["lat"], c["lng"]), d.get("road"), (going["lat"], going["lng"]))
        t = at or datetime.now()
        kmh, note = None, ""
        try:
            kmh, note = self.speed_function((d.get("pickup") or {}).get("label") or "")
        except Exception:
            logging.getLogger(__name__).debug("Optional operation failed at %s", __name__)
        import routeplan
        speed = max(5.0, float(kmh(t.hour * 60 + t.minute) if kmh else routeplan.SPEED_KMH))
        minutes = max(1, round(km / speed * 60 + (2 if d.get("status") == "Assigned" else 3)))     # + parking, stairs
        arrive = t + timedelta(minutes=minutes)
        d["eta"] = {"minutes": minutes, "at": arrive.strftime("%H:%M"), "km": round(km, 1), "kmh": round(speed),
                    "to": "pickup" if d.get("status") == "Assigned" else "door", "basis": "learned" if kmh else "fixed"}
        return d

    def trip_live(self, pnr, user_id, at=None):
        d = super().trip_live(pnr, user_id, at)
        d["eta"] = None
        if d.get("done") or d.get("status") != "On the way":        # only while the vehicle is moving
            return d
        try:
            b = self.get_booking(pnr, user_id)
            plain = datetime.strptime(b["arrive_utc"][:19], "%Y-%m-%d %H:%M:%S")       # the timetable, no delay
            sched = plain + timedelta(minutes=b["delay"])
            depart = datetime.strptime(b["depart_utc"][:19], "%Y-%m-%d %H:%M:%S") + timedelta(minutes=b["delay"])
        except Exception:
            return d
        expect, basis = sched, "timetable"
        if d.get("source") == "operator" and d.get("courier"):
            total = self._km((d["pickup"]["lat"], d["pickup"]["lng"]), (d["drop"]["lat"], d["drop"]["lng"]))
            left = self._km((d["courier"]["lat"], d["courier"]["lng"]), (d["drop"]["lat"], d["drop"]["lng"]))
            hours = max(0.05, (sched - depart).total_seconds() / 3600)
            speed = max(5.0, total / hours)
            now_utc = datetime.utcnow() if at is None else at
            expect, basis = now_utc + timedelta(hours=left / speed), "operator"
        late = round((expect - sched).total_seconds() / 60)
        local = b.get("arrive_local", "")[:16]
        shift = expect - plain                              # arrive_local is the timetable time too
        try:
            local_dt = datetime.strptime(local, "%Y-%m-%d %H:%M") + shift
            local = local_dt.strftime("%H:%M")
        except ValueError:
            local = expect.strftime("%H:%M")
        d["eta"] = {"at": local, "late": max(0, late) + max(0, b["delay"]), "basis": basis,
                    "minutes": max(0, round((expect - (datetime.utcnow() if at is None else at)).total_seconds() / 60))}
        return d

    # ================================================================ 10. the courier app without network
    def courier_offline_step(self, courier_id, client_id, number, action, done_at):
        """True when this step (sent again after the network came back) was not done yet. Steps are sent once."""
        cid = re.sub(r"[^\w-]", "", str(client_id or ""))[:60]
        if len(cid) < 8:
            raise ShopError("Bad offline step.")
        with self.db() as conn:
            if conn.execute("SELECT 1 FROM courier_offline WHERE client_id = ?", (cid,)).fetchone():
                return False
            conn.execute("INSERT INTO courier_offline (client_id, courier_id, number, action, done_at, synced_at) VALUES "
                         "(?, ?, ?, ?, ?, ?)", (cid, courier_id, str(number)[:20], str(action)[:20],
                                                str(done_at or "")[:19], now()))
        return True

    def courier_offline_result(self, client_id, result):
        with self.db() as conn:
            conn.execute("UPDATE courier_offline SET result = ? WHERE client_id = ?", (str(result)[:160], client_id))

    def courier_offline_steps(self, courier_id=None, limit=30):
        with self.db() as conn:
            sql, args = "SELECT * FROM courier_offline", []
            if courier_id:
                sql, args = sql + " WHERE courier_id = ?", [courier_id]
            return [dict(r) for r in conn.execute(sql + " ORDER BY synced_at DESC LIMIT ?", args + [limit])]

    # ================================================================ 11. working-time rules
    def work_rules(self):
        with self.db() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM work_rules ORDER BY country = '*', country")]

    def work_rule(self, country, conn):
        r = conn.execute("SELECT * FROM work_rules WHERE country = ?", ((country or "").upper(),)).fetchone() or \
            conn.execute("SELECT * FROM work_rules WHERE country = '*'").fetchone()
        return dict(r) if r else None

    def save_work_rule(self, actor_id, country, day_hours, week_hours, rest_hours, note=""):
        u = self.get_user(actor_id)
        if not (u and u["is_admin"]) and not self.can(actor_id, "staff.manage"):
            raise ShopError("Only the administrator or a staff manager can change working-time rules.")
        country = str(country or "").strip().upper()
        if not (country == "*" or (len(country) == 2 and country.isalpha())):
            raise ShopError("Please write the country as 2 letters, for example RW.")
        try:
            d, w, r = float(day_hours), float(week_hours), float(rest_hours)
        except (TypeError, ValueError):
            raise ShopError("Hours must be numbers.")
        if not (1 <= d <= 24 and d <= w <= 100 and 0 <= r <= 24):
            raise ShopError("Please check the hours (a day 1-24, a week up to 100, rest 0-24).")
        with self.db() as conn:
            conn.execute("DELETE FROM work_rules WHERE country = ?", (country,))
            conn.execute("INSERT INTO work_rules (country, day_hours, week_hours, rest_hours, note, updated_by, updated_at) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?)", (country, d, w, r, " ".join(str(note or "").split())[:200],
                                                         actor_id, now()))

    @staticmethod
    def _span(day, start, end):
        a = datetime.strptime(f"{day} {start}", "%Y-%m-%d %H:%M")
        b = datetime.strptime(f"{day} {end}", "%Y-%m-%d %H:%M")
        return a, b + timedelta(days=1) if b <= a else b

    def check_work_time(self, staff_id, shifts, conn, skip_rota=None):
        """shifts = [(day, start, end)] that will be added. Problems as a list of sentences ([] = within the rules)."""
        country = self.country_of_staff(staff_id, conn)
        rule = self.work_rule(country, conn)
        if not rule:
            return []
        new_days = {d for d, _, _ in shifts}
        lo = min(date.fromisoformat(d) for d in new_days) - timedelta(days=7)
        hi = max(date.fromisoformat(d) for d in new_days) + timedelta(days=7)
        plan = {}
        for r in conn.execute("SELECT id, day, start_hm, end_hm FROM staff_rota WHERE staff_id = ? AND day >= ? AND day <= ?",
                              (staff_id, lo.isoformat(), hi.isoformat())):
            if r["id"] != skip_rota and r["day"] not in new_days:
                plan[r["day"]] = self._span(r["day"], r["start_hm"], r["end_hm"])
        for d, s, e in shifts:
            plan[d] = self._span(d, s, e)
        where = country or "this country"
        problems = []
        spans = sorted(plan.values())
        for d in sorted(new_days):
            a, b = plan[d]
            hours = (b - a).total_seconds() / 3600
            if hours > rule["day_hours"] + 1e-9:
                problems.append(f"{d}: {hours:g} h is longer than {rule['day_hours']:g} h a day ({where}).")
            monday = date.fromisoformat(d) - timedelta(days=date.fromisoformat(d).weekday())
            week = sum((y - x).total_seconds() / 3600 for x, y in spans
                       if monday <= x.date() < monday + timedelta(days=7))
            if week > rule["week_hours"] + 1e-9:
                problems.append(f"{d}: {week:g} h in that week is more than {rule['week_hours']:g} h ({where}).")
            i = spans.index((a, b))
            for j in (i - 1, i + 1):
                if 0 <= j < len(spans):
                    x, y = spans[j]
                    gap = ((a - y) if j < i else (x - b)).total_seconds() / 3600
                    if 0 <= gap < rule["rest_hours"] - 1e-9:
                        problems.append(f"{d}: only {gap:g} h of rest between two shifts; {rule['rest_hours']:g} h are "
                                        f"needed ({where}).")
        return sorted(set(problems), key=problems.index)

    def plan_shift(self, actor_id, staff_id, day, start_hm, end_hm, note="", repeat_days=1, office_id=None):
        from workforce import _day, _hm
        first, start, end = _day(day), _hm(start_hm), _hm(end_hm)
        repeat = max(1, min(int(repeat_days or 1), 31))
        if start != end:
            with self.db() as conn:
                problems = self.check_work_time(staff_id, [((first + timedelta(days=i)).isoformat(), start, end)
                                                           for i in range(repeat)], conn)
            if problems:
                raise ShopError("Working-time rule: " + " ".join(problems[:3]))
        return super().plan_shift(actor_id, staff_id, day, start_hm, end_hm, note, repeat_days, office_id)

    def offer_swap(self, user_id, rota_id, to_staff_id):
        with self.db() as conn:
            r = conn.execute("SELECT day, start_hm, end_hm FROM staff_rota WHERE id = ?", (rota_id,)).fetchone()
            problems = self.check_work_time(int(to_staff_id), [(r["day"], r["start_hm"], r["end_hm"])], conn) if r else []
        if problems:
            raise ShopError("This colleague cannot take the shift - working-time rule: " + " ".join(problems[:2]))
        return super().offer_swap(user_id, rota_id, to_staff_id)

    def decide_swap(self, actor_id, swap_id, approve):
        if approve:
            with self.db() as conn:
                s = conn.execute("SELECT s.to_staff, r.day, r.start_hm, r.end_hm FROM shift_swaps s JOIN staff_rota r "
                                 "ON r.id = s.rota_id WHERE s.id = ?", (swap_id,)).fetchone()
                problems = self.check_work_time(s["to_staff"], [(s["day"], s["start_hm"], s["end_hm"])], conn) if s else []
            if problems:
                raise ShopError("The swap breaks a working-time rule: " + " ".join(problems[:2]))
        return super().decide_swap(actor_id, swap_id, approve)

    # ================================================================ 12. first days by job
    def _role_items(self, staff_id):
        with self.db() as conn:
            r = conn.execute("SELECT role FROM staff WHERE id = ?", (staff_id,)).fetchone()
        role = (r["role"] if r else "") or ""
        return role, [(f"{role}:{k}", text) for k, text in ROLE_ONBOARDING.get(role, [])]

    def onboarding_of(self, staff_id):
        out = super().onboarding_of(staff_id)
        role, extra = self._role_items(staff_id)
        with self.db() as conn:
            done = {r["item"]: r["done_at"] for r in conn.execute("SELECT item, done_at FROM onboarding_done WHERE staff_id = ?",
                                                                    (staff_id,))}
        for key, text in extra:
            out["items"].append({"key": key, "text": text, "auto": False, "done": key in done, "at": done.get(key, ""),
                                 "job": True})
        out["done"] = sum(i["done"] for i in out["items"])
        out["total"] = len(out["items"])
        out["complete"] = all(i["done"] for i in out["items"])
        out["role"] = role
        return out

    def tick_onboarding(self, actor_id, staff_id, item, done=True):
        _, extra = self._role_items(staff_id)
        if item not in {k for k, _ in extra}:
            return super().tick_onboarding(actor_id, staff_id, item, done)
        w = self.worker_of(actor_id)
        if not (w and w["id"] == int(staff_id)):
            with self.db() as conn:
                self._target(conn, actor_id, staff_id, "staff.manage")
        with self.db() as conn:
            conn.execute("DELETE FROM onboarding_done WHERE staff_id = ? AND item = ?", (staff_id, item))
            if done:
                conn.execute("INSERT INTO onboarding_done (staff_id, item, done_by, done_at) VALUES (?, ?, ?, ?)",
                             (staff_id, item, actor_id, now()))

    # ================================================================ 13. holidays from an official calendar
    def import_holidays(self, actor_id, country, year):
        """Public holidays of the whole country from Nager.Date (free, no key). Days that are already in the list
        are kept as they are (a manager may have changed them)."""
        country = str(country or "").strip().upper()
        try:
            year = int(year)
        except (TypeError, ValueError):
            raise ShopError("Please choose the year.")
        if not (len(country) == 2 and country.isalpha()) or not 2000 <= year <= 2100:
            raise ShopError("Please write the country as 2 letters and a year.")
        self._holiday_actor(actor_id, country)
        url = f"https://date.nager.at/api/v3/PublicHolidays/{year}/{country}"
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "YoDelivery-Holidays/10"})
            with (self.http or urllib.request.urlopen)(req, timeout=15) as resp:
                raw = resp.read()
            rows = json.loads(raw.decode("utf-8")) if raw.strip() else []
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise ShopError("The calendar service has no holidays for this country.")
            raise ShopError(f"The calendar service answered {e.code}.")
        except (OSError, ValueError):
            raise ShopError("The calendar service cannot be reached right now.")
        if not rows:
            raise ShopError("The calendar service has no holidays for this country and year.")
        added = skipped = 0
        with self.db() as conn:
            have = {r["day"] for r in conn.execute("SELECT day FROM public_holidays WHERE country = ? AND day LIKE ?",
                                                   (country, f"{year}-%"))}
        for h in rows:
            if not h.get("global", True) or "Public" not in (h.get("types") or ["Public"]):
                skipped += 1
                continue
            if h.get("date") in have:
                skipped += 1
                continue
            name = h.get("name") or h.get("localName") or "Holiday"
            local = h.get("localName") or ""
            self.save_holiday(actor_id, country, h["date"], name if not local or local == name else f"{name} ({local})"[:80])
            added += 1
        self.log(actor_id, "Holidays imported", f"{country} {year}: {added} added, {skipped} skipped (Nager.Date)")
        return {"added": added, "skipped": skipped, "source": "date.nager.at"}

    # ================================================================ 14. photo of the worker
    def save_staff_photo(self, actor_id, staff_id, blob, mime):
        from PIL import Image, ImageOps, UnidentifiedImageError
        w = self.worker_of(actor_id)
        if not (w and w["id"] == int(staff_id)):
            with self.db() as conn:
                self._target(conn, actor_id, staff_id, "staff.manage")
        if mime not in ("image/jpeg", "image/png") or not 0 < len(blob) <= V9.MAX_FILE:
            raise ShopError("Please choose a JPG or PNG photo of at most 2 MB.")
        self.scan_file("staff photo", f"staff-{staff_id}", blob, mime, actor_id)
        try:
            img = ImageOps.exif_transpose(Image.open(io.BytesIO(blob))).convert("RGB")
        except (UnidentifiedImageError, OSError):
            raise ShopError("This is not a photo.")
        face = 0
        try:
            import photocheck
            face = len(photocheck.faces(img) or [])
        except Exception:
            logging.getLogger(__name__).debug("Optional operation failed at %s", __name__)
        img = ImageOps.fit(img, (320, 320))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=85)
        media = f"private/staff/{int(staff_id)}.jpg"
        self.save_media(media, "image/jpeg", buf.getvalue())
        with self.db() as conn:
            conn.execute("DELETE FROM staff_photos WHERE staff_id = ?", (staff_id,))
            conn.execute("INSERT INTO staff_photos (staff_id, media, face, by_user, at) VALUES (?, ?, ?, ?, ?)",
                         (staff_id, media, 1 if face == 1 else 0, actor_id, now()))
        return face == 1

    def staff_photo(self, staff_id):
        with self.db() as conn:
            r = conn.execute("SELECT media FROM staff_photos WHERE staff_id = ?", (staff_id,)).fetchone()
        if not r:
            return None
        m = self.media(r["media"])
        return m[1] if isinstance(m, tuple) else m

    def recent_clock_ins(self, office_id, minutes=15):
        since = (datetime.now() - timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")
        with self.db() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT s.id AS staff_id, u.name, s.title, sh.start_at, sh.in_proof, p.staff_id AS has_photo "
                "FROM staff_shifts sh JOIN staff s ON s.id = sh.staff_id JOIN users u ON u.id = s.user_id "
                "LEFT JOIN staff_photos p ON p.staff_id = s.id WHERE sh.office_id = ? AND sh.start_at >= ? "
                "ORDER BY sh.id DESC LIMIT 8", (office_id, since))]
        for r in rows:
            r["name"] = (r["name"] or "").split(" ")[0]
            r["photo"] = bool(r.pop("has_photo"))
        return rows

    # ================================================================ 15. CSV that also changes products, pictures by link
    def fetch_picture(self, url):
        mime, blob = (self.url_fetcher or safe_fetch)(url)
        if mime not in ("image/jpeg", "image/png", "image/webp"):
            raise ShopError("The address is not a JPG, PNG or WEBP picture.")
        self.scan_file("picture by link", url[:80], blob, mime)
        return mime, blob

    def _picture_from_bytes(self, slug, mime, blob):
        import images
        from werkzeug.datastructures import FileStorage
        ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}[mime]
        return images.save_product_images([FileStorage(stream=io.BytesIO(blob), filename="link" + ext)], slug, self)

    def import_products_csv(self, seller_id, text):
        """Version 1.10: a row whose "slug" is one of the seller's products changes it. Price, MRP and stock change at
        once; a new name, text, brand or category goes to the admin for approval again (as in the form).
        "image_url" (https) downloads the picture. Returns {"added", "updated", "pictures", "errors"}."""
        raw = text.encode("utf-8") if isinstance(text, str) else bytes(text or b"")
        self.scan_file("product CSV", f"seller-{seller_id}.csv", raw, "text/csv")
        text = raw.decode("utf-8", "replace")
        try:
            rows = list(csv.DictReader(io.StringIO(text.lstrip("﻿"))))
        except csv.Error:
            raise ShopError("This file is not a CSV table.")
        if not rows:
            raise ShopError("The file has no rows.")
        if len(rows) > V9.CSV_MAX:
            raise ShopError(f"A file can have {V9.CSV_MAX} products at most.")
        head = {str(k or "").strip().lower() for k in rows[0]}
        if "slug" not in head and "image_url" not in head:
            res = super().import_products_csv(seller_id, text)
            return dict(res, updated=0, pictures=0)
        if "slug" not in head:
            need = {"name", "brand", "category", "price", "stock"} - head
            if need:
                raise ShopError("The file needs these columns: " + ", ".join(sorted(need)) + ".")
        out = {"added": 0, "updated": 0, "pictures": 0, "errors": []}
        for n, row in enumerate(rows, 2):
            r = {str(k or "").strip().lower(): str(v or "").strip() for k, v in row.items()}
            if any(v[:1] in ("=", "+", "@") for v in r.values()):
                out["errors"].append((n, "A value starts with =, + or @."))
                continue
            try:
                slug = self._csv_row(seller_id, r, out)
                if r.get("image_url"):
                    mime, blob = self.fetch_picture(r["image_url"])
                    self._picture_from_bytes(slug, mime, blob)
                    out["pictures"] += 1
            except ShopError as e:
                out["errors"].append((n, str(e)))
        return out

    def _csv_row(self, seller_id, r, out):
        slug = r.get("slug", "")
        p = None
        if slug:
            try:
                p = self.get_product(slug=slug)
            except ShopError:
                p = None
            if p is None or p.seller_id != seller_id:
                raise ShopError("No product of yours has this slug.")
        if p is None:
            form = {"name": r.get("name", ""), "brand": r.get("brand", ""), "category": r.get("category", "").lower(),
                    "price": r.get("price", ""), "mrp": r.get("mrp") or r.get("price", ""), "stock": r.get("stock", ""),
                    "about": (r.get("about") or r.get("name", "")).replace(" | ", "\n"), "tags": r.get("tags", ""),
                    "active": "no"}
            new = self.save_seller_product(seller_id, form)
            out["added"] += 1
            return new
        money = {}
        for col in ("price", "mrp"):
            if r.get(col):
                try:
                    money[col] = round(float(r[col]) * 100)
                except ValueError:
                    raise ShopError(f"{col} must be a number.")
        if r.get("stock"):
            try:
                money["stock"] = int(r["stock"])
            except ValueError:
                raise ShopError("stock must be a number.")
        price, mrp = money.get("price", p.price), money.get("mrp", p.mrp)
        if price <= 0 or mrp < price:
            raise ShopError("Price must be more than 0 and MRP cannot be lower than the price.")
        if not 0 <= money.get("stock", p.stock) <= 100000:
            raise ShopError("Stock must be between 0 and 100000.")
        text_change = any(r.get(c) and r[c] != getattr(p, c, "") for c in ("name", "brand", "category", "tags")) or \
            (r.get("about") and r["about"].replace(" | ", "\n") != "\n".join(p.about))
        if text_change:
            form = {"name": r.get("name") or p.name, "brand": r.get("brand") or p.brand,
                    "category": (r.get("category") or p.category).lower(), "price": price / 100, "mrp": mrp / 100,
                    "stock": money.get("stock", p.stock), "about": (r.get("about") or "\n".join(p.about)).replace(" | ", "\n"),
                    "specs": "\n".join(f"{k}: {v}" for k, v in (p.specs or {}).items()), "tags": r.get("tags") or p.tags,
                    "active": "yes" if p.active else "no"}
            self.save_seller_product(seller_id, form, p.id)
        elif money:
            with self.db() as conn:
                conn.execute("UPDATE products SET price = ?, mrp = ?, stock = ? WHERE id = ?",
                             (price, mrp, money.get("stock", p.stock), p.id))
        out["updated"] += 1
        return p.slug

    # ================================================================ 16. second person for drafts, gallery
    def site_editors(self):
        with self.db() as conn:
            ids = {r["id"] for r in conn.execute("SELECT id FROM users WHERE is_admin = 1 AND blocked = 0")}
            ids |= {r["user_id"] for r in conn.execute("SELECT user_id FROM staff WHERE status = 'Active'")}
        return sorted(u for u in ids if self.can(u, "site.manage"))

    def two_person_rule(self):
        return len(self.site_editors()) >= 2

    def save_page_draft(self, actor_id, slug, lang, title, body, publish_at=""):
        super().save_page_draft(actor_id, slug, lang, title, body, publish_at)
        with self.db() as conn:
            conn.execute("DELETE FROM draft_reviews WHERE slug = ? AND lang = ?", (slug, lang))
            conn.execute("INSERT INTO draft_reviews (slug, lang, author_id, status, asked_at) VALUES (?, ?, ?, 'Waiting', ?)",
                         (slug, lang, actor_id, now()))
            for uid in self.site_editors():
                if uid != actor_id:
                    self.notify(conn, uid, "A page draft waits for your check: {0}".replace("{0}", slug),
                                "A second person must approve it before it is published.", url="/admin/site/reviews")

    def draft_review(self, slug, lang):
        with self.db() as conn:
            r = conn.execute("SELECT d.*, u.name AS author FROM draft_reviews d LEFT JOIN users u ON u.id = d.author_id "
                             "WHERE d.slug = ? AND d.lang = ?", (slug, lang)).fetchone()
        return dict(r) if r else None

    def draft_reviews(self, waiting_only=True):
        with self.db() as conn:
            return [dict(r) for r in conn.execute(
                # Fixed review predicate or internal schema list.
                "SELECT d.*, u.name AS author, v.name AS reviewer FROM draft_reviews d LEFT JOIN users u ON u.id = d.author_id "  # nosec B608
                "LEFT JOIN users v ON v.id = d.reviewer_id" + (" WHERE d.status = 'Waiting'" if waiting_only else "") +
                " ORDER BY d.id DESC LIMIT 50")]

    def review_draft(self, actor_id, slug, lang, approve, note=""):
        self._site_actor(actor_id)
        r = self.draft_review(slug, lang)
        if r is None:
            raise ShopError("This page has no draft to check.")
        if r["author_id"] == actor_id:
            raise ShopError("The person who wrote the draft cannot approve it. Ask a colleague.")
        note = " ".join(str(note or "").split())[:300]
        if not approve and len(note) < 3:
            raise ShopError("Please write what should be changed.")
        with self.db() as conn:
            conn.execute("UPDATE draft_reviews SET status = ?, reviewer_id = ?, note = ?, decided_at = ? WHERE id = ?",
                         ("Approved" if approve else "Changes", actor_id, note, now(), r["id"]))
            if r["author_id"]:
                self.notify(conn, r["author_id"], ("Your draft was approved: {0}" if approve else "Your draft needs changes: {0}")
                            .replace("{0}", slug), note or "It can be published now.", url=f"/admin/site/pages/{slug}")
        self.log(actor_id, "Page draft " + ("approved" if approve else "sent back"), f"{slug} ({lang})")

    def publish_page_draft(self, actor_id, slug, lang):
        if self.two_person_rule():
            r = self.draft_review(slug, lang)
            if not r or r["status"] != "Approved":
                raise ShopError("A second person must approve this draft before it is published.")
        super().publish_page_draft(actor_id, slug, lang)
        with self.db() as conn:
            conn.execute("UPDATE draft_reviews SET status = 'Published', decided_at = ? WHERE slug = ? AND lang = ?",
                         (now(), slug, lang))

    def publish_due_pages(self, at=None):
        t = (at or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
        with self.db() as conn:
            due = [dict(r) for r in conn.execute("SELECT slug, lang FROM site_pages WHERE draft_body != '' AND "
                                                 "publish_at != '' AND publish_at <= ?", (t,))]
        two = self.two_person_rule()
        admin, done = self._first_admin(), 0
        for p in due:
            r = self.draft_review(p["slug"], p["lang"])
            if two and (not r or r["status"] != "Approved"):
                continue                             # waits for the second person; it is published after the check
            self.publish_page_draft((r or {}).get("reviewer_id") or admin, p["slug"], p["lang"])
            done += 1
        return done

    def gallery(self):
        with self.db() as conn:
            pics = [dict(r) for r in conn.execute("SELECT name, mime, created_at, LENGTH(data) AS size FROM media WHERE "
                                                  "name LIKE 'site/%' ORDER BY created_at DESC LIMIT 200")]
            bodies = " ".join(r["body"] + " " + r["draft_body"] for r in conn.execute("SELECT body, draft_body FROM site_pages"))
            bodies += " " + " ".join(r["image"] or "" for r in conn.execute("SELECT image FROM site_slides"))
        for p in pics:
            p["used"] = p["name"] in bodies
            p["kb"] = round((p["size"] or 0) * 3 / 4 / 1024)              # base64 in the database
        return pics

    def delete_picture(self, actor_id, name):
        self._site_actor(actor_id)
        if not str(name).startswith("site/"):
            raise ShopError("Only pictures of pages can be removed here.")
        pic = next((p for p in self.gallery() if p["name"] == name), None)
        if pic is None:
            raise ShopError("This picture does not exist.")
        if pic["used"]:
            raise ShopError("This picture is used in a page or a banner. Remove it there first.")
        with self.db() as conn:
            conn.execute("DELETE FROM media WHERE name = ?", (name,))

    # ================================================================ 17. restore test on PostgreSQL too
    def check_backup(self, backup_id, blob=None):
        if not self.database.is_postgres:
            return super().check_backup(backup_id, blob)
        blob = blob if blob is not None else self.backup_blob(backup_id)
        ok, tables, rows, note = False, 0, 0, ""
        schema = "yo_restore_" + secrets.token_hex(4)
        try:
            data = self.unpack(blob)
            with self.db() as conn:
                conn.execute(f"CREATE SCHEMA {schema}")
            sep = "&" if "?" in self.db_path else "?"
            url = f"{self.db_path}{sep}yo_schema={schema}"     # v2.1: not options=-csearch_path (Neon's pooler refuses it)
            copy = type(self)(url, env=dict(self.env, FX_ON_SEED="0"))
            try:
                copy.import_data(data)
                with copy.db() as conn:
                    bad = []
                    for t, want in data["tables"].items():
                        # Fixed review predicate or internal schema list.
                        have = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]  # nosec B608
                        tables, rows = tables + 1, rows + have
                        if have != len(want):
                            bad.append(f"{t}: {have} of {len(want)}")
                ok, note = not bad, ("PostgreSQL, temporary schema. " + "; ".join(bad))[:200]
            finally:
                copy.database.close()
        except Exception as e:
            note = f"{type(e).__name__}: {e}"[:200]
        finally:
            try:
                with self.db() as conn:
                    conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            except Exception:
                logging.getLogger(__name__).debug("Optional operation failed at %s", __name__)
        with self.db() as conn:
            conn.execute("INSERT INTO backup_checks (backup_id, ok, tables, row_count, note, at) VALUES (?, ?, ?, ?, ?, ?)",
                         (backup_id, 1 if ok else 0, tables, rows, note, now()))
        return {"ok": ok, "tables": tables, "rows": rows, "note": note}

    # ================================================================ 18. machines and limits per network
    _started = now()

    def machine_beat(self):
        machine = self.env.get("FLY_MACHINE_ID") or socket.gethostname()[:40] or "local"
        region = self.env.get("FLY_REGION") or "local"
        with self.db() as conn:
            if not conn.execute("UPDATE machine_beats SET last_seen = ?, region = ?, version = ? WHERE machine = ?",
                                (now(), region, VERSION, machine)).rowcount:
                conn.execute("INSERT INTO machine_beats (machine, region, version, started_at, last_seen) VALUES "
                             "(?, ?, ?, ?, ?)", (machine, region, VERSION, self._started, now()))
            conn.execute("DELETE FROM machine_beats WHERE last_seen < ?",
                         ((datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S"),))
        return machine

    def machines(self, minutes=5):
        since = (datetime.now() - timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")
        with self.db() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM machine_beats ORDER BY region, machine")]
        for r in rows:
            r["alive"] = r["last_seen"] >= since
        return rows

    def system_status(self):
        parts = super().system_status()
        try:
            ms = self.machines()
            alive = [m for m in ms if m["alive"]]
            regions = sorted({m["region"] for m in alive})
            parts.insert(1, {"part": "Servers", "ok": bool(alive) or not ms,
                             "note": (f"{len(alive)} answered in the last 5 minutes ({', '.join(regions)})" if alive
                                      else "No server reported yet")})
        except Exception:
            logging.getLogger(__name__).debug("Optional operation failed at %s", __name__)
        parts.insert(0, {"part": "Release", "ok": True, "note": f"Version {RELEASE}"})
        if self.gateway() == "stripe":
            parts = [dict(p, note="Stripe test mode") if p["part"] == "Card payments" else p for p in parts]
        return parts

    def rate_ok(self, name, who):
        ok = super().rate_ok(name, who)
        net = network_of(who)
        if not ok or not net:
            return ok
        limit, per = V9.LIMITS[name]
        slot = int(time.time() // per)
        bucket = f"{name}@{net}"[:120]
        with self.db() as conn:
            r = conn.execute("SELECT n FROM rate_hits WHERE bucket = ? AND slot = ?", (bucket, slot)).fetchone()
            if r is None:
                conn.execute("INSERT INTO rate_hits (bucket, slot, n) VALUES (?, ?, 1)", (bucket, slot))
                return True
            conn.execute("UPDATE rate_hits SET n = n + 1 WHERE bucket = ? AND slot = ?", (bucket, slot))
            if r["n"] >= limit * NET_TIMES:
                if r["n"] == limit * NET_TIMES:
                    conn.execute("INSERT INTO rate_blocks (what, who, at) VALUES (?, ?, ?)", (name + " (network)", net, now()))
                return False
        return True

    # ================================================================ 20. price and stock alerts
    def watch_product(self, user_id, product_id, kind):
        if kind not in ("price", "stock"):
            raise ShopError("Unknown alert.")
        p = self.get_product(pid=product_id)
        if kind == "stock" and p.stock > 0:
            raise ShopError("This product is in stock now.")
        with self.db() as conn:
            conn.execute("DELETE FROM product_watches WHERE user_id = ? AND product_id = ? AND kind = ?",
                         (user_id, product_id, kind))
            conn.execute("INSERT INTO product_watches (user_id, product_id, kind, price_then, created_at) VALUES "
                         "(?, ?, ?, ?, ?)", (user_id, product_id, kind, p.price, now()))

    def unwatch_product(self, user_id, product_id, kind):
        with self.db() as conn:
            conn.execute("DELETE FROM product_watches WHERE user_id = ? AND product_id = ? AND kind = ?",
                         (user_id, product_id, kind))

    def watches_of(self, user_id, product_id=None):
        with self.db() as conn:
            sql = ("SELECT w.*, p.name, p.slug, p.price, p.stock FROM product_watches w JOIN products p ON p.id = w.product_id "
                   "WHERE w.user_id = ? AND w.done_at = ''")
            args = [user_id]
            if product_id:
                sql, args = sql + " AND w.product_id = ?", args + [product_id]
            return [dict(r) for r in conn.execute(sql + " ORDER BY w.id DESC", args)]

    def check_watches(self):
        sent = 0
        with self.db() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT w.*, p.name, p.slug, p.price, p.stock, p.active, p.approved FROM product_watches w JOIN products p "
                "ON p.id = w.product_id WHERE w.done_at = ''")]
            for w in rows:
                if not (w["active"] and w["approved"]):
                    continue
                if w["kind"] == "price" and w["price"] < w["price_then"]:
                    was, new = w["price_then"] / 100, w["price"] / 100
                    self.notify(conn, w["user_id"], "Price drop: {0}".replace("{0}", w["name"][:60]),
                                "Now ₹{0} (was ₹{1}).".replace("{0}", f"{new:,.0f}").replace("{1}", f"{was:,.0f}"),
                                url=f"/product/{w['slug']}")
                elif w["kind"] == "stock" and w["stock"] > 0:
                    self.notify(conn, w["user_id"], "Back in stock: {0}".replace("{0}", w["name"][:60]),
                                "It can be ordered again.", url=f"/product/{w['slug']}")
                else:
                    continue
                conn.execute("UPDATE product_watches SET done_at = ? WHERE id = ?", (now(), w["id"]))
                sent += 1
        return sent

    # ================================================================ 21. a cart that was left
    def save_cart(self, user_id, cart):
        self.save_cart_basic(user_id, cart)
        with self.db() as conn:
            if cart:
                if not conn.execute("UPDATE cart_touch SET at = ? WHERE user_id = ?", (now(), user_id)).rowcount:
                    conn.execute("INSERT INTO cart_touch (user_id, at) VALUES (?, ?)", (user_id, now()))
            else:
                conn.execute("DELETE FROM cart_touch WHERE user_id = ?", (user_id,))

    def remind_carts(self, at=None, hours=24):
        """Once per cart: a reminder 24 hours after the last change (not older than 7 days, not after an order)."""
        t = at or datetime.now()
        old = (t - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
        too_old = (t - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
        sent = 0
        with self.db() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM cart_touch WHERE at <= ? AND at >= ? AND reminded_at < at",
                                                  (old, too_old))]
            for r in rows:
                n = conn.execute("SELECT COALESCE(SUM(qty), 0) FROM cart WHERE user_id = ?", (r["user_id"],)).fetchone()[0]
                ordered = conn.execute("SELECT 1 FROM orders WHERE user_id = ? AND placed_at >= ?",
                                       (r["user_id"], r["at"])).fetchone()
                conn.execute("UPDATE cart_touch SET reminded_at = ? WHERE user_id = ?", (now(), r["user_id"]))
                if n and not ordered:
                    self.notify(conn, r["user_id"], "You left {0} items in your cart".replace("{0}", str(n)),
                                "They are kept for you. Prices and stock can change.", url="/cart")
                    sent += 1
        return sent

    # ================================================================ 22. questions about a product
    def ask_question(self, user_id, product_id, text):
        q = " ".join(str(text or "").split())
        if not 10 <= len(q) <= 300:
            raise ShopError("Please write a question of 10 to 300 characters.")
        if re.search(r"https?://|www\.|@\w+\.\w", q):
            raise ShopError("Please do not put links or e-mail addresses in a question.")
        if not self.rate_ok("question", f"u{user_id}"):
            raise ShopError("You can ask 5 questions a day.")
        p = self.get_product(pid=product_id)
        with self.db() as conn:
            qid = conn.execute("INSERT INTO product_questions (product_id, user_id, question, created_at) VALUES (?, ?, ?, ?)",
                               (product_id, user_id, q, now())).lastrowid
            if p.seller_id:
                owner = conn.execute("SELECT user_id FROM sellers WHERE id = ?", (p.seller_id,)).fetchone()
                if owner:
                    self.notify(conn, owner["user_id"], "A customer asks about {0}".replace("{0}", p.name[:50]), q[:200],
                                url="/seller/questions")
        return qid

    def _may_answer(self, user_id, product_id):
        try:
            p = self.get_product(pid=product_id)
        except ShopError:
            return False
        if self.can(user_id, "catalog.manage") or (self.get_user(user_id) or {}).get("is_admin"):
            return True
        s = self.seller_of(user_id)
        return bool(s and p.seller_id == s["id"])

    def answer_question(self, user_id, question_id, text, hide=False):
        with self.db() as conn:
            q = conn.execute("SELECT * FROM product_questions WHERE id = ?", (question_id,)).fetchone()
        if q is None or not self._may_answer(user_id, q["product_id"]):
            raise ShopError("You cannot answer this question.")
        if hide:
            with self.db() as conn:
                conn.execute("UPDATE product_questions SET status = 'Hidden', answered_by = ?, answered_at = ? WHERE id = ?",
                             (user_id, now(), question_id))
            return
        a = str(text or "").strip()[:1000]
        if len(a) < 2:
            raise ShopError("Please write the answer.")
        with self.db() as conn:
            conn.execute("UPDATE product_questions SET answer = ?, answered_by = ?, answered_at = ?, status = 'Answered' "
                         "WHERE id = ?", (a, user_id, now(), question_id))
            p = conn.execute("SELECT name, slug FROM products WHERE id = ?", (q["product_id"],)).fetchone()
            self.notify(conn, q["user_id"], "Your question was answered: {0}".replace("{0}", p["name"][:50]), a[:200],
                        url=f"/product/{p['slug']}#questions")

    def product_questions(self, product_id, user_id=None):
        with self.db() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT q.*, u.name AS asker FROM product_questions q JOIN users u ON u.id = q.user_id WHERE q.product_id = ? "
                "AND (q.status = 'Answered' OR (q.status = 'Waiting' AND q.user_id = ?)) ORDER BY q.answered_at DESC, q.id DESC "
                "LIMIT 30", (product_id, user_id or 0))]
        for r in rows:
            parts = (r.pop("asker") or "").split()
            r["asker"] = (parts[0] + (" " + parts[-1][0] + "." if len(parts) > 1 else "")) if parts else "Customer"
        return rows

    def questions_to_answer(self, user_id):
        s = self.seller_of(user_id)
        staff = self.can(user_id, "catalog.manage") or (self.get_user(user_id) or {}).get("is_admin")
        with self.db() as conn:
            sql = ("SELECT q.*, p.name, p.slug FROM product_questions q JOIN products p ON p.id = q.product_id "
                   "WHERE q.status = 'Waiting'")
            args = []
            if not staff:
                if not s:
                    return []
                sql, args = sql + " AND p.seller_id = ?", [s["id"]]
            return [dict(r) for r in conn.execute(sql + " ORDER BY q.id LIMIT 100", args)]

    # ================================================================ 23. invite a friend
    REFERRAL_POINTS = 200

    def referral_code(self, user_id):
        with self.db() as conn:
            r = conn.execute("SELECT code FROM referral_codes WHERE user_id = ?", (user_id,)).fetchone()
            if r:
                return r["code"]
            u = conn.execute("SELECT name FROM users WHERE id = ?", (user_id,)).fetchone()
            base = re.sub(r"[^A-Z]", "", (u["name"] if u else "").upper().split(" ")[0])[:6] or "YO"
            for _ in range(20):
                code = base + secrets.choice("23456789") + "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789")
                                                                  for _ in range(3))
                if not conn.execute("SELECT 1 FROM referral_codes WHERE code = ?", (code,)).fetchone():
                    conn.execute("INSERT INTO referral_codes (user_id, code, created_at) VALUES (?, ?, ?)", (user_id, code, now()))
                    return code
        raise ShopError("Please try again.")

    def use_referral(self, invitee_id, code):
        """Called after a new account is made with an invitation link. Both get points after the first paid order."""
        code = re.sub(r"[^A-Z0-9]", "", str(code or "").upper())[:12]
        if not code:
            return False
        with self.db() as conn:
            r = conn.execute("SELECT user_id FROM referral_codes WHERE code = ?", (code,)).fetchone()
            if r is None or r["user_id"] == invitee_id:
                return False
            if conn.execute("SELECT 1 FROM referral_uses WHERE invitee_id = ?", (invitee_id,)).fetchone():
                return False
            conn.execute("INSERT INTO referral_uses (inviter_id, invitee_id, created_at) VALUES (?, ?, ?)",
                         (r["user_id"], invitee_id, now()))
        return True

    def referrals_of(self, user_id):
        with self.db() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT r.created_at, r.rewarded_at, u.name FROM referral_uses r JOIN users u ON u.id = r.invitee_id "
                "WHERE r.inviter_id = ? ORDER BY r.id DESC", (user_id,))]
        for r in rows:
            r["name"] = (r["name"] or "").split(" ")[0]
        return rows

    def reward_referrals(self):
        done = 0
        with self.db() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM referral_uses WHERE rewarded_at = ''")]
            for r in rows:
                if not conn.execute("SELECT 1 FROM orders WHERE user_id = ? AND payment_status = 'Paid' AND cancelled_at = ''",
                                    (r["invitee_id"],)).fetchone():
                    continue
                for uid in (r["inviter_id"], r["invitee_id"]):
                    self.add_points(conn, uid, self.REFERRAL_POINTS, "Invite a friend", str(r["id"]), once=True)
                conn.execute("UPDATE referral_uses SET rewarded_at = ? WHERE id = ?", (now(), r["id"]))
                self.notify(conn, r["inviter_id"], "Your friend made the first order",
                            "You both got {0} Yo points.".replace("{0}", str(self.REFERRAL_POINTS)), url="/rewards")
                done += 1
        return done

    # ================================================================ every minute
    def housekeeping(self, today=None):
        done = super().housekeeping(today)
        if done is None:
            return None
        jobs = [("machine", self.machine_beat)]
        slot = datetime.now().strftime("%Y-%m-%d %H:") + str(datetime.now().minute // 15)
        if self.claim_period("last_v10_quarter", slot):
            jobs += [("watches", self.check_watches), ("referrals", self.reward_referrals)]
        if self.claim_period("last_cart_hour", datetime.now().strftime("%Y-%m-%d %H")):
            jobs.append(("carts", self.remind_carts))
        for name, job in jobs:
            try:
                done[name] = job()
            except Exception as e:
                done[name + "_error"] = str(e)[:120]
        return done
