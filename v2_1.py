"""
v2_1.py - version 2.1 (mixin class used by Store): ready for a safe launch.

Version 2.1 is the first release of the second series (1.1 ... 1.10, then 2.1). It turns the demo into a shop that
can go live one part at a time, and closes the limits and the future scope written at the end of version 1.10.

Launch control
    1  Maintenance mode for every part of the system (card payments, mobile money, e-invoices, the partner API,
       payroll, payouts ...) and for the whole site. A part in maintenance shows a message in the visitor's language,
       lets the work that already started finish or be cancelled, pauses its background jobs and is shown on the
       status page. Windows can be planned ahead. Parts that still work in test mode START in maintenance on the
       live server (Fly.io) and the administrator switches them on one by one.
    2  Feature flags: a new part can be on for a percentage of the people, for some countries, offices or roles.
    3  An audit trail of every movement of money, change of access, published page, partner event and switch, with
       a hash chain (a changed or deleted row breaks the chain) and a CSV export.
Running it
    4  Every request gets a request id, a log line in JSON and a Server-Timing header (time and number of queries);
       slow requests keep their queries (traces). /metrics speaks the Prometheus format.
    5  Anomaly alerts: the numbers of the last 10 minutes are compared with the day before (a z-score).
    6  A live KPI page for managers: what each person sees depends on his abilities.
    7  Read replica and analytics database: heavy reports can read from DATABASE_READ_URL, and the warehouse is copied
       every night to ANALYTICS_DATABASE_URL.
Sign-in and help desk
    8  Sign in with a code sent by SMS to the mobile number, and a new password with an SMS code.
    9  E-mail replies from Mailgun and Postmark (their own formats and signatures) go into the help-desk chat;
       help-desk files are deleted 180 days after the question was closed.
Money
    10 A clear test/live switch for card payments (live Stripe keys work only after the switch is on), UPI payment
       links (upi://pay) that any UPI app opens, payouts through RazorpayX, and a send queue for e-invoices (a GSP of
       India's IRP) and for Russian EDO documents (a UPD in XML).
Maps, search, people
    11 Live traffic for the arrival time (TomTom), courier photos kept on the phone without network (v2_1.js).
    12 Search: Snowball stems in six languages (stemmers.py), sentence embeddings when a service is set, and words of
       the same meaning learned from the searches that found nothing.
    13 Holidays of Rwanda for any year (fixed dates and Easter; Eid is marked "by the moon, confirm"), working-time
       rules marked as checked by a lawyer (who, when, source), the worker photo compared with the ID photo.
Privacy
    14 Consents (marketing messages, personal recommendations, analytics) that a customer gives and takes back, with
       a log; the data-residency register (where the data of each country must be kept).
"""

import logging
import base64
import csv
import hashlib
import hmac
import io
import json
import math
import re
import secrets
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

import i18n
import v9 as V9
import world
from core import ShopError, now

V9.LIMITS.setdefault("sms_code", (5, 900))          # 5 codes in 15 minutes per number and per network

RELEASE = "2.2"            # release names: 1.1 ... 1.10, then 2.1 ... 2.10 (see README)

# ---------------------------------------------------------------------------------------------------------------- parts
# key: (name, test mode? (env -> bool), {endpoint: methods blocked}, endpoints that may still finish work, job kinds)
_ALL = "*"


def _env_on(name):
    return lambda env: str(env.get(name, "")).strip() not in ("1", "true", "yes")


MODULES = {
    "shop_checkout": ("Placing shop orders", lambda env: False, {"checkout": "POST", "order_again": "POST"}, (), ()),
    "card_payments": ("Card payments", lambda env: not str(env.get("STRIPE_SECRET_KEY", "")).startswith("sk_live"),
                      {"pay_order": "POST", "pay_saved_card": _ALL}, ("stripe_return", "stripe_webhook"), ()),
    "mobile_money": ("M-Pesa, MoMo, SBP and UPI", _env_on("MOBILE_MONEY_LIVE"),
                     {"pay_mobile": "POST", "pay_mobile_phone": "POST", "upi_link": _ALL}, ("payment_callback",), ()),
    "yo_pay": ("Yo Pay top-ups and transfers", _env_on("YO_PAY_LIVE"), {"pay_send": "POST", "pay_add": "POST"}, (),
               ("bank_settle",)),
    "courier_booking": ("Booking parcels", lambda env: False, {"courier_book": "POST"}, (), ()),
    "ticket_booking": ("Booking bus, train and flight tickets", lambda env: False,
                       {"tickets_hold": "POST", "tickets_waitlist": "POST"}, ("tickets_pay", "tickets_cancel"), ()),
    "signup": ("New accounts", lambda env: False, {"signup": "POST", "auth_complete": "POST"}, (), ()),
    "sms_login": ("Sign-in with an SMS code", lambda env: not (env.get("TWILIO_ACCOUNT_SID") and env.get("TWILIO_FROM")),
                  {"phone_login": _ALL, "phone_recover": _ALL}, (), ()),
    "helpdesk_uploads": ("Files at the help desk", lambda env: False, {"support_file_add": "POST"}, (), ()),
    "inbound_email": ("E-mail replies to the help desk",
                      lambda env: not (env.get("INBOUND_EMAIL_SECRET") or env.get("MAILGUN_SIGNING_KEY")
                                       or env.get("POSTMARK_INBOUND_PASSWORD")),
                      {"inbound_email": _ALL, "inbound_mailgun": _ALL, "inbound_postmark": _ALL}, (), ()),
    "einvoice": ("E-invoices (India IRP)", lambda env: not env.get("IRP_API_URL"), {"invoice_einvoice": _ALL}, (),
                 ("einvoice_send",)),
    "edo": ("Electronic documents (Russia EDO)", lambda env: not env.get("EDO_API_URL"), {}, (), ("edo_send",)),
    "partner_api": ("Courier partner API", _env_on("PARTNERS_LIVE"),
                    {"partner_events_api": _ALL, "partner_shipments_api": _ALL, "partner_shipment_api": _ALL}, (), ()),
    "partner_webhooks": ("Webhooks to courier partners", _env_on("PARTNERS_LIVE"), {"admin_partner_webhook": "POST"}, (),
                         ("webhook",)),
    "gtfs_rt": ("Live bus and train delays (GTFS-Realtime)", _env_on("GTFS_RT_LIVE"),
                {"admin_gtfs_poll": "POST", "admin_gtfs_live": "POST"}, (), ()),
    "payroll_live": ("Payroll runs", _env_on("PAYROLL_RULES_CHECKED"), {"admin_payroll": "POST", "admin_payroll_run": "POST"},
                     (), ()),
    "payouts": ("Seller and courier payouts", lambda env: not env.get("RAZORPAYX_KEY_ID"), {"seller_auto_payout": "POST"},
                (), ("payouts",)),
    "demo_couriers": ("Demo couriers that move by themselves", lambda env: True, {}, (), ()),
}
GLOBAL = "all"                                              # the whole site
ALWAYS_OPEN = {"static", "img", "health", "status_page", "login", "logout", "about", "set_language", "set_currency", "set_theme",
               "metrics", "index", "contact"}               # the front page shows the message of the whole site
CACHE_S = 10                                                # every process reads the switches again after 10 s

FLAGS = {   # key: (what it is, default percent)
    "phone_login": ("The 'Sign in with an SMS code' button", 100),
    "kpi_live": ("The live KPI page refreshes itself every 15 seconds", 100),
    "search_learning": ("Learn words of the same meaning from searches that found nothing", 100),
    "offline_photos": ("Courier photos are kept on the phone without network", 100),
    "upi_links": ("Pay by UPI link (upi://pay) on the payment page", 100),
}

PURPOSES = {   # consent purposes: (text, default when the person was never asked)
    "marketing": ("E-mails and SMS about offers, price drops and carts you left", True),     # soft opt-in, can stop
    "personalisation": ("Recommendations based on what you look at and buy", True),
    "analytics": ("Counting visits to make the site better (no advertising networks)", True),
}

RESIDENCY = {   # country: (where the data must first be kept, the law, note)
    "RU": ("Russia", "Federal Law 152-FZ, art. 18 part 5",
           "Personal data of citizens of Russia must first be recorded and kept in databases in Russia."),
    "IN": ("anywhere, except countries the government restricts", "DPDP Act 2023, sec. 16",
           "Transfer is allowed unless the government lists the country."),
    "RW": ("Rwanda, or abroad with the permission of the authority", "Law 058/2021, art. 50",
           "Personal data is kept in Rwanda unless the NCSA allows keeping it abroad."),
    "*": ("anywhere with safeguards", "GDPR chapter V and similar laws", "Contracts with the hosting company."),
}

HELPDESK_FILE_DAYS = 180
PHONE_CODE_MIN = 5
PHONE_CODE_TRIES = 5
TRACE_SLOW_MS = 500
TRACE_MANY_QUERIES = 60
ANOMALY_Z = 3.0

