"""Tests for version 2.1 (the first release of the second series): maintenance mode for every part and for the whole
site, feature flags, the audit trail with a hash chain, request ids, Server-Timing, traces, /metrics, anomaly alerts,
live KPIs by ability, staffing from the forecast, the analytics database and the read replica, sign-in and a new
password with an SMS code, e-mail from Mailgun and Postmark, help-desk file keeping, the test/live switch of card
payments, UPI links, RazorpayX payouts, the IRP and EDO send queue, live traffic for the arrival time, Snowball stems
and Chinese words, sentence embeddings, words learned from searches, Rwanda holidays, the legal check of
working-time rules, the worker photo against the ID photo, consents and the data-residency register."""

import base64
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import support  # noqa: E402
import stemmers  # noqa: E402
import v2_1 as V  # noqa: E402
from core import ShopError, now  # noqa: E402
from test_v6 import Base  # noqa: E402
from test_v10 import FakeHTTP  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def page(r):
    return r.get_data(as_text=True)


class AppBase(unittest.TestCase):
    env = {}

    @classmethod
    def setUpClass(cls):
        cls.app = support.make_app(seed=True, env=cls.env)
        cls.s = cls.app.store

    def setUp(self):
        with self.s.db() as conn:
            conn.execute("DELETE FROM maintenance_state")
            conn.execute("DELETE FROM maintenance_windows")
            conn.execute("DELETE FROM rate_hits")
        self.s._maint_forget()
        V.V21Mixin._flag_cache = None

    def admin(self):
        c = self.app.test_client()
        support.login(c, "admin@example.com", "Admin@1234")
        return c

    def customer(self):
        c = self.app.test_client()
        support.login(c, "demo@example.com", "Demo@1234")
        return c