V21_SCHEMA = """
CREATE TABLE IF NOT EXISTS maintenance_state (
    module TEXT PRIMARY KEY, mode TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', messages TEXT NOT NULL DEFAULT '{}',
    changed_by INTEGER, changed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS maintenance_windows (
    id INTEGER PRIMARY KEY AUTOINCREMENT, module TEXT NOT NULL, starts_at TEXT NOT NULL, ends_at TEXT NOT NULL,
    messages TEXT NOT NULL DEFAULT '{}', note TEXT NOT NULL DEFAULT '', created_by INTEGER, created_at TEXT NOT NULL,
    told INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS feature_flags (
    key TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 1, percent INTEGER NOT NULL DEFAULT 100,
    countries TEXT NOT NULL DEFAULT '', offices TEXT NOT NULL DEFAULT '', roles TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '', changed_by INTEGER, changed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, category TEXT NOT NULL, action TEXT NOT NULL,
    actor_id INTEGER, subject TEXT NOT NULL DEFAULT '', details TEXT NOT NULL DEFAULT '{}',
    source TEXT NOT NULL DEFAULT '', source_id INTEGER, prev_hash TEXT NOT NULL, hash TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_audit_source ON audit_events(source, source_id) WHERE source <> '';
CREATE INDEX IF NOT EXISTS idx_audit_at ON audit_events(at);
CREATE TABLE IF NOT EXISTS phone_codes (
    id INTEGER PRIMARY KEY AUTOINCREMENT, mobile TEXT NOT NULL, purpose TEXT NOT NULL, user_id INTEGER,
    code_hash TEXT NOT NULL, tries INTEGER NOT NULL DEFAULT 0, used INTEGER NOT NULL DEFAULT 0,
    expires_at TEXT NOT NULL, created_at TEXT NOT NULL, net TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_phone_codes ON phone_codes(mobile, purpose);
CREATE TABLE IF NOT EXISTS sms_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, what TEXT NOT NULL, status TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT '', at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS traces (
    id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL, at TEXT NOT NULL, method TEXT NOT NULL,
    path TEXT NOT NULL, endpoint TEXT NOT NULL DEFAULT '', status INTEGER NOT NULL, ms REAL NOT NULL,
    queries INTEGER NOT NULL, db_ms REAL NOT NULL, user_id INTEGER, spans TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_traces_at ON traces(at);
CREATE TABLE IF NOT EXISTS anomalies (
    id INTEGER PRIMARY KEY AUTOINCREMENT, metric TEXT NOT NULL, at TEXT NOT NULL, value REAL NOT NULL,
    expected REAL NOT NULL, z REAL NOT NULL, note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS search_learn (
    miss TEXT NOT NULL, hit TEXT NOT NULL, times INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'Suggested',
    last_at TEXT NOT NULL, PRIMARY KEY (miss, hit)
);
CREATE TABLE IF NOT EXISTS embeddings (
    kind TEXT NOT NULL, ref INTEGER NOT NULL, model TEXT NOT NULL, text_hash TEXT NOT NULL, vec TEXT NOT NULL,
    PRIMARY KEY (kind, ref, model)
);
CREATE TABLE IF NOT EXISTS consents (
    user_id INTEGER NOT NULL, purpose TEXT NOT NULL, granted INTEGER NOT NULL, version TEXT NOT NULL,
    at TEXT NOT NULL, PRIMARY KEY (user_id, purpose)
);
CREATE TABLE IF NOT EXISTS consent_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, purpose TEXT NOT NULL, granted INTEGER NOT NULL,
    version TEXT NOT NULL, net TEXT NOT NULL DEFAULT '', at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS doc_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, doc TEXT NOT NULL, payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'Waiting', answer TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
    sent_at TEXT NOT NULL DEFAULT '', UNIQUE (kind, doc)
);
CREATE TABLE IF NOT EXISTS staff_photo_checks (
    staff_id INTEGER PRIMARY KEY, score REAL, verdict TEXT NOT NULL, id_check INTEGER, by_user INTEGER, at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS payout_sends (
    payout_id INTEGER PRIMARY KEY, provider TEXT NOT NULL, ref TEXT NOT NULL DEFAULT '', status TEXT NOT NULL,
    answer TEXT NOT NULL DEFAULT '', at TEXT NOT NULL
);
"""
V21_COLUMNS = {
    "work_rules": [("legal_status", "TEXT NOT NULL DEFAULT 'example'"), ("checked_by", "TEXT NOT NULL DEFAULT ''"),
                   ("checked_at", "TEXT NOT NULL DEFAULT ''"), ("source_url", "TEXT NOT NULL DEFAULT ''")],
    "sellers": [("fund_account_id", "TEXT NOT NULL DEFAULT ''")],
}
V21_TABLES = ["maintenance_state", "maintenance_windows", "feature_flags", "audit_events", "consents", "consent_log",
              "search_learn", "doc_outbox", "staff_photo_checks", "payout_sends", "anomalies", "sms_outbox"]
# not in backups: phone_codes (secrets that expire in minutes), traces (debugging), embeddings (computed again)

# ---------------------------------------------------------------------------------------------- small pure helpers


def production(env):
    """True on the live server: Fly.io sets FLY_APP_NAME; YO_ENV=production works anywhere."""
    return bool(env.get("FLY_APP_NAME")) or str(env.get("YO_ENV", "")).lower() == "production"


def bucket_of(key, user_id):
    """A stable number 0..99 for a person and a flag: the same person is always in or out of a 10 % group."""
    return int(hashlib.sha256(f"{key}:{user_id}".encode()).hexdigest()[:8], 16) % 100


def canonical(row):
    return json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def chain_hash(prev, row):
    return hashlib.sha256((prev + canonical(row)).encode()).hexdigest()


def easter(year):
    """Western Easter Sunday (the anonymous Gregorian algorithm, Meeus/Jones/Butcher)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month = (h + m - 7 * n + 114) // 31
    day = (h + m - 7 * n + 114) % 31 + 1
    return date(year, month, day)


def rwanda_holidays(year):
    """[(day, name, by_moon)] of Rwanda (the law on public holidays). Eid al-Fitr and Eid al-Adha follow the moon:
    the dates here are an estimate and must be confirmed every year. A day off in place of a holiday that falls on a
    Sunday is announced by the government each time, so it is not guessed here."""
    e = easter(year)
    out = [(date(year, 1, 1), "New Year's Day", 0), (date(year, 1, 2), "Day after New Year", 0),
           (date(year, 2, 1), "Heroes' Day", 0), (e - timedelta(days=2), "Good Friday", 0),
           (e + timedelta(days=1), "Easter Monday", 0), (date(year, 4, 7), "Genocide against the Tutsi Memorial Day", 0),
           (date(year, 5, 1), "Labour Day", 0), (date(year, 7, 1), "Independence Day", 0),
           (date(year, 7, 4), "Liberation Day", 0), (date(year, 8, 15), "Assumption Day", 0),
           (date(year, 12, 25), "Christmas Day", 0), (date(year, 12, 26), "Boxing Day", 0)]
    # first Friday of August: Umuganura (harvest) day
    d = date(year, 8, 1)
    while d.weekday() != 4:
        d += timedelta(days=1)
    out.append((d, "Umuganura Day", 0))
    for name, base in (("Eid al-Fitr", _hijri_approx(year, 10, 1)), ("Eid al-Adha", _hijri_approx(year, 12, 10))):
        if base:
            out.append((base, name + " (by the moon, confirm)", 1))
    return sorted(out)


def _hijri_approx(year, month, day):
    """An estimate of a day of the Islamic calendar in a Gregorian year (arithmetic calendar; the real day follows
    the moon and may be one day off)."""
    # Julian day of 1 Muharram 1 AH = 1948439.5; months alternate 30/29 days, 11 leap years in 30
    def jd_of(hy, hm, hd):
        return hd + math.ceil(29.5 * (hm - 1)) + (hy - 1) * 354 + (3 + 11 * hy) // 30 + 1948439 - 1
    for hy in range(year - 580, year - 576):
        jd = jd_of(hy, month, day) + 0.5
        z = int(jd + 0.5)
        a = int((z - 1867216.25) / 36524.25)
        a = z + 1 + a - a // 4
        b = a + 1524
        c = int((b - 122.1) / 365.25)
        d = int(365.25 * c)
        e = int((b - d) / 30.6001)
        dd = b - d - int(30.6001 * e)
        mm = e - 1 if e < 14 else e - 13
        yy = c - 4716 if mm > 2 else c - 4715
        if yy == year:
            return date(yy, mm, dd)
    return None


def upi_link(vpa, name, amount_paise, ref, note):
    """A UPI payment link (NPCI 'UPI Linking Specification'): any UPI app (Google Pay, PhonePe, Paytm, BHIM) opens it
    with the amount filled in. The shop sees the money in its bank statement with the reference `tr`."""
    q = urllib.parse.urlencode({"pa": vpa, "pn": name[:40], "am": f"{amount_paise / 100:.2f}", "cu": "INR",
                                "tr": ref[:35], "tn": note[:60]}, quote_via=urllib.parse.quote)
    return "upi://pay?" + q


def upd_xml(doc):
    """A UPD (универсальный передаточный документ) as XML, laid out like the FNS format 5.03 (main parts only: the
    seller, the buyer, the lines, the totals). It has not been checked against the official XSD; the EDO operator
    checks it before sending."""
    # XML escaping only, no parser.
    from xml.sax.saxutils import escape as e, quoteattr as q  # nosec B406
    lines = "".join(
        f'<СведТов НомСтр={q(str(i))} НаимТов={q(x["name"])} КолТов={q(str(x["qty"]))} ЦенаТов={q(x["price"])} '
        f'СтТовБезНДС={q(x["net"])} НалСт={q(x["rate"])} СтТовУчНал={q(x["gross"])}/>'
        for i, x in enumerate(doc["lines"], 1))
    return ('<?xml version="1.0" encoding="utf-8"?>\n'
            f'<Файл ИдФайл={q(doc["file_id"])} ВерсФорм="5.03" ВерсПрог="Yo Delivery {RELEASE}">'
            f'<Документ КНД="1115131" Функция="СЧФДОП" ДатаИнфПр={q(doc["date"])}>'
            f'<СвСчФакт НомерДок={q(doc["number"])} ДатаДок={q(doc["date"])} КодОКВ="643">'
            f'<СвПрод ИННЮЛ={q(doc["seller_inn"])} НаимОрг={q(doc["seller"])}/>'
            f'<СвПокуп ИННЮЛ={q(doc["buyer_inn"])} НаимОрг={q(doc["buyer"])}/>'
            f'</СвСчФакт><ТаблСчФакт>{lines}<ВсегоОпл СтТовБезНДСВсего={q(doc["net"])} '
            f'СтТовУчНалВсего={q(doc["gross"])}/></ТаблСчФакт>'
            f'<Подписант>{e(doc.get("signer", "Yo Delivery"))}</Подписант></Документ></Файл>')


def mailgun_ok(signing_key, timestamp, token, signature, at=None):
    """Mailgun signs its webhooks: hex HMAC-SHA256(signing key, timestamp + token); old calls (> 5 min) are refused."""
    try:
        if abs((at or time.time()) - int(timestamp)) > 300:
            return False
    except (TypeError, ValueError):
        return False
    want = hmac.new(str(signing_key).encode(), f"{timestamp}{token}".encode(), hashlib.sha256).hexdigest()
    return bool(signing_key) and hmac.compare_digest(want, str(signature or ""))


def basic_ok(header, user, password):
    if not (user and password) or not str(header or "").startswith("Basic "):
        return False
    try:
        got = base64.b64decode(header[6:]).decode()
    except (ValueError, UnicodeDecodeError):
        return False
    return hmac.compare_digest(got, f"{user}:{password}")


def zscore(values, last):
    """How unusual `last` is compared with `values` (mean and standard deviation; at least 1 for small counts)."""
    if len(values) < 6:
        return 0.0, (sum(values) / len(values) if values else 0.0)
    m = sum(values) / len(values)
    sd = math.sqrt(sum((v - m) ** 2 for v in values) / (len(values) - 1))
    return (last - m) / max(sd, 1.0), m


# ------------------------------------------------------------------------------------------------- the mixin
class V21Mixin:
    _maint_cache = None
    _flag_cache = None
    _traffic_cache = None

    def ensure_v21(self):
        with self.db() as conn:
            have = {r["key"] for r in conn.execute("SELECT key FROM feature_flags")}
            for key, (note, pct) in FLAGS.items():
                if key not in have:
                    conn.execute("INSERT INTO feature_flags (key, enabled, percent, note, changed_at) VALUES (?, 1, ?, ?, ?)",
                                 (key, pct, note, now()))
            conn.execute("INSERT INTO settings (key, value) VALUES ('audit_head', '') ON CONFLICT (key) DO NOTHING")
        if production(self.env):          # test-mode parts start in maintenance on the live server
            started = []
            with self.db() as conn:
                have = {r["module"] for r in conn.execute("SELECT module FROM maintenance_state")}
                for key, (name, test, *_rest) in MODULES.items():
                    if key not in have and test(self.env):
                        conn.execute("INSERT INTO maintenance_state (module, mode, reason, changed_by, changed_at) VALUES "
                                     "(?, 'maintenance', ?, NULL, ?) ON CONFLICT (module) DO NOTHING",
                                     (key, "Test mode: switched off for the launch until it is checked", now()))
                        started.append(key)
            for key in started:
                self.audit("switch", "maintenance on (start)", None, key, {"reason": "test mode at launch"})
        try:
            self.ensure_rwanda_holidays(date.today().year)
            self.ensure_rwanda_holidays(date.today().year + 1)
        except Exception:                 # holidays must never stop the start
            logging.getLogger(__name__).debug("Optional operation failed at %s", __name__)

    # ============================================================================ 1. maintenance mode
    def _maint(self):
        c = V21Mixin._maint_cache
        if c and c[0] == id(self) and time.time() - c[1] < CACHE_S:
            return c[2]
        with self.db() as conn:
            state = {r["module"]: dict(r) for r in conn.execute("SELECT * FROM maintenance_state")}
            wins = [dict(r) for r in conn.execute("SELECT * FROM maintenance_windows WHERE ends_at > ? ORDER BY starts_at",
                                                  (now(),))]
        data = {"state": state, "windows": wins}
        V21Mixin._maint_cache = (id(self), time.time(), data)
        return data

    def _maint_forget(self):
        V21Mixin._maint_cache = None

    def modules(self):
        """Every part with its state: [{key, name, test, mode, reason, since, by, window}]."""
        data = self._maint()
        t = now()
        out = []
        for key in [GLOBAL] + list(MODULES):
            name = "The whole site" if key == GLOBAL else MODULES[key][0]
            test = False if key == GLOBAL else MODULES[key][1](self.env)
            st = data["state"].get(key) or {}
            win = next((w for w in data["windows"] if w["module"] == key and w["starts_at"] <= t), None)
            plan = [w for w in data["windows"] if w["module"] == key and w["starts_at"] > t]
            mode = "maintenance" if st.get("mode") == "maintenance" or win else "live"
            out.append({"key": key, "name": name, "test": test, "mode": mode, "manual": st.get("mode") == "maintenance",
                        "reason": st.get("reason", ""), "since": st.get("changed_at", ""), "by": st.get("changed_by"),
                        "window": win, "planned": plan, "messages": json.loads(st.get("messages") or "{}")})
        return out

    def module_down(self, key, lang="en"):
        """None when the part works; else {key, name, message, until} - the whole site counts for every part."""
        for m in self.modules():
            if m["key"] in (GLOBAL, key) and m["mode"] == "maintenance":
                msgs = dict(m["messages"])
                if m["window"]:
                    msgs.update(json.loads(m["window"]["messages"] or "{}"))
                until = m["window"]["ends_at"][:16] if m["window"] else ""
                text = msgs.get(lang) or msgs.get("en")
                if not text:
                    base = ("The site is closed for a short maintenance. Please come back soon." if m["key"] == GLOBAL else
                            "{0} cannot be used right now because of maintenance. Please try again later.")
                    text = i18n.translate_text(base, lang).replace("{0}", i18n.translate_text(m["name"], lang))
                if until:
                    text += " " + i18n.translate_text("We expect it back at {0}.", lang).replace("{0}", until)
                return {"key": m["key"], "name": m["name"], "message": text, "until": until}
        return None

    def set_module(self, actor_id, key, mode, reason="", messages=None):
        if key != GLOBAL and key not in MODULES:
            raise ShopError("Unknown part of the system.")
        if mode not in ("live", "maintenance"):
            raise ShopError("Choose live or maintenance.")
        reason = " ".join(str(reason or "").split())[:200]
        msgs = {k: " ".join(str(v).split())[:300] for k, v in (messages or {}).items() if k in world.LANGUAGES and str(v).strip()}
        if mode == "live" and key in MODULES and MODULES[key][1](self.env) and production(self.env) and not reason:
            raise ShopError("This part still works in test mode. Write why it may go live (keys set, checked by ...).")
        with self.db() as conn:
            conn.execute("INSERT INTO maintenance_state (module, mode, reason, messages, changed_by, changed_at) VALUES "
                         "(?, ?, ?, ?, ?, ?) ON CONFLICT (module) DO UPDATE SET mode = excluded.mode, reason = excluded.reason, "
                         "messages = excluded.messages, changed_by = excluded.changed_by, changed_at = excluded.changed_at",
                         (key, mode, reason, json.dumps(msgs, ensure_ascii=False), actor_id, now()))
            name = "The whole site" if key == GLOBAL else MODULES[key][0]
            for (uid,) in conn.execute("SELECT id FROM users WHERE is_admin = 1 AND id != ?", (actor_id or 0,)).fetchall():
                self.notify(conn, uid, ("Maintenance: {0} was switched off" if mode == "maintenance" else
                                        "Maintenance over: {0} works again").replace("{0}", name),
                            reason or "See the maintenance page.", url="/admin/maintenance")
        self.log(actor_id, "Maintenance", f"{key}: {mode}" + (f" ({reason})" if reason else ""))
        self.audit("switch", f"maintenance {mode}", actor_id, key, {"reason": reason})
        self._maint_forget()

    def plan_window(self, actor_id, key, starts, ends, note="", messages=None):
        if key != GLOBAL and key not in MODULES:
            raise ShopError("Unknown part of the system.")
        try:
            a = datetime.strptime(str(starts).replace("T", " ")[:16], "%Y-%m-%d %H:%M")
            b = datetime.strptime(str(ends).replace("T", " ")[:16], "%Y-%m-%d %H:%M")
        except ValueError:
            raise ShopError("Write the start and the end as YYYY-MM-DD HH:MM.")
        if b <= a or b <= datetime.now():
            raise ShopError("The end must be after the start and in the future.")
        if b - a > timedelta(days=7):
            raise ShopError("A planned window can be at most 7 days.")
        msgs = {k: str(v).strip()[:300] for k, v in (messages or {}).items() if k in world.LANGUAGES and str(v).strip()}
        with self.db() as conn:
            wid = conn.execute("INSERT INTO maintenance_windows (module, starts_at, ends_at, messages, note, created_by, "
                               "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                               (key, a.strftime("%Y-%m-%d %H:%M:%S"), b.strftime("%Y-%m-%d %H:%M:%S"),
                                json.dumps(msgs, ensure_ascii=False), str(note)[:200], actor_id, now())).lastrowid
        self.log(actor_id, "Maintenance", f"window for {key}: {a:%Y-%m-%d %H:%M} - {b:%H:%M}")
        self.audit("switch", "maintenance planned", actor_id, key, {"from": str(a), "to": str(b)})
        self._maint_forget()
        return wid

    def cancel_window(self, actor_id, window_id):
        with self.db() as conn:
            if not conn.execute("DELETE FROM maintenance_windows WHERE id = ?", (int(window_id),)).rowcount:
                raise ShopError("This window does not exist.")
        self.audit("switch", "maintenance window cancelled", actor_id, str(window_id), {})
        self._maint_forget()

    def planned_windows(self, days=7):
        till = (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        out = []
        for w in self._maint()["windows"]:
            if w["starts_at"] <= till:
                name = "The whole site" if w["module"] == GLOBAL else MODULES.get(w["module"], ("?",))[0]
                out.append(dict(w, name=name, active=w["starts_at"] <= now()))
        return out

    def blocked_for(self, endpoint, method, lang="en"):
        """The maintenance message for a request, or None. Work that already started may finish."""
        if not endpoint:
            return None
        for key, (_name, _test, block, finish, _jobs) in MODULES.items():
            m = block.get(endpoint)
            if m and (m == _ALL or method == m):
                return self.module_down(key, lang)
        if endpoint in ALWAYS_OPEN or any(endpoint in f for (_n, _t, _b, f, _j) in MODULES.values()):
            return None
        site = self.module_down(GLOBAL, lang)
        return site if site and site["key"] == GLOBAL else None

    def paused_jobs(self):
        kinds = set()
        for m in self.modules():
            if m["mode"] == "maintenance":
                if m["key"] == GLOBAL:
                    kinds |= {k for (_n, _t, _b, _f, jobs) in MODULES.values() for k in jobs}
                else:
                    kinds |= set(MODULES[m["key"]][4])
        return kinds

    def _claim_jobs(self, limit):
        """Version 2.1: a job of a part in maintenance waits (it is put back for 5 minutes, without using a try)."""
        won = super()._claim_jobs(limit)
        paused = self.paused_jobs()
        if not paused:
            return won
        later = (datetime.now() + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
        keep = []
        for j in won:
            if j["kind"] in paused:
                with self.db() as conn:
                    conn.execute("UPDATE jobs SET status = 'waiting', locked_by = '', run_at = ?, attempts = attempts - 1, "
                                 "last_error = 'paused: maintenance' WHERE id = ?", (later, j["id"]))
            else:
                keep.append(j)
        return keep

    def module_live(self, key):
        return self.module_down(key) is None

    # ---- the demo couriers move by themselves only while their part is live
    @property
    def courier_demo_mode(self):
        return super().courier_demo_mode and self.module_live("demo_couriers")

    release_version = RELEASE

    def system_status(self):
        parts = super().system_status()
        for p in parts:
            if p["part"] == "Release":
                p["note"] = f"Version {RELEASE}"
        down = [m for m in self.modules() if m["mode"] == "maintenance"]
        parts.insert(1, {"part": "Maintenance", "ok": not any(m["key"] == GLOBAL for m in down),
                         "state": "maintenance" if down else "",
                         "note": (", ".join(m["name"] for m in down) if down else "Every part works")})
        return parts

    # ============================================================================ 2. feature flags
    def flags(self):
        c = V21Mixin._flag_cache
        if c and c[0] == id(self) and time.time() - c[1] < CACHE_S:
            return c[2]
        with self.db() as conn:
            rows = {r["key"]: dict(r) for r in conn.execute("SELECT * FROM feature_flags ORDER BY key")}
        V21Mixin._flag_cache = (id(self), time.time(), rows)
        return rows

    def flag_on(self, key, user_id=None, country="", office_id=None, role=""):
        f = self.flags().get(key)
        if f is None or not f["enabled"]:
            return False
        for field, value in (("countries", country), ("offices", str(office_id or "")), ("roles", role)):
            allowed = [x.strip() for x in f[field].split(",") if x.strip()]
            if allowed and str(value or "") not in allowed:
                return False
        if f["percent"] >= 100:
            return True
        if not user_id:
            return False                    # guests see a new part only when it is on for everybody
        return bucket_of(key, user_id) < f["percent"]

    def save_flag(self, actor_id, key, enabled, percent, countries="", offices="", roles="", note=""):
        if not re.fullmatch(r"[a-z0-9_]{2,40}", str(key or "")):
            raise ShopError("A flag name has 2-40 small letters, digits or _.")
        try:
            percent = int(percent)
        except (TypeError, ValueError):
            raise ShopError("The percent is a number from 0 to 100.")
        if not 0 <= percent <= 100:
            raise ShopError("The percent is a number from 0 to 100.")
        clean = lambda s: ",".join(x.strip().upper() if len(x.strip()) == 2 else x.strip()                  # noqa: E731
                                   for x in str(s or "").split(",") if x.strip())[:200]
        with self.db() as conn:
            conn.execute("INSERT INTO feature_flags (key, enabled, percent, countries, offices, roles, note, changed_by, "
                         "changed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (key) DO UPDATE SET "
                         "enabled = excluded.enabled, percent = excluded.percent, countries = excluded.countries, "
                         "offices = excluded.offices, roles = excluded.roles, note = excluded.note, "
                         "changed_by = excluded.changed_by, changed_at = excluded.changed_at",
                         (key, 1 if enabled else 0, percent, clean(countries), clean(offices),
                          ",".join(x.strip() for x in str(roles or "").split(",") if x.strip())[:200],
                          str(note or FLAGS.get(key, ("",))[0])[:200], actor_id, now()))
        V21Mixin._flag_cache = None
        self.audit("switch", "feature flag", actor_id, key, {"enabled": bool(enabled), "percent": percent})

    # ============================================================================ 3. audit trail with a hash chain
    AUDIT_SOURCES = (   # table, category, action, actor column, subject, fields
        ("wallet_txns", "money", "wallet", "user_id", "user {user_id}", ("amount", "kind", "ref", "balance")),
        ("payments", "money", "card payment", None, "order {order_number}", ("gateway", "amount", "currency", "status")),
        ("payouts", "money", "payout", None, "seller {seller_id}", ("amount", "note", "paid_by")),
        ("mobile_payments", "money", "mobile money", None, "{ref}", ("provider", "amount", "status")),
        ("staff_log", "access", "staff", "actor_id", "staff {staff_id}", ("action", "details")),
        ("site_page_versions", "content", "page saved", "saved_by", "page {page_id}", ("title",)),
        ("partner_events", "partner", "partner event", None, "parcel {number}", ("partner_id", "kind", "result")),
    )

    def _audit_head(self, conn):
        """Lock the head of the chain (a row lock on PostgreSQL, the write lock on SQLite) and return its hash."""
        conn.execute("UPDATE settings SET value = value WHERE key = 'audit_head'")
        r = conn.execute("SELECT hash FROM audit_events ORDER BY id DESC LIMIT 1").fetchone()
        return r["hash"] if r else ""

    def _audit_add(self, conn, prev, at, category, action, actor_id, subject, details, source="", source_id=None):
        row = {"at": at, "category": category, "action": action, "actor_id": actor_id, "subject": subject,
               "details": details, "source": source, "source_id": source_id}
        h = chain_hash(prev, row)
        conn.execute("INSERT INTO audit_events (at, category, action, actor_id, subject, details, source, source_id, "
                     "prev_hash, hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (at, category, action, actor_id, subject, canonical(details), source, source_id, prev, h))
        return h

    def audit(self, category, action, actor_id, subject, details=None):
        """Write one event at the end of the chain."""
        try:
            with self.db() as conn:
                prev = self._audit_head(conn)
                self._audit_add(conn, prev, now(), category, action, actor_id, str(subject)[:120], details or {})
        except Exception:                               # the audit trail must never stop the work itself
            logging.getLogger(__name__).debug("Optional operation failed at %s", __name__)

    def collect_audit(self, limit=500):
        """Copy the new rows of the money, access, content and partner tables into the chain (every minute)."""
        added = 0
        with self.db() as conn:
            prev = self._audit_head(conn)
            last = {r["source"]: r["m"] for r in conn.execute(
                "SELECT source, MAX(source_id) AS m FROM audit_events WHERE source <> '' GROUP BY source")}
            for table, cat, action, actor, subject, fields in self.AUDIT_SOURCES:
                try:
                    # Fixed audit table list or generated user ID placeholders.
                    rows = [dict(r) for r in conn.execute(f"SELECT * FROM {table} WHERE id > ? ORDER BY id LIMIT ?",  # nosec B608
                                                          (last.get(table) or 0, limit))]
                except Exception:
                    logging.getLogger(__name__).debug("Optional operation failed at %s", __name__)
                    continue
                for r in rows:
                    if table == "staff_log" and not re.search(r"abilit|role|manager|admin|access|password|2fa",
                                                              f"{r.get('action', '')} {r.get('details', '')}", re.I):
                        continue
                    at = str(r.get("created_at") or r.get("at") or r.get("saved_at") or r.get("received_at") or now())[:19]
                    prev = self._audit_add(conn, prev, at, cat, action, r.get(actor) if actor else None,
                                           subject.format(**{k: r.get(k, "") for k in re.findall(r"{(\w+)}", subject)}),
                                           {k: r.get(k) for k in fields}, table, r["id"])
                    added += 1
        return added

    def verify_audit(self):
        """{ok, rows, broken_at}: every row's hash must follow from the one before it."""
        prev, n = "", 0
        with self.db() as conn:
            for r in conn.execute("SELECT * FROM audit_events ORDER BY id"):
                row = {"at": r["at"], "category": r["category"], "action": r["action"], "actor_id": r["actor_id"],
                       "subject": r["subject"], "details": json.loads(r["details"] or "{}"), "source": r["source"],
                       "source_id": r["source_id"]}
                if r["prev_hash"] != prev or chain_hash(prev, row) != r["hash"]:
                    return {"ok": False, "rows": n, "broken_at": r["id"]}
                prev, n = r["hash"], n + 1
        return {"ok": True, "rows": n, "broken_at": None}

    def audit_rows(self, category="", q="", since="", until="", limit=300):
        sql, args = "SELECT * FROM audit_events WHERE 1 = 1", []
        if category:
            sql += " AND category = ?"
            args.append(category)
        if q:
            sql += " AND (subject LIKE ? OR action LIKE ? OR details LIKE ?)"
            args += [f"%{q}%"] * 3
        if since:
            sql += " AND at >= ?"
            args.append(since[:10])
        if until:
            sql += " AND at < ?"
            args.append((datetime.strptime(until[:10], "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d"))
        with self.db() as conn:
            return [dict(r) for r in conn.execute(sql + " ORDER BY id DESC LIMIT ?", args + [int(limit)])]

    def audit_csv(self, **filters):
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["id", "at", "category", "action", "actor_id", "subject", "details", "source", "source_id", "hash"])
        for r in self.audit_rows(limit=100_000, **filters):
            w.writerow([r["id"], r["at"], r["category"], r["action"], r["actor_id"] or "", r["subject"], r["details"],
                        r["source"], r["source_id"] or "", r["hash"]])
        return out.getvalue()

    # ============================================================================ 4. traces and metrics
    def save_trace(self, request_id, method, path, endpoint, status, ms, queries, user_id=None, sample=False):
        db_ms = round(sum(q[1] for q in queries), 1)
        if not (sample or ms >= TRACE_SLOW_MS or len(queries) >= TRACE_MANY_QUERIES or status >= 500):
            return False
        spans = sorted(queries, key=lambda q: -q[1])[:40]
        try:
            with self.db() as conn:
                conn.execute("INSERT INTO traces (request_id, at, method, path, endpoint, status, ms, queries, db_ms, user_id, "
                             "spans) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                             (request_id, now(), method, path[:200], endpoint or "", status, round(ms, 1), len(queries),
                              db_ms, user_id, json.dumps(spans)))
                if secrets.randbelow(50) == 0:
                    conn.execute("DELETE FROM traces WHERE at < ?", ((datetime.now() - timedelta(days=3)).strftime("%Y-%m-%d"),))
        except Exception:
            return False
        return True

    def traces(self, limit=50):
        with self.db() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM traces ORDER BY id DESC LIMIT ?", (limit,))]
        for r in rows:
            r["spans"] = json.loads(r["spans"] or "[]")
        return rows

    def metrics_text(self, process=None):
        """The numbers in the Prometheus text format (process: the counters of this server process)."""
        lines = []

        def put(name, help_, kind, values):
            lines.append(f"# HELP {name} {help_}")
            lines.append(f"# TYPE {name} {kind}")
            for labels, v in values:
                lab = ",".join(f'{k}="{str(x).replace(chr(34), "")}"' for k, x in labels.items())
                lines.append(f"{name}{{{lab}}} {v}" if lab else f"{name} {v}")
        day = date.today().isoformat()
        with self.db() as conn:
            rq = conn.execute("SELECT COALESCE(SUM(requests), 0), COALESCE(SUM(errors), 0), COALESCE(SUM(total_ms), 0) "
                              "FROM request_stats WHERE minute >= ?", (day,)).fetchone()
            jobs = conn.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status").fetchall()
            pays = conn.execute("SELECT status, COUNT(*) FROM payments WHERE created_at >= ? GROUP BY status", (day,)).fetchall()
            transit = conn.execute("SELECT COUNT(*) FROM shipments WHERE status NOT IN ('Delivered', 'Cancelled', "
                                   "'Returned', 'Booked')").fetchone()[0]
            holds = conn.execute("SELECT COUNT(*) FROM ticket_bookings WHERE status = 'Held'").fetchone()[0]
            support = conn.execute("SELECT COUNT(*) FROM support_tickets WHERE status NOT IN ('Closed', 'Solved')").fetchone()[0]
            hooks = conn.execute("SELECT COUNT(*) FROM webhook_deliveries WHERE status = 'Failed'").fetchone()[0]
        put("yo_requests_today_total", "Requests since midnight (all servers)", "counter", [({}, rq[0])])
        put("yo_request_errors_today_total", "Answers 5xx since midnight", "counter", [({}, rq[1])])
        put("yo_request_avg_ms", "Average time of a request today", "gauge", [({}, round(rq[2] / rq[0], 1) if rq[0] else 0)])
        put("yo_jobs", "Background jobs by status", "gauge", [({"status": s}, n) for s, n in jobs])
        put("yo_payments_today", "Card payments since midnight by status", "gauge", [({"status": s}, n) for s, n in pays])
        put("yo_parcels_in_transit", "Parcels on the way", "gauge", [({}, transit)])
        put("yo_ticket_holds", "Seats held and not paid yet", "gauge", [({}, holds)])
        put("yo_support_open", "Open help-desk questions", "gauge", [({}, support)])
        put("yo_webhook_failures", "Webhooks to partners that failed", "gauge", [({}, hooks)])
        put("yo_maintenance", "1 = the part is in maintenance", "gauge",
            [({"part": m["key"]}, int(m["mode"] == "maintenance")) for m in self.modules()])
        if process:
            put("yo_process_requests_total", "Requests of this process by status class", "counter",
                [({"code": k}, v) for k, v in sorted(process["codes"].items())])
            cum = 0
            buckets = []
            for le in process.get("buckets") or sorted(process["hist"]):
                cum += process["hist"].get(le, 0)
                buckets.append(({"le": "+Inf" if le == float("inf") else f"{le:g}"}, cum))
            put("yo_process_request_seconds_bucket", "Request time of this process", "histogram", buckets)
        return "\n".join(lines) + "\n"

    # ============================================================================ 5. anomaly alerts
    def anomaly_series(self, hours=24):
        """{metric: [values of 10-minute buckets, oldest first]} for the last day."""
        start = datetime.now() - timedelta(hours=hours)
        n = hours * 6

        def slot(ts):
            try:
                t = datetime.strptime(str(ts)[:16], "%Y-%m-%d %H:%M")
            except ValueError:
                return None
            k = int((t - start).total_seconds() // 600)
            return k if 0 <= k < n else None
        out = {m: [0.0] * n for m in ("errors", "slow_ms", "payments_failed", "webhooks_failed", "logins_failed")}
        s0 = start.strftime("%Y-%m-%d %H:%M")
        with self.db() as conn:
            for r in conn.execute("SELECT minute, errors, requests, total_ms FROM request_stats WHERE minute >= ?", (s0,)):
                k = slot(r["minute"])
                if k is not None:
                    out["errors"][k] += r["errors"]
                    out["slow_ms"][k] = max(out["slow_ms"][k], (r["total_ms"] / r["requests"]) if r["requests"] else 0)
            for name, sql in (("payments_failed", "SELECT created_at AS t FROM payments WHERE status = 'Failed' AND created_at >= ?"),
                              ("webhooks_failed", "SELECT created_at AS t FROM webhook_deliveries WHERE status = 'Failed' "
                                                  "AND created_at >= ?"),
                              ("logins_failed", "SELECT at AS t FROM login_failures WHERE at >= ?")):
                try:
                    for r in conn.execute(sql, (s0,)):
                        k = slot(r["t"])
                        if k is not None:
                            out[name][k] += 1
                except Exception:
                    logging.getLogger(__name__).debug("Optional operation failed at %s", __name__)
        return out

    def check_anomalies(self):
        """Compare the last finished 10 minutes with the 23 hours before (z-score >= 3 and a real number)."""
        found = []
        for metric, values in self.anomaly_series().items():
            if len(values) < 8:
                continue
            last, before = values[-2], values[:-2]
            z, mean = zscore(before, last)
            if z >= ANOMALY_Z and last >= max(3, mean * 2):
                found.append((metric, last, mean, z))
        hour = datetime.now().strftime("%Y-%m-%d %H")
        for metric, last, mean, z in found:
            with self.db() as conn:
                if conn.execute("SELECT 1 FROM anomalies WHERE metric = ? AND at >= ?", (metric, hour)).fetchone():
                    continue
                conn.execute("INSERT INTO anomalies (metric, at, value, expected, z) VALUES (?, ?, ?, ?, ?)",
                             (metric, now(), last, round(mean, 2), round(z, 1)))
                text = f"Unusual {metric.replace('_', ' ')}: {last:g} in 10 minutes (usually {mean:.1f})"
                for (uid,) in conn.execute("SELECT id FROM users WHERE is_admin = 1").fetchall():
                    self.notify(conn, uid, "Alert: {0}".replace("{0}", text), "Open the monitoring page for details.",
                                url="/admin/monitor/traces")
            self.send_alert_hook(text)
        return [m for m, *_ in found]

    def send_alert_hook(self, text):
        """ALERT_WEBHOOK_URL: a Slack-, Mattermost- or Teams-compatible incoming webhook ({"text": ...})."""
        url = str(self.env.get("ALERT_WEBHOOK_URL") or "")
        if not url.startswith("https://"):
            return False
        req = urllib.request.Request(url, data=json.dumps({"text": f"Yo Delivery: {text}"}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with (self.http or urllib.request.urlopen)(req, timeout=8) as r:
                r.read()
            return True
        except Exception:
            return False

    def anomaly_list(self, limit=30):
        with self.db() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM anomalies ORDER BY id DESC LIMIT ?", (limit,))]

    def check_alerts(self):
        opened = super().check_alerts()
        try:
            opened += self.check_anomalies()
        except Exception:
            logging.getLogger(__name__).debug("Optional operation failed at %s", __name__)
        return opened

    # ============================================================================ 6. live KPIs, by ability
    def read_db(self):
        """A connection for heavy reports: DATABASE_READ_URL (a read replica) when it is set, else the main one."""
        url = str(self.env.get("DATABASE_READ_URL") or "")
        if url:
            if getattr(self, "_read_database", None) is None or self._read_database.target != url:
                from db import Database
                self._read_database = Database(url, self.database._driver)
            return self._read_database.connect()
        return self.db()

    def kpis(self, user_id):
        admin = bool((self.get_user(user_id) or {}).get("is_admin"))
        can = lambda a: admin or self.can(user_id, a)                                                       # noqa: E731
        day = date.today().isoformat()
        out = {"at": now()[11:16], "cards": []}
        with self.read_db() as conn:
            q = lambda sql, *a: conn.execute(sql, a).fetchone()[0] or 0                                     # noqa: E731
            if can("orders.view"):
                out["cards"].append(("Orders today", q("SELECT COUNT(*) FROM orders WHERE placed_at >= ?", day), ""))
            if can("yopay.view") or can("payments.manage"):
                out["cards"].append(("Sales today", q("SELECT COALESCE(SUM(total), 0) FROM orders WHERE placed_at >= ? "
                                                      "AND cancelled_at = ''", day), "money"))
                out["cards"].append(("Yo Pay volume today", q("SELECT COALESCE(SUM(ABS(amount)), 0) FROM wallet_txns "
                                                              "WHERE created_at >= ?", day), "money"))
            if can("shipments.view"):
                out["cards"].append(("Parcels on the way", q("SELECT COUNT(*) FROM shipments WHERE status NOT IN "
                                                             "('Delivered', 'Cancelled', 'Returned', 'Booked')"), ""))
                out["cards"].append(("Parcels delivered today", q("SELECT COUNT(*) FROM shipments WHERE status = 'Delivered' "
                                                                  "AND delivered_at >= ?", day), ""))
            if can("couriers.manage"):
                busy = q("SELECT COUNT(DISTINCT courier_id) FROM shipments WHERE courier_id IS NOT NULL AND status IN "
                         "('Assigned', 'Picked up', 'Out for delivery')")
                active = q("SELECT COUNT(*) FROM couriers WHERE status = 'Active'")
                out["cards"].append(("Couriers busy", f"{busy} / {active}", ""))
            if can("tickets.view"):
                seats = q("SELECT COUNT(*) FROM ticket_seats s JOIN ticket_trips t ON t.id = s.trip_id WHERE t.depart_utc >= ?",
                          day)
                taken = q("SELECT COUNT(*) FROM ticket_passengers p JOIN ticket_bookings b ON b.id = p.booking_id JOIN "
                          "ticket_trips t ON t.id = b.trip_id WHERE t.depart_utc >= ? AND b.status IN ('Confirmed', 'Held')",
                          day)
                out["cards"].append(("Seats sold (coming trips)", f"{round(100 * taken / seats) if seats else 0} %", ""))
            if can("support.manage"):
                out["cards"].append(("Open questions", q("SELECT COUNT(*) FROM support_tickets WHERE status NOT IN "
                                                         "('Closed', 'Solved')"), ""))
                waits = [r[0] for r in conn.execute(
                    "SELECT MIN(m.at) FROM support_messages m JOIN support_tickets t ON t.id = m.ticket_id WHERE "
                    "m.from_staff = 1 AND t.created_at >= ? GROUP BY t.id",
                    ((datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d"),)).fetchall()]
                out["cards"].append(("Answered questions (7 days)", len(waits), ""))
        out["cards"] = [{"name": n, "value": val, "text": world.format_money(val, "INR") if kind == "money" else str(val)}
                        for n, val, kind in out["cards"]]
        return out

    def staffing_gaps(self, user_id, office_id, days=14):
        """The forecast of the hub (parcels -> workers) next to the planned shifts of each day."""
        fc = self.hub_forecast(user_id, office_id, h=days)
        with self.db() as conn:
            planned = {r["day"]: r["n"] for r in conn.execute(
                "SELECT day, COUNT(*) AS n FROM staff_rota WHERE office_id = ? AND day >= ? GROUP BY day",
                (office_id, date.today().isoformat()))}
        rows = []
        for r in fc.get("forecast", []):
            need = r.get("workers") or 0
            have = planned.get(r["day"], 0)
            rows.append({"day": r["day"], "parcels": r.get("parcels", 0), "need": need, "planned": have,
                         "gap": max(0, need - have), "holiday": r.get("holiday", "")})
        return rows

    # ============================================================================ 7. analytics database
    def copy_warehouse(self):
        """Copy fact_daily to ANALYTICS_DATABASE_URL (SQLite path or PostgreSQL URL); returns the number of rows."""
        url = str(self.env.get("ANALYTICS_DATABASE_URL") or "")
        if not url:
            return 0
        from db import Database
        target = Database(url, self.database._driver if url.startswith("postgres") else None)
        with self.db() as conn:
            rows = [tuple(r) for r in conn.execute("SELECT day, country, place, metric, value FROM fact_daily")]
        with target.connect() as t:
            t.execute("CREATE TABLE IF NOT EXISTS fact_daily (day TEXT NOT NULL, country TEXT NOT NULL, place TEXT NOT NULL, "
                      "metric TEXT NOT NULL, value REAL NOT NULL, copied_at TEXT NOT NULL, "
                      "PRIMARY KEY (day, country, place, metric))")
            stamp = now()
            for r in rows:
                t.execute("INSERT INTO fact_daily (day, country, place, metric, value, copied_at) VALUES (?, ?, ?, ?, ?, ?) "
                          "ON CONFLICT (day, country, place, metric) DO UPDATE SET value = excluded.value, "
                          "copied_at = excluded.copied_at", r + (stamp,))
            return t.execute("SELECT COUNT(*) FROM fact_daily").fetchone()[0]

    # ============================================================================ 8. sign-in with an SMS code
    def _code_hash(self, mobile, code):
        return hmac.new(self.secret_key().encode(), f"{mobile}:{code}".encode(), hashlib.sha256).hexdigest()

    def send_phone_code(self, country, mobile, purpose, ip=""):
        """Send a 6-digit code (5 minutes, 5 tries). Returns {sent, test_code}: in test mode (no SMS provider, or a demo
        account) nothing is sent and the page shows the code itself. An unknown number gets the same answer."""
        import world
        from store import is_example_email
        if purpose not in ("login", "recover"):
            raise ShopError("Unknown purpose.")
        m = world.clean_mobile(country, mobile)
        if not m:
            raise ShopError("Please write a valid mobile number.")
        from v10 import network_of
        if not self.rate_ok("sms_code", m) or not self.rate_ok("sms_code", ip or "?"):
            raise ShopError("Too many codes were asked. Please wait 15 minutes.")
        with self.db() as conn:
            u = conn.execute("SELECT id, email, blocked FROM users WHERE mobile = ?", (m,)).fetchone()
        code = f"{secrets.randbelow(1_000_000):06d}"
        expires = (datetime.now() + timedelta(minutes=PHONE_CODE_MIN)).strftime("%Y-%m-%d %H:%M:%S")
        code_hash = self._code_hash(m, code)
        with self.db() as conn:
            conn.execute("UPDATE phone_codes SET used = 1 WHERE mobile = ? AND purpose = ? AND used = 0", (m, purpose))
            conn.execute("INSERT INTO phone_codes (mobile, purpose, user_id, code_hash, expires_at, created_at, net) VALUES "
                         "(?, ?, ?, ?, ?, ?, ?)", (m, purpose, u["id"] if u else None, code_hash, expires,
                                                   now(), network_of(ip) or ""))
        if u is None or u["blocked"]:
            return {"sent": False, "test_code": None, "mobile": m}
        text = f"Yo Delivery: {code} is your code. It works for {PHONE_CODE_MIN} minutes. Never tell it to anybody."
        test = MODULES["sms_login"][1](self.env) or is_example_email(u["email"]) or self.notifier is None
        status, provider = "Shown on the page (test mode)", "test"
        if not test:
            try:
                self.notifier.send_sms(m, text)
                status, provider = "Sent", "twilio"
            except Exception as e:
                status = f"Failed: {str(e)[:80]}"
        with self.db() as conn:
            conn.execute("INSERT INTO sms_outbox (user_id, what, status, provider, at) VALUES (?, ?, ?, ?, ?)",
                         (u["id"], f"{purpose} code", status, provider, now()))
        return {"sent": status == "Sent", "test_code": code if test else None, "mobile": m}

    def check_phone_code(self, mobile, code, purpose):
        """The user id when the code is right; every wrong try counts, after 5 the code is dead."""
        code = re.sub(r"\D", "", str(code or ""))
        want = self._code_hash(mobile, code)
        with self.db() as conn:
            r = conn.execute("SELECT * FROM phone_codes WHERE mobile = ? AND purpose = ? AND used = 0 ORDER BY id DESC LIMIT 1",
                             (mobile, purpose)).fetchone()
            if r is None or r["expires_at"] < now() or r["tries"] >= PHONE_CODE_TRIES:
                raise ShopError("This code is not valid any more. Ask for a new one.")
            wrong = not hmac.compare_digest(r["code_hash"], want) or not r["user_id"]
            if wrong:                                                       # counted (and saved) before the error
                conn.execute("UPDATE phone_codes SET tries = tries + 1 WHERE id = ?", (r["id"],))
            elif not conn.execute("UPDATE phone_codes SET used = 1 WHERE id = ? AND used = 0", (r["id"],)).rowcount:
                raise ShopError("This code was already used.")
        if wrong:
            left = PHONE_CODE_TRIES - r["tries"] - 1
            raise ShopError(f"The code is wrong. {left} tries left." if left > 0 else "The code is wrong. Ask for a new one.")
        self.log(r["user_id"], "Login", f"SMS code ({purpose})")
        return r["user_id"]

    def reset_token_for(self, user_id):
        """A one-time token for the reset page (after a right SMS code); same table as the e-mail link."""
        token = secrets.token_urlsafe(32)
        expires = (datetime.now() + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")
        with self.db() as conn:
            conn.execute("DELETE FROM password_resets WHERE user_id = ?", (user_id,))
            conn.execute("INSERT INTO password_resets (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                         (hashlib.sha256(token.encode()).hexdigest(), user_id, expires))
        return token

    def sms_outbox(self, limit=50):
        with self.db() as conn:
            return [dict(r) for r in conn.execute("SELECT o.*, u.name FROM sms_outbox o LEFT JOIN users u ON u.id = o.user_id "
                                                  "ORDER BY o.id DESC LIMIT ?", (limit,))]

    # ============================================================================ 9. e-mail providers and file keeping
    def mailgun_inbound(self, form, files=None):
        if not mailgun_ok(self.env.get("MAILGUN_SIGNING_KEY"), form.get("timestamp"), form.get("token"), form.get("signature")):
            raise PermissionError("bad signature")
        text = form.get("stripped-text") or form.get("body-plain") or ""
        result, number = self.inbound_email(form.get("Message-Id") or form.get("message-headers", "")[:80],
                                            form.get("sender") or form.get("from"), form.get("subject"), text)
        return result, number, self._inbound_files(result, number, form.get("sender") or form.get("from"), files or [])

    def postmark_inbound(self, auth_header, payload):
        if not basic_ok(auth_header, self.env.get("POSTMARK_INBOUND_USER", "postmark"),
                        self.env.get("POSTMARK_INBOUND_PASSWORD")):
            raise PermissionError("bad password")
        text = payload.get("StrippedTextReply") or payload.get("TextBody") or ""
        sender = payload.get("From") or (payload.get("FromFull") or {}).get("Email")
        result, number = self.inbound_email(payload.get("MessageID"), sender, payload.get("Subject"), text)
        files = []
        for a in (payload.get("Attachments") or [])[:5]:
            try:
                files.append((a.get("Name") or "file", a.get("ContentType") or "", base64.b64decode(a.get("Content") or "")))
            except ValueError:
                continue
        return result, number, self._inbound_files(result, number, sender, files)

    def _inbound_files(self, result, number, sender, files):
        """Files of an e-mail go to the question like files from the page (after the safety check)."""
        if result not in ("replied", "opened") or not files:
            return 0
        import filescan
        with self.db() as conn:
            u = conn.execute("SELECT id FROM users WHERE LOWER(email) = ?", (re.sub(r".*<|>.*", "", str(sender)).lower(),)).fetchone()
        if not u:
            return 0
        added = 0
        for name, mime, blob in files[:5]:
            res = filescan.scan_upload(blob, name, self.env)
            with self.db() as conn:
                conn.execute("INSERT INTO file_scans (what, name, size, ok, reason, engine, by_user, at) VALUES "
                             "('e-mail to help desk', ?, ?, ?, ?, ?, ?, ?)",
                             (name[:80], len(blob), 1 if res["ok"] else 0, res["reason"][:160], res["engine"], u["id"], now()))
            if not res["ok"]:
                continue
            try:
                self.add_support_file(u["id"], number, name, mime or filescan.sniff(blob, name) or "", blob)
                added += 1
            except (ShopError, TypeError):
                continue
        return added

    def purge_helpdesk_files(self, days=HELPDESK_FILE_DAYS):
        """Help-desk files of questions closed more than `days` days ago are deleted (the privacy register says so)."""
        cut = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        with self.db() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT f.id, f.media FROM support_files f JOIN support_tickets t ON t.id = f.ticket_id "
                "WHERE t.status IN ('Closed', 'Solved') AND t.updated_at < ?", (cut,))]
            for r in rows:
                conn.execute("DELETE FROM support_files WHERE id = ?", (r["id"],))
                try:
                    conn.execute("DELETE FROM media WHERE name = ?", (r["media"],))
                except Exception:
                    logging.getLogger(__name__).debug("Optional operation failed at %s", __name__)
        return len(rows)

    # ============================================================================ 10. money: live switch, UPI, payouts, documents
    def gateway(self):
        """Version 2.1: live Stripe keys work, but only when the card-payments part is live and YO_ALLOW_LIVE_MONEY=1."""
        key = str(self.env.get("STRIPE_SECRET_KEY", ""))
        if key.startswith("sk_live"):
            if str(self.env.get("YO_ALLOW_LIVE_MONEY", "")) != "1":
                raise ShopError("Live card payments are not allowed on this server (YO_ALLOW_LIVE_MONEY is not set).")
            if not self.module_live("card_payments"):
                raise ShopError("Card payments are in maintenance.")
            return "stripe"
        return "stripe" if key.startswith("sk_test_") else "test"

    def money_mode(self):
        key = str(self.env.get("STRIPE_SECRET_KEY", ""))
        return "live" if key.startswith("sk_live") and str(self.env.get("YO_ALLOW_LIVE_MONEY", "")) == "1" else "test"

    def upi_request(self, user_id, number):
        """A UPI link and QR text for an order in rupees, when UPI_VPA is set. The order is marked paid later, when the
        bank statement shows the reference (the reconciliation page of version 1.7)."""
        vpa = str(self.env.get("UPI_VPA") or "")
        if not re.fullmatch(r"[\w.\-]{2,64}@[a-zA-Z]{2,64}", vpa):
            raise ShopError("UPI is not set up (UPI_VPA).")
        o = self.get_order(user_id, number)
        if o.get("payment_status") == "Paid" or o.get("paid_at"):
            raise ShopError("This order is already paid.")
        ref = f"YO{o['number']}"[:35]
        return {"link": upi_link(vpa, self.env.get("UPI_PAYEE_NAME", "Yo Delivery"), int(o["total"]), ref,
                                 f"Order {o['number']}"), "ref": ref, "amount": int(o["total"])}

    def send_payout(self, payout_id):
        """Send one seller payout through RazorpayX (POST /v1/payouts, IMPS). Needs the seller's fund account id.
        Every payout is sent once (payout_sends); the answer of the bank is kept."""
        key, secret = self.env.get("RAZORPAYX_KEY_ID"), self.env.get("RAZORPAYX_KEY_SECRET")
        account = self.env.get("RAZORPAYX_ACCOUNT")
        if not (key and secret and account):
            raise ShopError("Payouts are not set up (RAZORPAYX_KEY_ID, RAZORPAYX_KEY_SECRET, RAZORPAYX_ACCOUNT).")
        if not self.module_live("payouts"):
            raise ShopError("Payouts are in maintenance.")
        with self.db() as conn:
            p = conn.execute("SELECT p.*, s.fund_account_id FROM payouts p JOIN sellers s ON s.id = p.seller_id WHERE p.id = ?",
                             (payout_id,)).fetchone()
            if p is None:
                raise ShopError("Payout not found.")
            if not p["fund_account_id"]:
                raise ShopError("The seller has no bank account at the payout provider yet.")
            if not conn.execute("INSERT INTO payout_sends (payout_id, provider, status, at) VALUES (?, 'razorpayx', 'Sending', ?) "
                                "ON CONFLICT (payout_id) DO NOTHING", (payout_id, now())).rowcount:
                raise ShopError("This payout was already sent.")
        body = json.dumps({"account_number": account, "fund_account_id": p["fund_account_id"], "amount": int(p["amount"]),
                           "currency": "INR", "mode": "IMPS", "purpose": "payout", "queue_if_low_balance": True,
                           "reference_id": f"yo-payout-{payout_id}", "narration": "Yo Delivery payout"}).encode()
        req = urllib.request.Request("https://api.razorpay.com/v1/payouts", data=body, method="POST", headers={
            "Content-Type": "application/json", "X-Payout-Idempotency": f"yo-payout-{payout_id}",
            "Authorization": "Basic " + base64.b64encode(f"{key}:{secret}".encode()).decode()})
        try:
            with (self.http or urllib.request.urlopen)(req, timeout=20) as r:
                ans = json.loads(r.read().decode())
            status, ref = str(ans.get("status", "queued")).capitalize(), str(ans.get("id", ""))
        except Exception as e:
            status, ref, ans = "Failed", "", {"error": str(e)[:200]}
        with self.db() as conn:
            conn.execute("UPDATE payout_sends SET status = ?, ref = ?, answer = ?, at = ? WHERE payout_id = ?",
                         (status, ref, json.dumps(ans)[:1000], now(), payout_id))
        self.audit("money", "payout sent", None, f"payout {payout_id}", {"status": status, "ref": ref})
        return {"status": status, "ref": ref}

    def queue_document(self, kind, doc, payload):
        if kind not in ("irp", "edo"):
            raise ShopError("Unknown document channel.")
        with self.db() as conn:
            cur = conn.execute("INSERT INTO doc_outbox (kind, doc, payload, created_at) VALUES (?, ?, ?, ?) "
                               "ON CONFLICT (kind, doc) DO NOTHING", (kind, str(doc), payload, now()))
            if cur.rowcount:
                self.enqueue("einvoice_send" if kind == "irp" else "edo_send", {"doc": str(doc)}, conn=conn)
        return bool(cur.rowcount)

    def queue_einvoice(self, invoice_id, user_id=None):
        data = self.einvoice_json(invoice_id)
        return self.queue_document("irp", f"invoice-{invoice_id}", json.dumps(data, ensure_ascii=False))

    def queue_upd(self, invoice_id):
        """A Russian UPD for a tax invoice (amounts in roubles of the invoice lines), queued for the EDO operator."""
        with self.db() as conn:
            inv = conn.execute("SELECT * FROM invoices WHERE id = ?", (int(invoice_id),)).fetchone()
        if inv is None:
            raise ShopError("Invoice not found.")
        rub = lambda paise: f"{int(paise) / 100:.2f}"                                                      # noqa: E731
        lines = [{"name": x["name"], "qty": x["qty"], "price": rub(x["unit"]), "net": rub(x["taxable"]),
                  "rate": f"{x['rate']:g}%", "gross": rub(x["total"])} for x in json.loads(inv["lines"] or "[]")]
        doc = {"file_id": f"ON_NSCHFDOPPR_{inv['id']}_{inv['issued_at'][:10].replace('-', '')}", "number": inv["number"],
               "date": datetime.strptime(inv["issued_at"][:10], "%Y-%m-%d").strftime("%d.%m.%Y"),
               "seller": inv["issuer_name"], "seller_inn": str(self.env.get("SELLER_INN") or "0000000000"),
               "buyer": inv["buyer_name"], "buyer_inn": "", "lines": lines, "net": rub(inv["taxable"]),
               "gross": rub(inv["total"])}
        return self.queue_document("edo", f"upd-{inv['id']}", upd_xml(doc))

    def _send_document(self, kind, doc):
        """Send a document from the outbox: IRP through a GSP (IRP_API_URL + IRP_API_KEY: the government JSON in,
        Irn, AckNo, AckDt and SignedQRCode out) or EDO through the operator (EDO_API_URL + EDO_API_KEY, XML in)."""
        url = str(self.env.get("IRP_API_URL" if kind == "irp" else "EDO_API_URL") or "")
        key = str(self.env.get("IRP_API_KEY" if kind == "irp" else "EDO_API_KEY") or "")
        if not url.startswith("https://") or not key:
            raise ShopError("The document service is not set up.")
        with self.db() as conn:
            r = conn.execute("SELECT * FROM doc_outbox WHERE kind = ? AND doc = ?", (kind, doc)).fetchone()
        if r is None or r["status"] == "Accepted":
            return r and r["status"]
        req = urllib.request.Request(url, data=r["payload"].encode(), method="POST", headers={
            "Content-Type": "application/json" if kind == "irp" else "application/xml", "Authorization": "Bearer " + key,
            "Idempotency-Key": f"{kind}-{doc}"})
        with (self.http or urllib.request.urlopen)(req, timeout=30) as resp:
            ans = resp.read().decode("utf-8", "replace")[:2000]
        ok = ("Irn" in ans) if kind == "irp" else ('"accepted"' in ans.lower() or "<ok" in ans.lower())
        with self.db() as conn:
            conn.execute("UPDATE doc_outbox SET status = ?, answer = ?, sent_at = ? WHERE id = ?",
                         ("Accepted" if ok else "Refused", ans, now(), r["id"]))
        self.audit("money", f"{kind} document sent", None, doc, {"accepted": ok})
        if not ok:
            raise ShopError("The document service refused the document: " + ans[:120])
        return "Accepted"

    def documents(self, limit=50):
        with self.db() as conn:
            return [dict(r) for r in conn.execute("SELECT id, kind, doc, status, answer, created_at, sent_at FROM doc_outbox "
                                                  "ORDER BY id DESC LIMIT ?", (limit,))]

    def job_handlers(self):
        hs = super().job_handlers()
        hs.setdefault("einvoice_send", lambda p: self._send_document("irp", p["doc"]))
        hs.setdefault("edo_send", lambda p: self._send_document("edo", p["doc"]))
        hs.setdefault("audit", lambda p: self.collect_audit())
        hs.setdefault("analytics_copy", lambda p: self.copy_warehouse())
        return hs

    # ============================================================================ 11. live traffic for the arrival time
    def traffic_minutes(self, a, b):
        """Minutes by car from a to b with today's traffic (TomTom Routing API, TOMTOM_API_KEY), or None."""
        key = str(self.env.get("TOMTOM_API_KEY") or "")
        if not key:
            return None
        ck = (round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3))
        c = V21Mixin._traffic_cache or {}
        if ck in c and time.time() - c[ck][0] < 120:
            return c[ck][1]
        url = (f"https://api.tomtom.com/routing/1/calculateRoute/{a[0]:.6f},{a[1]:.6f}:{b[0]:.6f},{b[1]:.6f}/json?"
               + urllib.parse.urlencode({"key": key, "traffic": "true", "travelMode": "car"}))
        try:
            with (self.http or urllib.request.urlopen)(urllib.request.Request(url), timeout=6) as r:
                s = json.loads(r.read().decode())["routes"][0]["summary"]
            minutes = s["travelTimeInSeconds"] / 60
        except Exception:
            return None
        c[ck] = (time.time(), minutes)
        V21Mixin._traffic_cache = c
        return minutes

    def live(self, number, user_id=None, at=None):
        d = super().live(number, user_id, at)
        eta = d.get("eta")
        c = d.get("courier")
        going = d.get("pickup") if d.get("status") == "Assigned" else d.get("drop")
        if eta and c and going and going.get("lat") is not None:
            m = self.traffic_minutes((c["lat"], c["lng"]), (going["lat"], going["lng"]))
            if m is not None:
                minutes = max(1, round(m + (2 if d.get("status") == "Assigned" else 3)))
                t = at or datetime.now()
                eta.update(minutes=minutes, at=(t + timedelta(minutes=minutes)).strftime("%H:%M"), basis="traffic")
        return d

    # ============================================================================ 12. search: embeddings and learning
    def embed(self, texts):
        """Vectors from an OpenAI-compatible /embeddings service (EMBEDDINGS_URL, EMBEDDINGS_KEY, EMBEDDINGS_MODEL)."""
        url, key = str(self.env.get("EMBEDDINGS_URL") or ""), str(self.env.get("EMBEDDINGS_KEY") or "")
        if not url.startswith("https://"):
            return None
        req = urllib.request.Request(url, data=json.dumps({"model": self.env.get("EMBEDDINGS_MODEL", "text-embedding-3-small"),
                                                           "input": texts}).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": "Bearer " + key})
        try:
            with (self.http or urllib.request.urlopen)(req, timeout=15) as r:
                data = json.loads(r.read().decode())["data"]
            return [d["embedding"] for d in sorted(data, key=lambda d: d.get("index", 0))]
        except Exception:
            return None

    def kb_meaning(self, q, limit=5):
        """Version 2.1: with an embeddings service the articles are compared by sentence vectors; else LSA (1.10)."""
        if not self.env.get("EMBEDDINGS_URL"):
            return super().kb_meaning(q, limit)
        import numpy as np
        arts, docs = self._kb_docs()
        model = str(self.env.get("EMBEDDINGS_MODEL", "text-embedding-3-small"))
        with self.db() as conn:
            have = {r["ref"]: r for r in conn.execute("SELECT * FROM embeddings WHERE kind = 'kb' AND model = ?", (model,))}
        need = [(a, d) for a, d in zip(arts, docs)
                if a["id"] not in have or have[a["id"]]["text_hash"] != hashlib.sha256(d.encode()).hexdigest()]
        if need:
            vecs = self.embed([d for _a, d in need])
            if vecs is None:
                return super().kb_meaning(q, limit)
            with self.db() as conn:
                for (a, d), v in zip(need, vecs):
                    conn.execute("INSERT INTO embeddings (kind, ref, model, text_hash, vec) VALUES ('kb', ?, ?, ?, ?) "
                                 "ON CONFLICT (kind, ref, model) DO UPDATE SET text_hash = excluded.text_hash, vec = excluded.vec",
                                 (a["id"], model, hashlib.sha256(d.encode()).hexdigest(), json.dumps(v)))
            with self.db() as conn:
                have = {r["ref"]: r for r in conn.execute("SELECT * FROM embeddings WHERE kind = 'kb' AND model = ?", (model,))}
        qv = self.embed([q])
        if not qv:
            return super().kb_meaning(q, limit)
        qv = np.array(qv[0], dtype=float)
        qv /= (np.linalg.norm(qv) or 1)
        scored = []
        for a in arts:
            if a["id"] in have:
                v = np.array(json.loads(have[a["id"]]["vec"]), dtype=float)
                s = float(qv @ (v / (np.linalg.norm(v) or 1)))
                if s >= 0.35:
                    scored.append((round(s, 3), a))
        scored.sort(key=lambda x: -x[0])
        return scored[:limit]

    def find_everything(self, user_id, q, lang="en", record=True):
        out = super().find_everything(user_id, q, lang, record=record)
        try:
            from flask import g, has_request_context
            if has_request_context():
                g.find_total = out["total"]          # the page uses it to learn from searches (v2_1_views)
        except Exception:
            logging.getLogger(__name__).debug("Optional operation failed at %s", __name__)
        return out

    def learn_from_search(self, missed, found):
        """A search with no result followed by one with results (same visitor, a short time) is a hint that the two
        words mean the same thing. After 3 hints it is shown to the staff as a suggestion."""
        missed, found = " ".join(str(missed).lower().split())[:60], " ".join(str(found).lower().split())[:60]
        if not missed or not found or missed == found or len(missed) < 3:
            return False
        with self.db() as conn:
            conn.execute("INSERT INTO search_learn (miss, hit, times, last_at) VALUES (?, ?, 1, ?) ON CONFLICT (miss, hit) "
                         "DO UPDATE SET times = search_learn.times + 1, last_at = excluded.last_at", (missed, found, now()))
        return True

    def search_suggestions(self, min_times=3):
        with self.db() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM search_learn WHERE status = 'Suggested' AND times >= ? "
                                                  "ORDER BY times DESC, last_at DESC LIMIT 30", (min_times,))]

    def decide_suggestion(self, actor_id, miss, hit, accept):
        with self.db() as conn:
            if not conn.execute("UPDATE search_learn SET status = ? WHERE miss = ? AND hit = ? AND status = 'Suggested'",
                                ("Added" if accept else "Ignored", miss, hit)).rowcount:
                raise ShopError("This suggestion is not waiting any more.")
        if accept:
            self.save_synonyms(actor_id, None, f"{hit}, {miss}")
        return True

    # ============================================================================ 13. holidays, legal check, photos
    def ensure_rwanda_holidays(self, year):
        """Fill a year that has no calendar of Rwanda yet (a checked list, like the one of 2027, always wins)."""
        added = 0
        with self.db() as conn:
            if conn.execute("SELECT 1 FROM public_holidays WHERE country = 'RW' AND day LIKE ?", (f"{int(year)}-%",)).fetchone():
                return 0
            for d, name, moon in rwanda_holidays(int(year)):
                added += conn.execute("INSERT INTO public_holidays (country, day, name, kind, by_moon, added_by, created_at) "
                                      "VALUES ('RW', ?, ?, 'public', ?, NULL, ?) ON CONFLICT (country, day) DO NOTHING",
                                      (d.isoformat(), name, moon, now())).rowcount
        return added

    def mark_rule_checked(self, actor_id, country, checked_by, source_url, ok=True):
        if not str(checked_by or "").strip():
            raise ShopError("Write who checked the rule (a lawyer or the labour office).")
        if source_url and not re.match(r"https://", str(source_url)):
            raise ShopError("The source must be an https:// link.")
        with self.db() as conn:
            if not conn.execute("UPDATE work_rules SET legal_status = ?, checked_by = ?, checked_at = ?, source_url = ?, "
                                "updated_by = ?, updated_at = ? WHERE country = ?",
                                ("checked" if ok else "example", str(checked_by).strip()[:80], date.today().isoformat(),
                                 str(source_url or "")[:200], actor_id, now(), str(country).upper())).rowcount:
                raise ShopError("There is no rule for this country.")
        self.audit("access", "work rule checked", actor_id, country, {"by": checked_by, "source": source_url})

    def save_work_rule(self, actor_id, country, *a, **kw):
        """A changed number makes a checked rule an example again (the lawyer checked other numbers)."""
        key = str(country or "").upper()
        with self.db() as conn:
            before = conn.execute("SELECT * FROM work_rules WHERE country = ?", (key,)).fetchone()
            before = dict(before) if before else None
        out = super().save_work_rule(actor_id, country, *a, **kw)        # version 1.10 writes the row again
        with self.db() as conn:
            after = conn.execute("SELECT day_hours, week_hours, rest_hours FROM work_rules WHERE country = ?", (key,)).fetchone()
            same = before is not None and after is not None and \
                (before["day_hours"], before["week_hours"], before["rest_hours"]) == tuple(after)
            if same and before.get("legal_status") == "checked":           # the same numbers keep their check
                conn.execute("UPDATE work_rules SET legal_status = ?, checked_by = ?, checked_at = ?, source_url = ? "
                             "WHERE country = ?", (before["legal_status"], before["checked_by"], before["checked_at"],
                                                   before["source_url"], key))
        return out

    def compare_staff_photo(self, actor_id, staff_id):
        """Compare the photo of the clock-in screen with the face on the worker's ID document (id_checks, version 1.6),
        while the ID photo is still kept. A person decides; the score only helps."""
        from PIL import Image
        import idcheck
        with self.db() as conn:
            self._target(conn, actor_id, staff_id, "staff.manage")
            uid = conn.execute("SELECT user_id FROM staff WHERE id = ?", (staff_id,)).fetchone()[0]
            ic = conn.execute("SELECT id, doc_image FROM id_checks WHERE user_id = ? AND doc_image <> '' ORDER BY id DESC LIMIT 1",
                              (uid,)).fetchone()
        photo = self.staff_photo(staff_id)
        if photo is None:
            raise ShopError("The worker has no photo yet.")
        if ic is None:
            raise ShopError("There is no ID document photo to compare with (they are kept 30 days).")
        doc = self.media(ic["doc_image"])
        doc = doc[1] if isinstance(doc, tuple) else doc
        score, nd, ns = idcheck.face_score(Image.open(io.BytesIO(doc)).convert("RGB"), Image.open(io.BytesIO(photo)).convert("RGB"))
        verdict = ("no face found" if score is None else "looks the same" if score >= 60 else
                   "check by eye" if score >= 40 else "looks different")
        with self.db() as conn:
            conn.execute("INSERT INTO staff_photo_checks (staff_id, score, verdict, id_check, by_user, at) VALUES (?, ?, ?, ?, ?, ?) "
                         "ON CONFLICT (staff_id) DO UPDATE SET score = excluded.score, verdict = excluded.verdict, "
                         "id_check = excluded.id_check, by_user = excluded.by_user, at = excluded.at",
                         (staff_id, score, verdict, ic["id"], actor_id, now()))
        return {"score": score, "verdict": verdict}

    # ============================================================================ 14. consents and data residency
    def consents_of(self, user_id):
        with self.db() as conn:
            got = {r["purpose"]: dict(r) for r in conn.execute("SELECT * FROM consents WHERE user_id = ?", (user_id,))}
        return [{"purpose": p, "text": t, "granted": bool(got[p]["granted"]) if p in got else default,
                 "asked": p in got, "at": got.get(p, {}).get("at", "")} for p, (t, default) in PURPOSES.items()]

    def set_consent(self, user_id, purpose, granted, ip=""):
        if purpose not in PURPOSES:
            raise ShopError("Unknown purpose.")
        from v10 import network_of
        with self.db() as conn:
            conn.execute("INSERT INTO consents (user_id, purpose, granted, version, at) VALUES (?, ?, ?, ?, ?) "
                         "ON CONFLICT (user_id, purpose) DO UPDATE SET granted = excluded.granted, version = excluded.version, "
                         "at = excluded.at", (user_id, purpose, int(bool(granted)), RELEASE, now()))
            conn.execute("INSERT INTO consent_log (user_id, purpose, granted, version, net, at) VALUES (?, ?, ?, ?, ?, ?)",
                         (user_id, purpose, int(bool(granted)), RELEASE, network_of(ip) or "", now()))

    def consent_ok(self, user_id, purpose):
        with self.db() as conn:
            r = conn.execute("SELECT granted FROM consents WHERE user_id = ? AND purpose = ?", (user_id, purpose)).fetchone()
        return bool(r["granted"]) if r else PURPOSES[purpose][1]

    def remind_carts(self, *a, **kw):
        """Version 2.1: a cart reminder is marketing - not for people who said no to marketing messages."""
        with self.db() as conn:
            stop = [r[0] for r in conn.execute("SELECT user_id FROM consents WHERE purpose = 'marketing' AND granted = 0")]
            if stop:
                marks = ",".join("?" * len(stop))
                # Fixed audit table list or generated user ID placeholders.
                conn.execute(f"UPDATE cart_touch SET reminded_at = ? WHERE user_id IN ({marks}) AND reminded_at = ''",  # nosec B608
                             [now()] + stop)
        return super().remind_carts(*a, **kw)

    def residency_report(self):
        """For each country with customers: where its data must be kept and whether this server does it."""
        here = str(self.env.get("DB_REGION") or self.env.get("FLY_REGION") or "unknown")
        in_russia = here.lower() in ("ru", "russia", "msk", "moscow") or here.lower().startswith("ru-")
        with self.db() as conn:
            counts = {r["country"] or "?": r["n"] for r in conn.execute(
                "SELECT country, COUNT(*) AS n FROM users GROUP BY country")}
        rows = []
        for country, n in sorted(counts.items(), key=lambda x: -x[1]):
            where, law, note = RESIDENCY.get(country, RESIDENCY["*"])
            ok = in_russia if country == "RU" else (True if country != "RW" else here.lower() in ("rw", "rwanda", "kgl"))
            rows.append({"country": country, "people": n, "where": where, "law": law, "note": note, "ok": ok})
        return {"region": here, "rows": rows}

    # ============================================================================ housekeeping
    def housekeeping(self, today=None):
        done = super().housekeeping(today)
        if done is None:
            return None
        jobs = []
        if self.claim_period("last_v21_minute", datetime.now().strftime("%Y-%m-%d %H:%M")):
            jobs.append(("audit", self.collect_audit))
        if self.claim_period("last_v21_day", date.today().isoformat()):
            jobs += [("helpdesk_files", self.purge_helpdesk_files), ("analytics_copy", self.copy_warehouse),
                     ("rwanda_next_year", lambda: self.ensure_rwanda_holidays(date.today().year + 1))]
        for name, job in jobs:
            try:
                done[name] = job()
            except Exception as e:
                done[name + "_error"] = str(e)[:120]
        return done