# ====================================================================== 1. maintenance mode
class TestMaintenance(AppBase):
    def test_a_part_in_maintenance(self):
        c = self.customer()
        self.s.set_module(None, "courier_booking", "maintenance", "New sorting machine",
                          {"ru": "Отправка посылок закрыта до вечера."})
        r = c.post("/courier/book", data={"csrf_token": support.token(c, "/courier/book")})
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.headers["Retry-After"], "600")
        self.assertIn("Booking parcels cannot be used right now", page(r))
        self.assertEqual(c.get("/courier/book").status_code, 200)              # looking is still allowed
        self.assertEqual(c.get("/orders").status_code, 200)                    # other parts work
        status = page(c.get("/status"))                                         # the status page says it honestly
        self.assertIn("Some parts are closed for maintenance", status)
        self.assertIn('status-pill warn">Maintenance', status)
        c.get("/lang/ru")
        r = c.post("/courier/book", data={"csrf_token": support.token(c, "/courier/book")})
        self.assertIn("Отправка посылок закрыта до вечера.", page(r))         # the message of the administrator

    def test_work_that_started_can_finish(self):
        self.s.set_module(None, "ticket_booking", "maintenance", "")
        self.assertIsNotNone(self.s.blocked_for("tickets_hold", "POST"))
        self.assertIsNone(self.s.blocked_for("tickets_pay", "POST"))           # a held seat can still be paid
        self.assertIsNone(self.s.blocked_for("tickets_cancel", "POST"))        # ... or cancelled
        self.s.set_module(None, "card_payments", "maintenance", "")
        self.assertIsNone(self.s.blocked_for("stripe_webhook", "POST"))        # Stripe can still confirm a payment

    def test_api_answers_json_and_the_admin_can_test(self):
        self.s.set_module(None, "partner_api", "maintenance", "")
        r = self.app.test_client().get("/api/partner/v1/shipments")
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.get_json()["error"], "maintenance")
        self.assertEqual(r.get_json()["part"], "partner_api")
        self.s.set_module(None, "all", "maintenance", "")
        a = self.admin()
        r = a.get("/cart")
        self.assertEqual(r.status_code, 200)                                   # the administrator can still test
        self.assertTrue("preview-banner" in page(r))                           # ... and sees a note

    def test_whole_site(self):
        self.s.set_module(None, "all", "maintenance", "Moving to a new database")
        c = self.app.test_client()
        self.assertEqual(c.get("/cart").status_code, 503)
        self.assertEqual(c.get("/search?q=phone").status_code, 503)
        for path in ("/status", "/login", "/about"):                         # these stay open
            self.assertEqual(c.get(path).status_code, 200, path)
        self.assertIn("The site is closed for a short maintenance", page(c.get("/cart")))
        self.assertIn("Maintenance", page(c.get("/status")))
        self.s.set_module(None, "all", "live", "done")
        self.assertEqual(c.get("/cart").status_code, 200)

    def test_planned_window(self):
        start = datetime.now() + timedelta(hours=2)
        wid = self.s.plan_window(None, "card_payments", start.strftime("%Y-%m-%d %H:%M"),
                                 (start + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M"), "Stripe upgrade")
        self.assertIsNone(self.s.module_down("card_payments"))                 # not yet
        self.assertIn("Card payments", page(self.app.test_client().get("/status")))
        with self.s.db() as conn:                                              # the window has started
            conn.execute("UPDATE maintenance_windows SET starts_at = ? WHERE id = ?",
                         ((datetime.now() - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S"), wid))
        self.s._maint_forget()
        down = self.s.module_down("card_payments")
        self.assertTrue(down and down["until"])
        self.assertIn("We expect it back at", down["message"])
        for bad in (("2020-01-01 10:00", "2020-01-01 11:00"), ("2030-01-01 11:00", "2030-01-01 10:00"),
                    ("2030-01-01 10:00", "2030-01-20 10:00"), ("soon", "later")):
            with self.assertRaises(ShopError):
                self.s.plan_window(None, "card_payments", *bad)

    def test_jobs_of_a_part_wait(self):
        jid = self.s.enqueue("payouts", {"day": date.today().isoformat()}, unique_key="v21-payout-test")
        self.s.set_module(None, "payouts", "maintenance", "Bank not connected")
        self.s.run_jobs(10)
        with self.s.db() as conn:
            j = conn.execute("SELECT status, attempts, last_error FROM jobs WHERE id = ?", (jid,)).fetchone()
        self.assertEqual((j["status"], j["attempts"]), ("waiting", 0))
        self.assertIn("paused", j["last_error"])
        self.assertIn("payouts", self.s.paused_jobs())

    def test_switches_are_logged_and_told(self):
        a2 = self.s.register("Second Admin", "second.admin@realmail.local", "9811100099", "Secret123")
        self.s.make_admin(a2)
        self.s.set_module(1, "einvoice", "maintenance", "IRP keys missing")
        with self.s.db() as conn:
            told = conn.execute("SELECT subject FROM notifications WHERE user_id = ? AND channel = 'site' ORDER BY id DESC",
                                (a2,)).fetchone()[0]
        self.assertIn("E-invoices (India IRP)", told)
        rows = self.s.audit_rows(category="switch")
        self.assertEqual((rows[0]["subject"], rows[0]["action"]), ("einvoice", "maintenance maintenance"))
        with self.assertRaises(ShopError):
            self.s.set_module(1, "no_such_part", "maintenance")

    def test_admin_page(self):
        a = self.admin()
        body = page(a.get("/admin/maintenance"))
        for name in ("The whole site", "Card payments", "Payroll runs", "Demo couriers that move by themselves"):
            self.assertIn(name, body)
        a.post("/admin/maintenance", data={"csrf_token": support.token(a, "/admin/maintenance"), "module": "signup",
                                           "mode": "maintenance", "reason": "Spam wave", "msg_fr": "Inscriptions fermées."})
        self.assertEqual(self.s.module_down("signup", "fr")["message"], "Inscriptions fermées.")


class TestMaintenanceOnTheLiveServer(unittest.TestCase):
    def test_test_mode_parts_start_switched_off(self):
        s = support.make_store(env={"FLY_APP_NAME": "yo-delivery", "STRIPE_SECRET_KEY": "sk_test_x"})
        down = {m["key"] for m in s.modules() if m["mode"] == "maintenance"}
        for key in ("card_payments", "mobile_money", "einvoice", "partner_api", "payroll_live", "payouts", "sms_login",
                    "demo_couriers"):
            self.assertIn(key, down)
        for key in ("shop_checkout", "courier_booking", "ticket_booking", "signup", "all"):
            self.assertNotIn(key, down)
        self.assertFalse(s.courier_demo_mode)                                  # demo couriers stay still
        with self.assertRaises(ShopError):                                     # a reason is needed to go live
            s.set_module(None, "card_payments", "live", "")
        s.set_module(None, "card_payments", "live", "Stripe test mode checked end to end by J. M.")
        self.assertTrue(s.module_live("card_payments"))
        s2 = support.make_store(env={"FLY_APP_NAME": "yo-delivery", "TWILIO_ACCOUNT_SID": "AC1", "TWILIO_FROM": "+1"})
        self.assertTrue(s2.module_live("sms_login"))                           # a real SMS provider is not test mode


# ====================================================================== 2. feature flags
class TestFlags(AppBase):
    def test_percent_country_and_stop(self):
        s = self.s
        s.save_flag(None, "upi_links", True, 30)
        on = [uid for uid in range(1, 1001) if s.flag_on("upi_links", uid)]
        self.assertTrue(250 <= len(on) <= 350, len(on))
        self.assertEqual(on, [uid for uid in range(1, 1001) if s.flag_on("upi_links", uid)])     # always the same people
        self.assertFalse(s.flag_on("upi_links", None))                         # a guest only at 100 %
        s.save_flag(None, "upi_links", True, 100, countries="in, rw")
        self.assertTrue(s.flag_on("upi_links", 5, country="RW"))
        self.assertFalse(s.flag_on("upi_links", 5, country="RU"))
        s.save_flag(None, "upi_links", False, 100)
        self.assertFalse(s.flag_on("upi_links", 5, country="IN"))
        for bad in (("Bad Name", 10), ("ok_name", 101), ("ok_name", "x")):
            with self.assertRaises(ShopError):
                s.save_flag(None, bad[0], True, bad[1])
        s.save_flag(None, "upi_links", True, 100)

    def test_flag_hides_the_sms_button(self):
        c = self.app.test_client()
        self.assertIn("Sign in with an SMS code", page(c.get("/login")))
        self.s.save_flag(None, "phone_login", False, 100)
        self.assertNotIn("Sign in with an SMS code", page(c.get("/login")))
        self.s.save_flag(None, "phone_login", True, 100)


# ====================================================================== 3. audit trail
class TestAudit(AppBase):
    def test_chain_collect_tamper_export(self):
        s = self.s
        uid = s.find_user("demo@example.com")["id"]
        s.collect_audit()
        before = len(s.audit_rows(category="money", limit=10000))
        with s.db() as conn:
            s.wallet_move(conn, uid, 5000, "Test top-up", "v21-audit")
        self.assertGreaterEqual(s.collect_audit(), 1)
        self.assertEqual(s.collect_audit(), 0)                                 # a row is copied only once
        money = s.audit_rows(category="money", limit=10000)
        self.assertEqual(len(money), before + 1)
        self.assertEqual(json.loads(money[0]["details"])["amount"], 5000)
        self.assertTrue(s.verify_audit()["ok"])
        csv_text = s.audit_csv(category="money")
        self.assertIn("v21-audit", csv_text)
        with s.db() as conn:                                                   # somebody changes a row by hand
            conn.execute("UPDATE audit_events SET details = ? WHERE id = ?", ('{"amount": 1}', money[0]["id"]))
        check = s.verify_audit()
        self.assertEqual((check["ok"], check["broken_at"]), (False, money[0]["id"]))
        with s.db() as conn:
            conn.execute("UPDATE audit_events SET details = ? WHERE id = ?", (money[0]["details"], money[0]["id"]))
        self.assertTrue(s.verify_audit()["ok"])

    def test_pages(self):
        a = self.admin()
        self.assertIn("Chain OK", page(a.get("/admin/audit?verify=1")))
        r = a.get("/admin/audit.csv?category=switch")
        self.assertEqual(r.mimetype, "text/csv")
        self.assertTrue(page(r).startswith("id,at,category"))


# ====================================================================== 4-5. request ids, traces, metrics, anomalies
class TestObservability(AppBase):
    env = {"METRICS_TOKEN": "m-secret-123"}

    def test_headers(self):
        c = self.app.test_client()
        r = c.get("/about")
        self.assertRegex(r.headers["X-Request-ID"], r"^[0-9a-f]{16}$")
        self.assertRegex(r.headers["Server-Timing"], r'^app;dur=[\d.]+, db;dur=[\d.]+;desc="\d+ queries"$')
        self.assertEqual(c.get("/about", headers={"X-Request-ID": "lb-req-0042abc"}).headers["X-Request-ID"], "lb-req-0042abc")
        self.assertNotEqual(c.get("/about", headers={"X-Request-ID": "bad id<>"}).headers["X-Request-ID"], "bad id<>")

    def test_traces(self):
        s = self.s
        self.assertFalse(s.save_trace("r1", "GET", "/fast", "x", 200, 20, [("SELECT 1", 0.1)]))
        self.assertTrue(s.save_trace("r2", "GET", "/slow", "x", 200, 900, [("SELECT a", 300.0), ("SELECT b", 5.0)]))
        self.assertTrue(s.save_trace("r3", "GET", "/many", "x", 200, 50, [("SELECT 1", 0.1)] * 70))
        t = s.traces(5)
        self.assertEqual(t[1]["spans"][0], ["SELECT a", 300.0])               # the slowest query first
        self.assertIn("/slow", page(self.admin().get("/admin/monitor/traces")))

    def test_metrics(self):
        c = self.app.test_client()
        c.get("/about")
        self.assertEqual(c.get("/metrics").status_code, 401)
        self.assertEqual(c.get("/metrics", headers={"Authorization": "Bearer wrong"}).status_code, 401)
        r = c.get("/metrics", headers={"Authorization": "Bearer m-secret-123"})
        text = page(r)
        self.assertEqual(r.status_code, 200)
        for line in ("# TYPE yo_jobs gauge", 'yo_maintenance{part="card_payments"} 0', "yo_parcels_in_transit ",
                     'yo_process_request_seconds_bucket{le="+Inf"}', 'yo_process_requests_total{code="2xx"}'):
            self.assertIn(line, text)
        avg = float(re.search(r"^yo_request_avg_ms (\S+)$", text, re.M).group(1))  # both request timers agree (no clock mix-up)
        self.assertLess(avg, 60_000)

    def test_metrics_need_a_token(self):
        old = self.s.env.pop("METRICS_TOKEN")
        try:
            self.assertIn(self.app.test_client().get("/metrics").status_code, (401, 404))   # no token set: closed
        finally:
            self.s.env["METRICS_TOKEN"] = old

    def test_anomaly(self):
        s = self.s
        base = datetime.now() - timedelta(hours=23)
        with s.db() as conn:
            conn.execute("DELETE FROM request_stats")
            conn.execute("DELETE FROM anomalies")
            for k in range(0, 23 * 6):                                       # a normal day: 0-1 errors per 10 minutes
                t = base + timedelta(minutes=10 * k)
                conn.execute("INSERT INTO request_stats (minute, requests, errors, total_ms, max_ms) VALUES (?, 100, ?, 5000, 90)",
                             (t.strftime("%Y-%m-%d %H:%M"), k % 2))
            spike = datetime.now() - timedelta(minutes=12)
            conn.execute("INSERT INTO request_stats (minute, requests, errors, total_ms, max_ms) VALUES (?, 100, 40, 5000, 90) "
                         "ON CONFLICT (minute) DO UPDATE SET errors = 40", (spike.strftime("%Y-%m-%d %H:%M"),))
        sent = []
        s.env["ALERT_WEBHOOK_URL"] = "https://chat.example/hooks/abc"
        old = s.http
        s.http = FakeHTTP({"https://chat.example/hooks/": lambda req: sent.append(json.loads(req.data)) or {"ok": True}})
        try:
            found = s.check_anomalies()
        finally:
            s.http = old
            s.env.pop("ALERT_WEBHOOK_URL")
        self.assertIn("errors", found)
        self.assertIn("Unusual errors", sent[0]["text"])
        self.assertEqual(s.check_anomalies(), ["errors"])                    # found again, but told once an hour
        self.assertEqual(len(s.anomaly_list()), 1)
        self.assertGreater(V.zscore([1, 2, 1, 2, 1, 2], 9)[0], 3)


# ====================================================================== 6. KPIs and staffing
class TestKpis(Base):
    def test_numbers_by_ability(self):
        names = lambda uid: [c["name"] for c in self.s.kpis(uid)["cards"]]                    # noqa: E731
        self.assertIn("Sales today", names(self.admin))
        _, support_uid = self.worker(self.ambala, "support")
        got = names(support_uid)
        self.assertIn("Open questions", got)
        self.assertNotIn("Sales today", got)                                  # money is not for the help desk
        _, hub_uid = self.worker(self.ambala, "hub")
        self.assertIn("Parcels on the way", names(hub_uid))
        self.assertNotIn("Open questions", names(hub_uid))

    def test_staffing_gaps(self):
        sid, _ = self.worker(self.ambala, "hub")
        day = (date.today() + timedelta(days=1)).isoformat()
        with self.s.db() as conn:
            conn.execute("INSERT INTO staff_rota (staff_id, office_id, day, start_hm, end_hm, created_at) VALUES (?, ?, ?, "
                         "'08:00', '16:00', ?)", (sid, self.ambala, day, now()))
        self.s.hub_forecast = lambda uid, oid, h=14: {"forecast": [{"day": day, "parcels": 120, "workers": 3},
                                                                  {"day": "2099-01-01", "parcels": 10, "workers": 1}]}
        rows = self.s.staffing_gaps(self.admin, self.ambala)
        self.assertEqual([(r["need"], r["planned"], r["gap"]) for r in rows], [(3, 1, 2), (1, 0, 1)])


class TestDatabases(unittest.TestCase):
    def test_analytics_copy_and_read_replica(self):
        path = os.path.join(tempfile.mkdtemp(), "warehouse.db")
        s = support.make_store(seed=True, env={"ANALYTICS_DATABASE_URL": path})
        s.build_warehouse()
        n = s.copy_warehouse()
        self.assertGreater(n, 0)
        import sqlite3
        self.assertEqual(sqlite3.connect(path).execute("SELECT COUNT(*) FROM fact_daily").fetchone()[0], n)
        self.assertEqual(s.copy_warehouse(), n)                               # a second copy updates, it does not double
        self.assertEqual(sqlite3.connect(path).execute("SELECT COUNT(*) FROM fact_daily").fetchone()[0], n)
        if not s.is_postgres:
            s.env["DATABASE_READ_URL"] = s.database.target                   # a replica that is the same file
            with s.read_db() as conn:
                self.assertGreater(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0], 0)
            self.assertIn("Orders today", [c["name"] for c in s.kpis(1)["cards"]])


# ====================================================================== 8. SMS codes
class TestPhoneCodes(Base):
    def setUp(self):
        super().setUp()
        self.uid = self.s.register("Asha Verma", "asha.verma@realmail.local", "9876501234", "Secret123")

    def test_test_mode_code_and_tries(self):
        s = self.s
        r = s.send_phone_code("IN", "98765 01234", "login", "203.0.113.9")
        self.assertRegex(r["test_code"], r"^\d{6}$")                         # no SMS provider: the page shows it
        for left in (4, 3):
            with self.assertRaisesRegex(ShopError, f"{left} tries left"):
                s.check_phone_code("9876501234", "000000" if r["test_code"] != "000000" else "111111", "login")
        self.assertEqual(s.check_phone_code("9876501234", r["test_code"], "login"), self.uid)
        with self.assertRaises(ShopError):                                    # used once
            s.check_phone_code("9876501234", r["test_code"], "login")
        r = s.send_phone_code("IN", "9876501234", "login")
        for _ in range(5):
            with self.assertRaises(ShopError):
                s.check_phone_code("9876501234", "999999" if r["test_code"] != "999999" else "888888", "login")
        with self.assertRaisesRegex(ShopError, "not valid any more"):          # dead after 5 wrong tries
            s.check_phone_code("9876501234", r["test_code"], "login")
        with s.db() as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM phone_codes WHERE code_hash = ?", (r["test_code"],)).fetchone())

    def test_unknown_number_and_limits(self):
        r = self.s.send_phone_code("IN", "9123456780", "login", "203.0.113.20")
        self.assertIsNone(r["test_code"])                                      # same answer, no code for nobody
        with self.assertRaises(ShopError):
            self.s.send_phone_code("IN", "12345", "login")
        for _ in range(5):
            self.s.send_phone_code("IN", "9876501234", "login", "198.51.100.7")
        with self.assertRaisesRegex(ShopError, "Too many"):
            self.s.send_phone_code("IN", "9876501234", "login", "198.51.100.7")

    def test_real_sms_never_for_demo_accounts(self):
        n = support.fake_notifier(email=False, sms=True)
        s = support.make_store(notifier=n, env={"TWILIO_ACCOUNT_SID": "AC1", "TWILIO_AUTH_TOKEN": "t", "TWILIO_FROM": "+1500"})
        s.register("Real Person", "real.person@realmail.local", "9876509999", "Secret123")
        s.register("Demo Person", "demo.person@friends.example", "9876508888", "Secret123")
        r = s.send_phone_code("IN", "9876509999", "login")
        self.assertTrue(r["sent"])
        self.assertIsNone(r["test_code"])
        self.assertEqual(n.sent[-1][0:2], ("sms", "9876509999"))
        self.assertRegex(n.sent[-1][2], r"Yo Delivery: \d{6} is your code")
        count = len(n.sent)
        r = s.send_phone_code("IN", "9876508888", "login")
        self.assertEqual(len(n.sent), count)                                  # a demo address is never texted
        self.assertIsNotNone(r["test_code"])


class TestPhonePages(AppBase):
    def test_sign_in_and_new_password(self):
        c = self.app.test_client()
        c.post("/login/phone", data={"csrf_token": support.token(c, "/login/phone"), "step": "send", "country": "IN",
                                     "mobile": self.s.find_user("demo@example.com")["mobile"]})
        body = page(c.get("/login/phone"))
        code = re.search(r'class="test-code" translate="no">(\d{6})<', body).group(1)
        r = c.post("/login/phone", data={"csrf_token": support.token(c, "/login/phone"), "step": "check", "code": code})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(c.get("/account").status_code, 200)
        g = self.app.test_client()
        g.post("/account/recover-phone", data={"csrf_token": support.token(g, "/account/recover-phone"), "step": "send",
                                               "country": "IN", "mobile": self.s.find_user("demo@example.com")["mobile"]})
        code = re.search(r'class="test-code" translate="no">(\d{6})<', page(g.get("/account/recover-phone"))).group(1)
        r = g.post("/account/recover-phone", data={"csrf_token": support.token(g, "/account/recover-phone"),
                                                   "step": "check", "code": code})
        self.assertIn("/reset/", r.headers["Location"])
        self.assertEqual(g.get(r.headers["Location"]).status_code, 200)

    def test_maintenance_closes_sms_sign_in(self):
        self.s.set_module(None, "sms_login", "maintenance", "")
        self.assertEqual(self.app.test_client().get("/login/phone").status_code, 503)


# ====================================================================== 9. e-mail providers, file keeping
class TestInboundProviders(AppBase):
    env = {"MAILGUN_SIGNING_KEY": "mg-key", "POSTMARK_INBOUND_PASSWORD": "pm-pass"}

    def setUp(self):
        super().setUp()
        s = self.s
        if not s.find_user("mail.person@realmail.local"):
            s.register("Mail Person", "mail.person@realmail.local", "9876507777", "Secret123")
        self.uid = s.find_user("mail.person@realmail.local")["id"]
        self.number = s.open_support_ticket(self.uid, "order", "Where is my order?", "It is late.")

    def signed(self, **form):
        ts, token = str(int(time.time())), "tok" + str(time.time_ns())
        sig = hmac.new(b"mg-key", (ts + token).encode(), hashlib.sha256).hexdigest()
        return dict(form, timestamp=ts, token=token, signature=sig)

    def test_mailgun(self):
        c = self.app.test_client()
        r = c.post("/api/inbound-email/mailgun", data={"sender": "mail.person@realmail.local", "timestamp": "1",
                                                       "token": "x", "signature": "bad"})
        self.assertEqual(r.status_code, 401)
        data = self.signed(**{"sender": "Mail Person <mail.person@realmail.local>", "subject": f"Re: [{self.number}] Where",
                              "stripped-text": "Here is the photo of the box.", "Message-Id": f"<m{time.time_ns()}@mail>"})
        data["attachment-1"] = (io.BytesIO(b"%PDF-1.4\n%a tiny pdf\n"), "receipt.pdf", "application/pdf")
        r = c.post("/api/inbound-email/mailgun", data=data, content_type="multipart/form-data")
        self.assertEqual(r.get_json()["result"], "replied")
        self.assertEqual(r.get_json()["files"], 1)
        t = self.s.support_ticket(self.number, self.uid)
        self.assertEqual(t["messages"][-1]["body"], "Here is the photo of the box.")
        self.assertFalse(V.mailgun_ok("mg-key", "100", "t", "x"))             # too old

    def test_postmark(self):
        c = self.app.test_client()
        payload = {"From": "mail.person@realmail.local", "Subject": f"Re: [{self.number}]", "TextBody": "Thanks!",
                   "MessageID": f"pm-{time.time_ns()}", "Attachments": [{"Name": "virus.exe", "ContentType": "x",
                                                                          "Content": base64.b64encode(b"MZ\x90\x00" + b"\0" * 64).decode()}]}
        r = c.post("/api/inbound-email/postmark", json=payload)
        self.assertEqual(r.status_code, 401)
        auth = "Basic " + base64.b64encode(b"postmark:pm-pass").decode()
        r = c.post("/api/inbound-email/postmark", json=payload, headers={"Authorization": auth})
        self.assertEqual((r.get_json()["result"], r.get_json()["files"]), ("replied", 0))       # the program is refused

    def test_old_help_desk_files_are_deleted(self):
        s = self.s
        s.add_support_file(self.uid, self.number, "box.png", "image/png", _png())
        with s.db() as conn:
            conn.execute("UPDATE support_tickets SET status = 'Closed', updated_at = ? WHERE number = ?",
                         ((datetime.now() - timedelta(days=200)).strftime("%Y-%m-%d %H:%M:%S"), self.number))
        self.assertGreaterEqual(s.purge_helpdesk_files(), 1)
        with s.db() as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM support_files f JOIN support_tickets t ON t.id = f.ticket_id "
                                          "WHERE t.number = ?", (self.number,)).fetchone())


def _png(color=(200, 80, 40), size=(64, 64)):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


# ====================================================================== 10. money
class TestLiveMoney(unittest.TestCase):
    """Own stores: on PostgreSQL a new store empties the shared test database, so not inside an AppBase class."""

    def test_live_switch(self):
        s = support.make_store(env={"STRIPE_SECRET_KEY": "sk_live_abc"})
        with self.assertRaisesRegex(ShopError, "YO_ALLOW_LIVE_MONEY"):
            s.gateway()
        s.env["YO_ALLOW_LIVE_MONEY"] = "1"
        self.assertEqual((s.gateway(), s.money_mode()), ("stripe", "live"))
        s.set_module(None, "card_payments", "maintenance", "")
        with self.assertRaisesRegex(ShopError, "maintenance"):
            s.gateway()
        self.assertEqual(support.make_store(env={"STRIPE_SECRET_KEY": "sk_test_1"}).money_mode(), "test")


class TestMoney(AppBase):
    env = {"UPI_VPA": "yodelivery@okbank"}

    def test_upi_link(self):
        link = V.upi_link("shop@okbank", "Yo Delivery", 119800, "YOOD1", "Order OD1")
        self.assertTrue(link.startswith("upi://pay?pa=shop%40okbank&pn=Yo%20Delivery&am=1198.00&cu=INR&tr=YOOD1"))
        c = self.customer()
        uid = self.s.find_user("demo@example.com")["id"]
        with self.s.db() as conn:
            o = conn.execute("SELECT number FROM orders WHERE user_id = ? ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
            conn.execute("UPDATE orders SET payment_status = 'Pending', paid_at = '', cancelled_at = '' WHERE number = ?",
                         (o["number"],))
        body = page(c.get(f"/pay/{o['number']}/upi"))
        self.assertIn("upi://pay?pa=yodelivery%40okbank", body)
        self.assertIn('id="upiQr"', body)

    def test_razorpayx_payout(self):
        s = self.s
        with s.db() as conn:
            p = conn.execute("SELECT id, seller_id, amount FROM payouts ORDER BY id LIMIT 1").fetchone()
            conn.execute("UPDATE sellers SET fund_account_id = 'fa_123' WHERE id = ?", (p["seller_id"],))
            conn.execute("DELETE FROM payout_sends")
        with self.assertRaises(ShopError):
            s.send_payout(p["id"])                                             # no keys
        calls = []
        s.env.update(RAZORPAYX_KEY_ID="rzp_test_k", RAZORPAYX_KEY_SECRET="sec", RAZORPAYX_ACCOUNT="7878780080316316")
        old, s.http = s.http, FakeHTTP({"https://api.razorpay.com/v1/payouts": lambda req: calls.append(req) or
                                        {"id": "pout_1", "status": "processing"}})
        try:
            r = s.send_payout(p["id"])
            with self.assertRaisesRegex(ShopError, "already sent"):
                s.send_payout(p["id"])
        finally:
            s.http = old
            for k in ("RAZORPAYX_KEY_ID", "RAZORPAYX_KEY_SECRET", "RAZORPAYX_ACCOUNT"):
                s.env.pop(k)
        self.assertEqual(r, {"status": "Processing", "ref": "pout_1"})
        body = json.loads(calls[0].data)
        self.assertEqual((body["fund_account_id"], body["amount"], body["mode"]), ("fa_123", p["amount"], "IMPS"))
        self.assertEqual(calls[0].get_header("X-payout-idempotency"), f"yo-payout-{p['id']}")

    def test_document_queue(self):
        s = self.s
        with s.db() as conn:
            conn.execute("DELETE FROM doc_outbox")
            inv = conn.execute("SELECT id FROM invoices ORDER BY id LIMIT 1").fetchone()[0]
        self.assertTrue(s.queue_einvoice(inv))
        self.assertFalse(s.queue_einvoice(inv))                                # once
        self.assertTrue(s.queue_upd(inv))
        xml = next(d for d in s.documents() if d["kind"] == "edo")
        with s.db() as conn:
            payload = conn.execute("SELECT payload FROM doc_outbox WHERE kind = 'edo'").fetchone()[0]
        root = ET.fromstring(payload.encode())
        self.assertEqual(root.attrib["ВерсФорм"], "5.03")
        self.assertTrue(root.findall(".//СведТов"))
        self.assertEqual(xml["status"], "Waiting")
        s.env.update(IRP_API_URL="https://gsp.example/einvoice", IRP_API_KEY="k")
        old = s.http
        s.http = FakeHTTP({"https://gsp.example/einvoice": {"Irn": "a" * 64, "AckNo": 1, "SignedQRCode": "x"}})
        try:
            s.set_module(None, "einvoice", "maintenance", "")
            self.assertIn("einvoice_send", s.paused_jobs())
            s.set_module(None, "einvoice", "live", "GSP sandbox keys")
            self.assertEqual(s._send_document("irp", f"invoice-{inv}"), "Accepted")
        finally:
            s.http = old
            s.env.pop("IRP_API_URL")
            s.env.pop("IRP_API_KEY")
        self.assertEqual(next(d for d in s.documents() if d["kind"] == "irp")["status"], "Accepted")


# ====================================================================== 11. traffic
class TestTraffic(unittest.TestCase):
    def test_tomtom_minutes(self):
        s = support.make_store(env={"TOMTOM_API_KEY": "tt-key"})
        s.http = FakeHTTP({"https://api.tomtom.com/routing/1/calculateRoute/": {
            "routes": [{"summary": {"travelTimeInSeconds": 1500, "trafficDelayInSeconds": 300}}]}})
        self.assertEqual(s.traffic_minutes((28.6, 77.2), (28.7, 77.2)), 25)
        self.assertIn("traffic=true", s.http.calls[0].full_url)
        self.assertIsNone(support.make_store().traffic_minutes((28.6, 77.2), (28.7, 77.2)))


# ====================================================================== 12. search
class TestSearch(AppBase):
    def test_stems_in_many_languages(self):
        st = stemmers.stem
        self.assertEqual(st("chaussures"), st("chaussure"))
        self.assertEqual(st("zapatos"), st("zapato"))
        self.assertEqual(st("доставки"), st("доставка"))
        self.assertEqual(st("phones"), st("phone"))
        self.assertEqual(stemmers.language_of("téléphone"), "french")
        self.assertEqual(stemmers.words_zh("运动鞋"), ["运动", "动鞋"])

    def test_chinese_text_is_found(self):
        p = self.s.products()[0]
        with self.s.db() as conn:
            conn.execute("INSERT INTO product_texts (product_id, lang, name, about, updated_at) VALUES (?, 'zh', ?, ?, ?) "
                         "ON CONFLICT (product_id, lang) DO UPDATE SET name = excluded.name",
                         (p.id, "蓝色运动鞋", "很好", now()))
        self.assertIn(p.id, [x.id for x in self.s.search("运动鞋")])

    def test_embeddings_service(self):
        s = self.s
        arts, _ = s._kb_docs()
        refund = next(a for a in arts if "refund" in a["question"].lower())

        def answer(req):
            texts = json.loads(req.data)["input"]
            return {"data": [{"index": i, "embedding": [1.0, 0.0] if ("refund" in t.lower() or "money back" in t.lower())
                              else [0.0, 1.0]} for i, t in enumerate(texts)]}
        s.env.update(EMBEDDINGS_URL="https://emb.example/v1/embeddings", EMBEDDINGS_KEY="k")
        old, s.http = s.http, FakeHTTP({"https://emb.example/": answer})
        try:
            got = s.kb_meaning("I want my money back", limit=3)
        finally:
            s.http = old
            s.env.pop("EMBEDDINGS_URL")
            s.env.pop("EMBEDDINGS_KEY")
        self.assertTrue(got)
        self.assertIn(refund["id"], [a["id"] for _, a in got])

    def test_learning_from_searches(self):
        c = self.app.test_client()
        with self.s.db() as conn:
            conn.execute("DELETE FROM search_learn")
        for _ in range(3):
            c.get("/find?q=qxjwvq")
            c.get("/find?q=phone")
        rows = self.s.search_suggestions()
        self.assertEqual((rows[0]["miss"], rows[0]["hit"], rows[0]["times"]), ("qxjwvq", "phone", 3))
        a = self.admin()
        a.post("/admin/site/search-learning", data={"csrf_token": support.token(a, "/admin/site/search-learning"),
                                                    "miss": "qxjwvq", "hit": "phone", "action": "add"})
        self.assertIn("qxjwvq", " ".join(r["words"] for r in self.s.synonyms()))
        self.assertTrue(self.s.search("qxjwvq"))                               # the new word finds phones now


# ====================================================================== 13. people
class TestPeople(Base):
    def test_rwanda_holidays(self):
        self.assertEqual(V.easter(2027), date(2027, 3, 28))
        self.assertEqual(V.easter(2026), date(2026, 4, 5))
        days = {name: d for d, name, _moon in V.rwanda_holidays(2027)}
        self.assertEqual(days["Good Friday"], date(2027, 3, 26))
        self.assertEqual(days["Umuganura Day"], date(2027, 8, 6))           # the first Friday of August
        self.assertEqual(days["Liberation Day"], date(2027, 7, 4))
        eid = days["Eid al-Fitr (by the moon, confirm)"]
        self.assertLessEqual(abs((eid - date(2027, 3, 10)).days), 2)
        with self.s.db() as conn:                                              # the same days as the list checked by hand
            checked = {r["day"] for r in conn.execute("SELECT day FROM public_holidays WHERE country = 'RW' AND day LIKE "
                                                      "'2027%' AND by_moon = 0 AND kind = 'public'")}
        self.assertEqual({d.isoformat() for d, _n, moon in V.rwanda_holidays(2027) if not moon}, checked)
        self.assertEqual(self.s.ensure_rwanda_holidays(2027), 0)             # a checked year is not touched
        self.assertGreater(self.s.ensure_rwanda_holidays(2031), 10)
        self.assertEqual(self.s.ensure_rwanda_holidays(2031), 0)             # only once
        with self.s.db() as conn:
            self.assertTrue(conn.execute("SELECT by_moon FROM public_holidays WHERE country = 'RW' AND name LIKE 'Eid al-Adha%' "
                                         "AND day LIKE '2031%'").fetchone()[0])

    def test_legal_check_of_a_rule(self):
        s = self.s
        with self.assertRaises(ShopError):
            s.mark_rule_checked(self.admin, "IN", "", "")
        with self.assertRaises(ShopError):
            s.mark_rule_checked(self.admin, "IN", "A. Lawyer", "http://x.example")
        s.mark_rule_checked(self.admin, "IN", "Adv. P. Sharma", "https://labour.gov.in/whatsnew/four-labour-codes")
        r = next(x for x in s.work_rules() if x["country"] == "IN")
        self.assertEqual((r["legal_status"], r["checked_by"]), ("checked", "Adv. P. Sharma"))
        s.save_work_rule(self.admin, "IN", r["day_hours"], r["week_hours"], r["rest_hours"], "same numbers")
        self.assertEqual(next(x for x in s.work_rules() if x["country"] == "IN")["legal_status"], "checked")
        s.save_work_rule(self.admin, "IN", 9, r["week_hours"], r["rest_hours"], "new day limit")
        self.assertEqual(next(x for x in s.work_rules() if x["country"] == "IN")["legal_status"], "example")

    def test_photo_against_id(self):
        s = self.s
        sid, uid = self.worker(self.ambala, "hub")
        with self.assertRaisesRegex(ShopError, "no photo"):
            s.compare_staff_photo(self.admin, sid)
        s.save_staff_photo(self.admin, sid, _png((90, 90, 90), (200, 200)), "image/png")
        with self.assertRaisesRegex(ShopError, "no ID document"):
            s.compare_staff_photo(self.admin, sid)
        s.save_media("private/id/test-doc.png", "image/png", _png((10, 10, 10), (300, 200)))
        with s.db() as conn:
            conn.execute("INSERT INTO id_checks (user_id, purpose, doc_type, consent_at, doc_image, created_at) VALUES "
                         "(?, 'staff', 'passport', ?, 'private/id/test-doc.png', ?)", (uid, now(), now()))
        r = s.compare_staff_photo(self.admin, sid)
        self.assertEqual((r["score"], r["verdict"]), (None, "no face found"))
        with s.db() as conn:
            self.assertEqual(conn.execute("SELECT verdict FROM staff_photo_checks WHERE staff_id = ?", (sid,)).fetchone()[0],
                             "no face found")


# ====================================================================== 14. privacy
class TestResidency(unittest.TestCase):
    def test_residency(self):
        s = support.make_store(seed=True, env={"FLY_REGION": "ams"})
        rows = {r["country"]: r for r in s.residency_report()["rows"]}
        self.assertIn("RU", rows)
        self.assertFalse(rows["RU"]["ok"])                                    # Russian data must move to Russia
        self.assertTrue(rows["IN"]["ok"])
        self.assertEqual(s.residency_report()["region"], "ams")


class TestPrivacy(AppBase):
    def test_consents(self):
        s = self.s
        uid = s.find_user("demo@example.com")["id"]
        self.assertFalse(s.consent_ok(uid, "marketing"))                     # the demo content switched it off
        with s.db() as conn:                                                  # start as a customer never asked
            conn.execute("DELETE FROM consents WHERE user_id = ?", (uid,))
            conn.execute("DELETE FROM consent_log WHERE user_id = ?", (uid,))
        self.assertTrue(s.consent_ok(uid, "marketing"))                      # never asked: soft opt-in, can stop
        c = self.customer()
        c.post("/account/privacy", data={"csrf_token": support.token(c, "/account/privacy"), "personalisation": "1"})
        self.assertFalse(s.consent_ok(uid, "marketing"))
        self.assertTrue(s.consent_ok(uid, "personalisation"))
        self.assertFalse(s.consent_ok(uid, "analytics"))
        with s.db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM consent_log WHERE user_id = ?", (uid,)).fetchone()[0], 3)
            conn.execute("INSERT INTO cart_touch (user_id, at, reminded_at) VALUES (?, ?, '') ON CONFLICT (user_id) "
                         "DO UPDATE SET at = excluded.at, reminded_at = ''",
                         (uid, (datetime.now() - timedelta(hours=30)).strftime("%Y-%m-%d %H:%M:%S")))
            sent_before = conn.execute("SELECT COUNT(*) FROM notifications WHERE user_id = ? AND subject LIKE '%cart%'",
                                       (uid,)).fetchone()[0]
        s.remind_carts()
        with s.db() as conn:
            self.assertNotEqual(conn.execute("SELECT reminded_at FROM cart_touch WHERE user_id = ?", (uid,)).fetchone()[0], "")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM notifications WHERE user_id = ? AND subject LIKE '%cart%'",
                                          (uid,)).fetchone()[0], sent_before)                     # no reminder sent
        with self.assertRaises(ShopError):
            s.set_consent(uid, "selling_data", True)
        s.set_consent(uid, "marketing", True)


# ====================================================================== pages
class TestPagesV21(AppBase):
    def test_admin_pages(self):
        a = self.admin()
        for path in ("/admin/maintenance", "/admin/flags", "/admin/audit", "/admin/kpi", "/admin/kpi.json",
                     "/admin/monitor/traces", "/admin/staff/staffing", "/admin/sms-outbox", "/admin/documents",
                     "/admin/site/search-learning", "/admin/privacy/residency", "/admin/staff/work-rules"):
            self.assertEqual(a.get(path).status_code, 200, path)
        self.assertIn("kpi-card", page(a.get("/admin/kpi")))
        self.assertTrue(a.get("/admin/kpi.json").get_json()["cards"])

    def test_customer_pages_and_offline_photos(self):
        c = self.customer()
        for path in ("/account/privacy", "/account/recover-phone", "/status"):
            self.assertEqual(c.get(path).status_code, 200, path)
        self.assertEqual(self.app.test_client().get("/login/phone").status_code, 200)
        self.assertEqual(c.get("/login/phone").status_code, 302)                 # already signed in
        text = Path(os.path.join(ROOT, "templates", "driver", "job.html")).read_text(encoding="utf-8")
        self.assertIn("data-offline-photos", text)
        js = Path(os.path.join(ROOT, "static", "v10.js")).read_text(encoding="utf-8")
        self.assertIn('indexedDB.open("yoCourierPhotos"', js)

    def test_release(self):
        self.assertEqual(V.RELEASE, "2.2")
        parts = {p["part"]: p for p in self.s.system_status()}
        self.assertEqual(parts["Release"]["note"], "Version 2.2")
        self.assertEqual(parts["Maintenance"]["note"], "Every part works")


class TestReleaseTools(unittest.TestCase):
    """Push retries, the translation check and the performance budget (version 2.1)."""

    def test_push_is_tried_again_after_a_passing_error(self):
        import urllib.error
        import notify
        n = notify.Notifier(env={}, background=False)
        n.retry_delays = (0, 0)
        calls, results = [], []

        def flaky(sub, title, text):
            calls.append(1)
            if len(calls) < 3:
                raise urllib.error.HTTPError("https://push.example", 503, "busy", {}, None)
        n.send_push = flaky
        n.deliver([(1, "push", {}, "Hi", "text")], lambda a, st: results.append(st))
        self.assertEqual((len(calls), results), (3, ["Sent (try 3)"]))

    def test_a_removed_subscription_is_not_tried_again(self):
        import urllib.error
        import notify
        n = notify.Notifier(env={}, background=False)
        n.retry_delays = (0, 0)
        calls, results = [], []

        def gone(sub, title, text):
            calls.append(1)
            raise urllib.error.HTTPError("https://push.example", 410, "gone", {}, None)
        n.send_push = gone
        n.deliver([(1, "push", {}, "Hi", "text")], lambda a, st: results.append(st))
        self.assertEqual(len(calls), 1)
        self.assertTrue(results[0].startswith("Failed"))
        self.assertTrue(notify.passing_error(TimeoutError()))
        self.assertFalse(notify.passing_error(ValueError()))

    def test_translation_catalogs_pass_the_check(self):
        sys.path.insert(0, os.path.join(ROOT, "tools"))
        import i18n_check
        self.assertEqual(i18n_check.check(i18n_check.load(), i18n_check.glossary()), [])
        bad = i18n_check.check({"ru": {"Pay {0}": "Оплатить", "Yo Pay wallet": "кошелёк"}, **{l: {} for l in
                                ("fr", "es", "ar", "zh", "rw")}}, [])
        self.assertTrue(any("gaps differ" in b for b in bad))
        self.assertTrue(any("brand" in b for b in bad))

    def test_performance_budget(self):
        with open(os.path.join(ROOT, "tools", "perf_budget.json"), encoding="utf-8") as f:
            budget = json.load(f)
        self.assertIn("default", budget)
        for rule in budget["pages"]:
            self.assertGreater(rule["queries"], 0)
            self.assertGreater(rule["ms"], 0)
        r = support.make_app(seed=True).test_client().get("/")
        m = re.search(r'app;dur=([\d.]+), db;dur=([\d.]+);desc="(\d+) queries"', r.headers["Server-Timing"])
        self.assertIsNotNone(m)
        self.assertEqual(budget["pages"][0]["path"], "/")
        self.assertLessEqual(int(m.group(3)), budget["pages"][0]["queries"])


class TestRestoreThroughPooler(unittest.TestCase):
    """The restore test must not send startup options: Neon's pooler refuses "options=-csearch_path" (version 2.1)."""

    def test_schema_in_the_url_is_ours(self):
        import db
        d = db.Database("postgresql://u:p@host/shop?sslmode=require&yo_schema=yo_restore_ab12", driver=object())
        self.assertEqual((d.target, d.schema), ("postgresql://u:p@host/shop?sslmode=require", "yo_restore_ab12"))
        d = db.Database("postgresql://u:p@host/shop?yo_schema=x1&sslmode=require", driver=object())
        self.assertEqual((d.target, d.schema), ("postgresql://u:p@host/shop?sslmode=require", "x1"))

    def test_restore_test_like_a_pooler(self):
        s = support.make_store(seed=False)
        if not s.database.is_postgres:
            self.skipTest("PostgreSQL only")
        import psycopg
        real = psycopg.connect

        def pooler(url, *a, **kw):                          # like Neon's pooler: startup options are refused
            if "options=" in url or "search_path" in url:
                raise psycopg.OperationalError("unsupported startup parameter in options: search_path")
            return real(url, *a, **kw)
        s.load_catalog()
        bid, blob = s.save_backup("auto", "pooler test")
        psycopg.connect = pooler
        try:
            res = s.check_backup(bid, blob)
        finally:
            psycopg.connect = real
        self.assertTrue(res["ok"], res["note"])
        self.assertGreater(res["tables"], 100)
        with s.db() as conn:                                # the shop itself still works in its own schema
            self.assertGreater(conn.execute("SELECT COUNT(*) FROM products").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
