"""Tests for version 1.10: sign-in with Google, Microsoft, Apple, Facebook, Yandex and GitHub; passkeys; devices and
sessions; the help-desk WebSocket; the safety check of uploaded files; help search by meaning; search words of the
same meaning, typing mistakes in every alphabet and search in descriptions; saved cards and one-click pay; the expected
arrival time; courier steps without network; working-time rules; first days by job; holidays from an official
calendar; worker photos; CSV updates and pictures by link; the second person for page drafts and the gallery; restore
test on PostgreSQL, servers and limits per network; CSP, gzip and the dark look; price and stock alerts, cart
reminders, product questions and invitations."""

import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import support  # noqa: E402
import filescan  # noqa: E402
import passkeys as PK  # noqa: E402
import sso  # noqa: E402
import v9  # noqa: E402
import v10  # noqa: E402
from core import ShopError, now  # noqa: E402
from test_v6 import Base  # noqa: E402
from test_v7 import ADDR  # noqa: E402

from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GOOGLE = {"GOOGLE_CLIENT_ID": "gid.apps", "GOOGLE_CLIENT_SECRET": "gsecret"}
B64 = sso.b64url


# ====================================================================== helpers: a fake provider and a fake device
class FakeHTTP:
    """Answers like urlopen: {url start: dict / list / callable(req) -> dict}."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else req
        self.calls.append(req)
        for start, answer in self.routes.items():
            if url.startswith(start):
                data = answer(req) if callable(answer) else answer
                if isinstance(data, Exception):
                    raise data
                body = data if isinstance(data, bytes) else json.dumps(data).encode()

                class Resp(io.BytesIO):
                    def __enter__(self):
                        return self

                    def __exit__(self, *a):
                        return False
                return Resp(body)
        raise OSError("no route " + url)


class Idp:
    """A Google-like provider with its own RSA key."""

    def __init__(self, iss="https://accounts.google.com", aud="gid.apps"):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        nums = self.key.public_key().public_numbers()
        self.jwks = {"keys": [{"kty": "RSA", "kid": "k1", "alg": "RS256",
                               "n": B64(nums.n.to_bytes(256, "big")), "e": B64(nums.e.to_bytes(3, "big"))}]}
        self.iss, self.aud = iss, aud

    def token(self, nonce, sub="g-123", email="new.person@realmail.local", verified=True, **extra):
        head = B64(json.dumps({"alg": "RS256", "kid": "k1", "typ": "JWT"}).encode())
        claims = dict({"iss": self.iss, "aud": self.aud, "sub": sub, "email": email, "email_verified": verified,
                       "name": "New Person", "nonce": nonce, "exp": time.time() + 600}, **extra)
        body = B64(json.dumps(claims).encode())
        sig = self.key.sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{head}.{body}.{B64(sig)}"

    def http(self, saved, **kw):
        tok = self.token(**dict({"nonce": saved["nonce"]}, **kw))
        return FakeHTTP({"https://oauth2.googleapis.com/token": {"id_token": tok, "access_token": "at"},
                         "https://www.googleapis.com/oauth2/v3/certs": self.jwks})


class Device:
    """A phone with a passkey (ES256), as the browser would answer."""

    def __init__(self, rp_id="localhost", origin="http://localhost"):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred = os.urandom(16)
        self.rp_id, self.origin, self.count = rp_id, origin, 0

    def cose(self):
        n = self.key.public_key().public_numbers()
        return {1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")}

    def create(self, challenge, rp_id=None, origin=None, flags=0x45):
        cd = json.dumps({"type": "webauthn.create", "challenge": challenge, "origin": origin or self.origin}).encode()
        ad = (hashlib.sha256((rp_id or self.rp_id).encode()).digest() + bytes([flags]) + (0).to_bytes(4, "big") +
              bytes(16) + len(self.cred).to_bytes(2, "big") + self.cred + PK.cbor_encode(self.cose()))
        att = PK.cbor_encode({"fmt": "none", "attStmt": {}, "authData": ad})
        return {"id": B64(self.cred), "clientDataJSON": B64(cd), "attestationObject": B64(att)}

    def get(self, challenge, count=None, origin=None):
        self.count = self.count + 1 if count is None else count
        cd = json.dumps({"type": "webauthn.get", "challenge": challenge, "origin": origin or self.origin}).encode()
        ad = hashlib.sha256(self.rp_id.encode()).digest() + bytes([0x05]) + self.count.to_bytes(4, "big")
        sig = self.key.sign(ad + hashlib.sha256(cd).digest(), ec.ECDSA(hashes.SHA256()))
        return {"id": B64(self.cred), "clientDataJSON": B64(cd), "authenticatorData": B64(ad), "signature": B64(sig)}


def png(color=(200, 120, 40), size=(64, 64)):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


# ====================================================================== 1. social sign-in
class TestSocialSignIn(unittest.TestCase):
    def setUp(self):
        self.s = support.make_store(seed=False, env=GOOGLE)
        self.idp = Idp()

    def run_flow(self, **kw):
        cfg = self.s.sso_config("google")
        url, saved = sso.start(cfg, "https://shop.example/auth/google/callback")
        self.s.http = self.idp.http(saved, **kw)
        return self.s.sso_finish("google", saved, {"state": saved["state"], "code": "c1"},
                                 "https://shop.example/auth/google/callback")

    def test_buttons_only_with_keys(self):
        self.assertEqual([p["id"] for p in self.s.sso_providers()], ["google"])
        self.assertEqual(sso.enabled({}), [])
        both = sso.enabled(dict(GOOGLE, MICROSOFT_CLIENT_ID="m", MICROSOFT_CLIENT_SECRET="s", GITHUB_CLIENT_ID="x"))
        self.assertEqual([p["id"] for p in both], ["google", "microsoft"])              # GitHub has no secret
        with self.assertRaises(ShopError):
            self.s.sso_config("facebook")

    def test_start_has_state_nonce_and_pkce(self):
        url, saved = sso.start(self.s.sso_config("google"), "https://shop.example/auth/google/callback")
        self.assertTrue(url.startswith("https://accounts.google.com/"))
        for part in ("state=" + saved["state"], "nonce=" + saved["nonce"], "code_challenge_method=S256", "prompt=select_account"):
            self.assertIn(part, url)
        challenge = B64(hashlib.sha256(saved["verifier"].encode()).digest())
        self.assertIn("code_challenge=" + challenge, url)
        self.assertNotIn(saved["verifier"], url)                                          # the secret half stays here

    def test_new_account_needs_country_and_mobile(self):
        who = self.run_flow()
        self.assertEqual((who["email"], who["verified"], who["subject"]), ("new.person@realmail.local", True, "g-123"))
        self.assertEqual(self.s.sso_resolve("google", who), ("new", None))
        with self.assertRaises(ShopError):
            self.s.register_social("google", who, "IN", "12")                           # a real mobile number is needed
        uid = self.s.register_social("google", who, "IN", "9876501234")
        m = self.s.sign_in_methods(uid)
        self.assertFalse(m["password"])
        self.assertEqual([i["provider"] for i in m["identities"]], ["google"])
        self.assertEqual(self.s.sso_resolve("google", who), ("user", uid))               # next time: signed in at once
        with self.assertRaises(ShopError):
            self.s.login("new.person@realmail.local", "")                                # nobody knows the random password
        self.s.set_first_password(uid, "Chosen123")
        self.assertEqual(self.s.login("new.person@realmail.local", "Chosen123")["id"], uid)
        with self.assertRaises(ShopError):
            self.s.set_first_password(uid, "Other1234")

    def test_verified_email_links_existing_account_and_tells_owner(self):
        uid = self.s.register("Old Customer", "old.customer@realmail.local", "9876500001", "Secret123")
        who = self.run_flow(email="old.customer@realmail.local", sub="g-old")
        self.assertEqual(self.s.sso_resolve("google", who), ("link", uid))
        with self.s.db() as conn:
            subj = [r[0] for r in conn.execute("SELECT subject FROM notifications WHERE user_id = ?", (uid,))]
        self.assertIn("Google was linked to your account", subj)

    def test_unverified_email_never_links(self):
        uid = self.s.register("Old Customer", "old.customer@realmail.local", "9876500001", "Secret123")
        who = self.run_flow(email="old.customer@realmail.local", verified=False, sub="g-x")
        self.assertEqual(self.s.sso_resolve("google", who), ("new", None))
        with self.assertRaises(ShopError):                                               # and the e-mail is taken
            self.s.register_social("google", who, "IN", "9876500002")
        self.assertEqual(self.s.sign_in_methods(uid)["identities"], [])

    def test_bad_answers_are_refused(self):
        cfg = self.s.sso_config("google")
        cb = "https://shop.example/auth/google/callback"
        _, saved = sso.start(cfg, cb)
        cases = [({"aud": "another.app"}, "another application"), ({"iss": "https://evil.example"}, "another issuer"),
                 ({"exp": time.time() - 3600}, "expired"), ({"nonce": "other"}, "does not match")]
        for extra, words in cases:
            self.s.http = self.idp.http(saved, **extra)
            with self.assertRaises(ShopError) as e:
                self.s.sso_finish("google", saved, {"state": saved["state"], "code": "c"}, cb)
            self.assertIn(words, str(e.exception))
        self.s.http = self.idp.http(saved)
        with self.assertRaises(ShopError):                                               # another browser's answer
            self.s.sso_finish("google", saved, {"state": "forged", "code": "c"}, cb)
        with self.assertRaises(ShopError):
            self.s.sso_finish("google", dict(saved, at=time.time() - 3600), {"state": saved["state"], "code": "c"}, cb)
        other = Idp()                                                                    # signed with another key
        tok = other.token(saved["nonce"])
        self.s.http = FakeHTTP({"https://oauth2.googleapis.com/token": {"id_token": tok},
                                "https://www.googleapis.com/oauth2/v3/certs": self.idp.jwks})
        with self.assertRaises(ShopError) as e:
            self.s.sso_finish("google", saved, {"state": saved["state"], "code": "c"}, cb)
        self.assertIn("signature", str(e.exception))
        head = B64(json.dumps({"alg": "none", "kid": "k1"}).encode())                    # "alg": "none" is refused
        with self.assertRaises(sso.SignInError):
            sso.verify_jwt(head + "." + B64(b"{}") + ".", self.idp.jwks)

    def test_github_and_yandex_profiles(self):
        env = {"GITHUB_CLIENT_ID": "gh", "GITHUB_CLIENT_SECRET": "x", "YANDEX_CLIENT_ID": "ya", "YANDEX_CLIENT_SECRET": "y"}
        gh = sso.config(env, "github")
        http = FakeHTTP({"https://api.github.com/user/emails": [{"email": "Dev@RealMail.local", "primary": True, "verified": True},
                                                                 {"email": "x@other.local", "primary": False, "verified": True}],
                         "https://api.github.com/user": {"id": 77, "login": "devname", "name": None}})
        who = sso.read_profile(gh, "tok", http)
        self.assertEqual(who, {"subject": "77", "email": "dev@realmail.local", "verified": True, "name": "devname"})
        self.assertEqual(http.calls[0].headers["Authorization"], "Bearer tok")
        ya = sso.config(env, "yandex")
        http = FakeHTTP({"https://login.yandex.ru/info": {"id": "5", "default_email": "ivan@yandex.example", "real_name": "Ivan"}})
        self.assertEqual(sso.read_profile(ya, "tok", http)["email"], "ivan@yandex.example")
        self.assertEqual(http.calls[0].headers["Authorization"], "OAuth tok")

    def test_apple_client_secret_is_a_signed_es256_token(self):
        key = ec.generate_private_key(ec.SECP256R1())
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
        env = {"APPLE_CLIENT_ID": "com.yo.web", "APPLE_TEAM_ID": "TEAM123456", "APPLE_KEY_ID": "KEY1", "APPLE_PRIVATE_KEY": pem}
        self.assertEqual(sso.config(env, "apple")["id"], "apple")
        tok = sso.apple_client_secret(env)
        head, claims, _ = tok.split(".")
        self.assertEqual(json.loads(sso.b64url_decode(head))["alg"], "ES256")
        c = json.loads(sso.b64url_decode(claims))
        self.assertEqual((c["iss"], c["sub"], c["aud"]), ("TEAM123456", "com.yo.web", "https://appleid.apple.com"))
        pub = key.public_key().public_numbers()
        jwks = {"keys": [{"kty": "EC", "crv": "P-256", "kid": "KEY1", "x": B64(pub.x.to_bytes(32, "big")),
                          "y": B64(pub.y.to_bytes(32, "big"))}]}
        self.assertEqual(sso.verify_jwt(tok, jwks)["sub"], "com.yo.web")                # a real ES256 signature

    def test_unlink_keeps_a_way_in(self):
        who = self.run_flow(sub="g-only", email="only.google@realmail.local")
        uid = self.s.register_social("google", who, "IN", "9876500003")
        ident = self.s.sign_in_methods(uid)["identities"][0]
        with self.assertRaises(ShopError):
            self.s.unlink_identity(uid, ident["id"])                                     # it is the only way in
        self.s.set_first_password(uid, "Chosen123")
        self.s.unlink_identity(uid, ident["id"])
        self.assertEqual(self.s.sign_in_methods(uid)["identities"], [])
        other = self.s.register("Other", "other.one@realmail.local", "9876500004", "Secret123")
        with self.assertRaises(ShopError):
            self.s.unlink_identity(other, ident["id"])                                   # not his to remove
        self.assertTrue(self.s.link_identity(other, "google", who))
        with self.assertRaises(ShopError):
            self.s.link_identity(uid, "google", who)                                    # one Google account, one Yo account


class TestSocialPages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = support.make_app(seed=True, env=GOOGLE)
        cls.s = cls.app.store
        cls.idp = Idp()

    def callback(self, c, **kw):
        r = c.get("/auth/google")
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.headers["Location"].startswith("https://accounts.google.com/"))
        with c.session_transaction() as sess:
            saved = sess["sso"]
        self.s.http = self.idp.http(saved, **kw)
        return c.get(f"/auth/google/callback?state={saved['state']}&code=abc")

    def test_login_page_and_new_account(self):
        c = self.app.test_client()
        page = c.get("/login").get_data(as_text=True)
        self.assertIn("Continue with", page)
        self.assertIn("/auth/google", page)
        self.assertIn("data-passkey-login", page)
        r = self.callback(c, sub="g-page", email="page.person@realmail.local")
        self.assertEqual(r.headers["Location"], "/auth/complete")
        self.assertIn("page.person@realmail.local", c.get("/auth/complete").get_data(as_text=True))
        tok = support.token(c, "/auth/complete")
        r = c.post("/auth/complete", data={"csrf_token": tok, "name": "Page Person", "country": "IN",
                                           "mobile": "9876500100", "agree": "1"})
        self.assertEqual(r.status_code, 302)
        page = c.get("/account/sign-in").get_data(as_text=True)
        self.assertIn("Google", page)
        self.assertIn("Not chosen yet", page)
        with self.s.db() as conn:
            how = conn.execute("SELECT how FROM user_sessions s JOIN users u ON u.id = s.user_id WHERE u.email = ?",
                               ("page.person@realmail.local",)).fetchone()[0]
        self.assertEqual(how, "Google")

    def test_two_factor_is_still_asked(self):
        import otp
        uid = self.s.register("Two Step", "two.step@realmail.local", "9876500101", "Secret123")
        secret = otp.new_secret()
        self.s.enable_2fa(uid, secret, otp.code(secret) if hasattr(otp, "code") else otp.totp(secret))
        c = self.app.test_client()
        r = self.callback(c, sub="g-2fa", email="two.step@realmail.local")
        self.assertEqual(r.headers["Location"], "/login/verify")
        with c.session_transaction() as sess:
            self.assertNotIn("uid", sess)

    def test_failed_answer_goes_back_to_login(self):
        c = self.app.test_client()
        c.get("/auth/google")
        r = c.get("/auth/google/callback?state=forged&code=abc")
        self.assertEqual(r.headers["Location"], "/login")
        self.assertEqual(c.get("/auth/yandex").status_code, 302)                       # not switched on -> login page
        self.assertEqual(c.get("/auth/myspace").status_code, 404)


# ====================================================================== 2. passkeys
class TestPasskeys(unittest.TestCase):
    def setUp(self):
        self.s = support.make_store(seed=False)
        self.uid = self.s.register("Key Owner", "key.owner@realmail.local", "9876500200", "Secret123")
        self.dev = Device()

    def add(self):
        ch = PK.b64url(os.urandom(32))
        opts = self.s.passkey_register_options(self.uid, "localhost", ch)
        self.assertEqual(opts["rp"]["id"], "localhost")
        return self.s.add_passkey(self.uid, self.dev.create(ch), ch, "http://localhost", "localhost", "My phone")

    def test_register_and_sign_in(self):
        cred = self.add()
        self.assertEqual(self.s.sign_in_methods(self.uid)["passkeys"][0]["name"], "My phone")
        ch = PK.b64url(os.urandom(32))
        self.assertEqual(self.s.passkey_login(self.dev.get(ch), ch, "http://localhost", "localhost"), self.uid)
        with self.s.db() as conn:
            row = conn.execute("SELECT sign_count, public_key FROM passkeys WHERE cred_id = ?", (cred,)).fetchone()
        self.assertEqual(row[0], 1)
        self.assertNotIn(b"PRIVATE", base64.urlsafe_b64decode(row[1] + "=="))           # only the public key is kept
        opts = self.s.passkey_register_options(self.uid, "localhost", "c")
        self.assertEqual(opts["excludeCredentials"][0]["id"], cred)                       # the same key is not added twice

    def test_wrong_site_or_answer_is_refused(self):
        ch = PK.b64url(os.urandom(32))
        for resp, origin, rp in ((self.dev.create(ch), "https://evil.example", "localhost"),
                                 (self.dev.create(ch, rp_id="evil.example"), "http://localhost", "localhost"),
                                 (self.dev.create("other-challenge"), "http://localhost", "localhost"),
                                 (self.dev.create(ch, flags=0x44), "http://localhost", "localhost")):   # no "user present"
            with self.assertRaises(ShopError):
                self.s.add_passkey(self.uid, resp, ch, origin, rp)
        self.add()
        ch = PK.b64url(os.urandom(32))
        good = self.dev.get(ch)
        bad = dict(good, signature=self.dev.get(ch)["signature"][:-4] + "AAAA")
        with self.assertRaises(ShopError):
            self.s.passkey_login(bad, ch, "http://localhost", "localhost")
        with self.assertRaises(ShopError):
            self.s.passkey_login(dict(good, id=B64(b"unknown")), ch, "http://localhost", "localhost")

    def test_copied_key_is_blocked(self):
        self.add()
        ch = PK.b64url(os.urandom(32))
        self.s.passkey_login(self.dev.get(ch, count=5), ch, "http://localhost", "localhost")
        ch = PK.b64url(os.urandom(32))
        with self.assertRaises(ShopError) as e:                                          # the counter went back: a clone
            self.s.passkey_login(self.dev.get(ch, count=3), ch, "http://localhost", "localhost")
        self.assertIn("copied", str(e.exception))

    def test_cbor_and_rsa_keys(self):
        v = {1: 3, 3: -257, -1: b"\x01" * 4, "x": [1, True, None, "a"]}
        self.assertEqual(PK.cbor_decode(PK.cbor_encode(v))[0], v)
        k = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key().public_numbers()
        key, alg = PK.key_from_cose({1: 3, 3: -257, -1: k.n.to_bytes(256, "big"), -2: k.e.to_bytes(3, "big")})
        self.assertEqual(alg, -257)
        with self.assertRaises(PK.PasskeyError):
            PK.key_from_cose({1: 1, 3: -8})                                              # Ed25519 is not accepted here

    def test_remove_keeps_a_way_in(self):
        self.add()
        key = self.s.sign_in_methods(self.uid)["passkeys"][0]
        with self.s.db() as conn:
            conn.execute("UPDATE users SET password_set = 0 WHERE id = ?", (self.uid,))
        with self.assertRaises(ShopError):
            self.s.remove_passkey(self.uid, key["id"])
        with self.s.db() as conn:
            conn.execute("UPDATE users SET password_set = 1 WHERE id = ?", (self.uid,))
        self.s.remove_passkey(self.uid, key["id"])
        self.assertEqual(self.s.sign_in_methods(self.uid)["passkeys"], [])

    def test_pages_add_and_use_a_passkey(self):
        app = support.make_app(seed=False)
        s = app.store
        s.register("Key Page", "key.page@realmail.local", "9876500201", "Secret123")
        c = app.test_client()
        support.login(c, "key.page@realmail.local", "Secret123")
        tok = support.token(c, "/account")
        opts = c.post("/passkeys/register/options", data={"csrf_token": tok}).get_json()
        dev = Device(rp_id="localhost", origin="http://localhost")
        r = c.post("/passkeys/register", data={"csrf_token": tok, "data": json.dumps(dev.create(opts["challenge"])),
                                               "name": "Laptop"})
        self.assertEqual(r.get_json(), {"ok": True})
        c.get("/logout")
        tok = support.token(c)
        o = c.post("/passkeys/login/options", data={"csrf_token": tok}).get_json()
        r = c.post("/passkeys/login", data={"csrf_token": tok, "data": json.dumps(dev.get(o["challenge"]))})
        self.assertTrue(r.get_json()["ok"])
        self.assertEqual(c.get("/account/sign-in").status_code, 200)                     # signed in now
        r = c.post("/passkeys/login", data={"csrf_token": tok, "data": json.dumps(dev.get(o["challenge"]))})
        self.assertEqual(r.status_code, 400)                                             # a challenge works once


# ====================================================================== 3. devices
class TestDevices(unittest.TestCase):
    def test_names_and_networks(self):
        self.assertEqual(v10.device_name("Mozilla/5.0 (Linux; Android 14) AppleWebKit Chrome/120.0 Mobile Safari/537"),
                         "Chrome on Android")
        self.assertEqual(v10.device_name("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0) Version/17 Safari/604"), "Safari on iPhone")
        self.assertEqual(v10.device_name("Mozilla/5.0 (Windows NT 10.0) Chrome/120 Safari/537 Edg/120"), "Edge on Windows")
        self.assertEqual(v10.network_of("203.0.113.77"), "203.0.113.0/24")
        self.assertEqual(v10.network_of("2001:db8:1:2:3:4:5:6"), "2001:db8:1:2::/64")
        self.assertEqual(v10.network_of("not an ip"), "")

    def test_new_device_alert_and_sign_out(self):
        s = support.make_store(seed=False)
        uid = s.register("Device Owner", "device.owner@realmail.local", "9876500300", "Secret123")
        a, new = s.open_session(uid, "Password", "Chrome/120 Windows", "203.0.113.5")
        self.assertFalse(new)                                                           # the first sign-in ever
        b, new = s.open_session(uid, "Password", "Chrome/120 Windows", "203.0.113.9")
        self.assertFalse(new)                                                           # same browser, same network
        c, new = s.open_session(uid, "Google", "Firefox/120 Android", "198.51.100.4")
        self.assertTrue(new)
        with s.db() as conn:
            subj = [r[0] for r in conn.execute("SELECT subject FROM notifications WHERE user_id = ?", (uid,))]
        self.assertIn("New sign-in: Firefox on Android", subj)
        self.assertEqual(len(s.sessions_of(uid)), 3)
        self.assertEqual(s.revoke_session(uid, keep=a), 2)
        self.assertTrue(s.session_ok(a, uid))
        s._touch.clear()
        self.assertFalse(s.session_ok(c, uid))
        self.assertFalse(s.session_ok(a, uid + 1))                                      # another person's session id

    def test_signed_out_browser_must_sign_in_again(self):
        app = support.make_app(seed=False)
        app.store.register("Two Browsers", "two.browsers@realmail.local", "9876500301", "Secret123")
        one, two = app.test_client(), app.test_client()
        for c in (one, two):
            support.login(c, "two.browsers@realmail.local", "Secret123")
            self.assertEqual(c.get("/account/devices").status_code, 200)
        page = one.get("/account/devices").get_data(as_text=True)
        self.assertIn("This device", page)
        tok = support.token(one, "/account/devices")
        one.post("/account/devices", data={"csrf_token": tok, "action": "others"})
        app.store._touch.clear()
        r = two.get("/account/devices")
        self.assertEqual(r.status_code, 302)
        self.assertIn("/login", r.headers["Location"])
        self.assertEqual(one.get("/account/devices").status_code, 200)


# ====================================================================== 4. the help desk over a WebSocket
class TestHelpDeskSocket(Base):
    def test_socket_pushes_new_answers(self):
        try:
            from simple_websocket import Client
            from werkzeug.serving import make_server
        except ImportError:
            self.skipTest("flask-sock is not installed")
        app = support.make_app(seed=False)
        s = app.store
        customer = s.register("Socket Buyer", "socket.buyer@realmail.local", "9876500400", "Secret123")
        agent = s.register("Socket Agent", "socket.agent@realmail.local", "9876500401", "Secret123")
        s.make_admin(agent)
        number = s.open_support_ticket(customer, "order", "Where is it", "Where is my parcel please?")
        page_client = app.test_client()
        support.login(page_client, "socket.buyer@realmail.local", "Secret123")
        page = page_client.get(f"/support/{number}").get_data(as_text=True)
        self.assertIn(f'data-ws="/support/{number}/ws"', page)
        cookie = page_client.get_cookie("session").value
        srv = make_server("127.0.0.1", 0, app, threaded=True)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            ws = Client.connect(f"ws://127.0.0.1:{srv.server_port}/support/{number}/ws?after=0",
                                headers={"Cookie": f"session={cookie}"})
            first = json.loads(ws.receive(timeout=5))
            self.assertEqual(first["messages"][0]["body"], "Where is my parcel please?")
            s.support_reply(agent, number, "It arrives today.")
            got = json.loads(ws.receive(timeout=5))
            self.assertEqual(got["messages"][-1]["body"], "It arrives today.")
            ws.send('{"type": "typing"}')
            time.sleep(1.5)
            self.assertTrue(s.support_messages_after(number, agent)["typing"])
            ws.close()
            bad = Client.connect(f"ws://127.0.0.1:{srv.server_port}/support/{number}/ws")      # not signed in
            with self.assertRaises(Exception):
                bad.receive(timeout=3)
                bad.receive(timeout=1)
        finally:
            srv.shutdown()


# ====================================================================== 5. file safety
class TestFileSafety(Base):
    def test_builtin_check(self):
        ok = filescan.scan(png(), "image/png")
        self.assertEqual((ok["ok"], ok["engine"]), (True, "built-in"))
        cases = [(filescan.EICAR, "text/csv", "EICAR"), (b"MZ\x90\x00" + b"\x00" * 60, "image/png", "Windows"),
                 (b"\x7fELF\x02", "application/pdf", "Linux"), (b"%PDF-1.4\n/OpenAction << /JS (app.alert(1)) >>", "application/pdf", "JavaScript"),
                 (png() + b"PK\x03\x04" + b"x" * 30 + b"PK\x05\x06" + b"\x00" * 18, "image/png", "archive"),
                 (b"name,price\n<script>alert(1)</script>,1", "text/csv", "program code"),
                 (b"GIF89a....", "image/gif", "not accepted"), (b"\x89PNG\r\n\x1a\n...", "image/jpeg", "not really")]
        for blob, mime, words in cases:
            r = filescan.scan(blob, mime)
            self.assertFalse(r["ok"], words)
            self.assertIn(words, r["reason"])
        self.assertTrue(filescan.scan(png() + b"PK\x03\x04", "image/png")["ok"])          # 4 bytes by chance are fine

    def test_clamav_when_it_is_set(self):
        class FakeClam:
            def __init__(self, answer):
                self.answer, self.sent = answer, b""

            def sendall(self, data):
                self.sent += data

            def recv(self, n):
                a, self.answer = self.answer, b""
                return a

            def close(self):
                pass
        env = {"CLAMAV_HOST": "clamav.internal"}
        clam = FakeClam(b"stream: Win.Test.Fake FOUND\0")
        r = filescan.scan(png(), "image/png", env, connect=lambda addr, t: clam)
        self.assertEqual((r["ok"], r["engine"]), (False, "built-in + ClamAV"))
        self.assertIn("Win.Test.Fake", r["reason"])
        self.assertTrue(clam.sent.startswith(b"zINSTREAM\0"))
        self.assertTrue(clam.sent.endswith(b"\x00\x00\x00\x00"))                        # the end of the stream
        r = filescan.scan(png(), "image/png", env, connect=lambda addr, t: FakeClam(b"stream: OK\0"))
        self.assertTrue(r["ok"])

        def down(addr, t):
            raise OSError("refused")
        r = filescan.scan(png(), "image/png", env, connect=down)
        self.assertEqual((r["ok"], r["engine"]), (True, "built-in (ClamAV did not answer)"))

    def test_help_desk_file_is_checked_and_written_down(self):
        customer = self.s.register("Buyer", "buyer@realmail.local", "9811111199", "Secret123")
        number = self.s.open_support_ticket(customer, "order", "Broken box", "The box was broken, see photo.")
        self.s.add_support_file(customer, number, "box.png", "image/png", png())
        with self.assertRaises(ShopError) as e:
            self.s.add_support_file(customer, number, "bad.pdf", "application/pdf", b"%PDF-1.4 /Launch /JavaScript")
        self.assertIn("safety check", str(e.exception))
        r = self.s.file_scans()
        self.assertEqual((r["total"], r["refused"]), (2, 1))

    def test_every_upload_of_the_site_is_checked(self):
        app = support.make_app(seed=True)
        c = app.test_client()
        support.login(c, "seller@example.com", "Seller@1234")
        tok = support.token(c, "/seller/import")
        r = c.post("/seller/import", data={"csrf_token": tok, "file": (io.BytesIO(b"MZ\x90\x00 program"), "products.csv")},
                   content_type="multipart/form-data")
        self.assertEqual(r.status_code, 302)
        with app.store.db() as conn:
            row = conn.execute("SELECT what, ok, reason FROM file_scans ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual((row[0], row[1]), ("/seller/import", 0))
        self.assertIn("Windows program", row[2])
        self.assertEqual(filescan.sniff(b"\xff\xd8\xff\xe0", "x.png"), "image/jpeg")       # the bytes decide, not the name


# ====================================================================== 6 + 7. search
class TestSearchV10(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = support.make_store(seed=False)
        cls.s.load_catalog()

    def test_words_in_every_alphabet(self):
        self.assertEqual(v10.words("Телефоны и मोबाइल फ़ोन, phone_x 12"), ["телефоны", "и", "मोबाइल", "फ़ोन", "phone", "x"])
        self.assertEqual(v10.stem("shoes"), "shoe")
        self.assertEqual(v10.stem("телефоны"), "телефон")
        self.assertEqual(v10.stem("tv"), "tv")

    def test_search_inside_descriptions(self):
        p = next(x for x in self.s.products() if x.about)
        word = next(w for w in v10.words(" ".join(p.about)) if len(w) > 6 and w not in p.name.lower() + p.tags + p.brand.lower())
        self.assertIn(p.id, [x.id for x in self.s.search(word)])

    def test_words_of_the_same_meaning(self):
        phones = {p.id for p in self.s.search("phone")}
        self.assertTrue(phones)
        self.assertTrue(phones <= {p.id for p in self.s.search("смартфон")})                # Russian word, same products
        self.assertTrue(phones <= {p.id for p in self.s.search("cellphone")})
        admin = self.s.register("Search Admin", "search.admin@realmail.local", "9876500500", "Secret123")
        self.s.make_admin(admin)
        gid = self.s.save_synonyms(admin, None, "Gizmo, phone")
        self.assertTrue(phones <= {p.id for p in self.s.search("gizmo")})
        with self.assertRaises(ShopError):
            self.s.save_synonyms(admin, None, "lonely")
        customer = self.s.register("Customer", "c.search@realmail.local", "9876500501", "Secret123")
        with self.assertRaises(ShopError):
            self.s.save_synonyms(customer, None, "a, b")
        self.s.save_synonyms(admin, gid, "")
        self.assertEqual(self.s.search("gizmo"), [])

    def test_typing_mistakes_in_cyrillic(self):
        p = next(x for x in self.s.products() if "phone" in x.name.lower() or "phone" in x.tags)
        with self.s.db() as conn:
            conn.execute("INSERT INTO product_texts (product_id, lang, name, about, updated_at) VALUES (?, 'ru', ?, ?, ?)",
                         (p.id, "Смартфон Нова", "Хороший экран", now()))
        r = self.s.find_everything(None, "смартфн", "ru", record=False)
        self.assertEqual(r["fixed"], "смартфон")
        self.assertIn(p.id, [x.id for x in r["products"]])
        self.assertIn(p.id, [x.id for x in self.s.search("экран")])                          # inside the translated text

    def test_help_search_by_meaning(self):
        found = self.s.kb_search("I want my money back", limit=3)
        self.assertTrue(found)
        self.assertIn("refund", " ".join(a["question"].lower() for a in found))
        scored = self.s.kb_meaning("reimbursement", limit=3)
        self.assertTrue(scored and "refund" in scored[0][1]["question"].lower())           # a word from the synonym list
        self.assertEqual(self.s.kb_meaning("zzzz qqqq"), [])


# ====================================================================== 8. saved cards
class TestSavedCards(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = support.make_store(seed=False)
        cls.s.load_catalog()

    def order(self, uid, aid):
        p = next(x for x in self.s.products() if x.stock > 5)
        self.s.save_cart(uid, {str(p.id): 1})
        return self.s.place_order(uid, aid, "card")

    def buyer(self, n):
        uid = self.s.register(f"Card Buyer {n}", f"card.buyer{n}@realmail.local", f"98765006{n:02d}", "Secret123")
        return uid, self.s.add_address(uid, dict(ADDR, mobile=f"98765006{n:02d}"))

    def test_save_and_pay_with_one_click(self):
        uid, aid = self.buyer(1)
        n1 = self.order(uid, aid)
        ok, _ = self.s.pay_with_test_card(uid, n1, "4242 4242 4242 4242", "12/40", "123", "Card Buyer", save=True)
        self.assertTrue(ok)
        cards = self.s.saved_cards(uid)
        self.assertEqual([(c["brand"], c["last4"], c["exp_year"]) for c in cards], [("Visa", "4242", 2040)])
        with self.s.db() as conn:
            row = dict(conn.execute("SELECT * FROM saved_cards WHERE user_id = ?", (uid,)).fetchone())
        self.assertNotIn("4242424242424242", json.dumps(row))                             # never the card number
        n2 = self.order(uid, aid)
        self.assertTrue(self.s.pay_with_saved_card(uid, n2, cards[0]["id"]))
        self.assertEqual(self.s.get_order(uid, n2)["payment_status"], "Paid")
        with self.assertRaises(ShopError):
            self.s.pay_with_saved_card(uid, n2, cards[0]["id"])                           # paid once
        other, other_aid = self.buyer(2)
        n3 = self.order(other, other_aid)
        with self.assertRaises(ShopError):
            self.s.pay_with_saved_card(other, n3, cards[0]["id"])                         # not his card
        self.s.pay_with_test_card(uid, self.order(uid, aid), "4242424242424242", "12/40", "123", "Card Buyer", save=True)
        self.assertEqual(len(self.s.saved_cards(uid)), 1)                                 # the same card is kept once

    def test_expired_card_and_remove(self):
        uid, aid = self.buyer(3)
        self.s._save_card(uid, "test", "tcard_old", "Mastercard", "4444", 1, 2020)
        card = self.s.saved_cards(uid)[0]
        self.assertTrue(card["expired"])
        with self.assertRaises(ShopError):
            self.s.pay_with_saved_card(uid, self.order(uid, aid), card["id"])
        self.s.remove_card(uid, card["id"])
        self.assertEqual(self.s.saved_cards(uid), [])
        self.assertEqual([v10.card_brand(n) for n in ("4111", "5555", "2201", "371", "6521", "9999")],
                         ["Visa", "Mastercard", "Mir", "American Express", "RuPay", "Card"])

    def test_stripe_saved_card_pays_off_session(self):
        s = support.make_store(seed=False, env={"STRIPE_SECRET_KEY": "sk_test_abc"})
        s.load_catalog()
        uid = s.register("Stripe Buyer", "stripe.buyer@realmail.local", "9876500700", "Secret123")
        aid = s.add_address(uid, dict(ADDR, mobile="9876500700"))
        p = next(x for x in s.products() if x.stock > 5)
        s.save_cart(uid, {str(p.id): 1})
        number = s.place_order(uid, aid, "card")
        sent = []

        def fake(method, path, data=None):
            sent.append((method, path, data))
            if path == "/checkout/sessions":
                return {"id": "cs_1", "url": "https://checkout.stripe.com/c/cs_1"}
            if path.startswith("/checkout/sessions/cs_1?expand"):
                return {"id": "cs_1", "customer": "cus_9", "metadata": {"save_card": "1", "user": str(uid)},
                        "payment_intent": {"id": "pi_1", "payment_method": {"id": "pm_9", "card": {
                            "brand": "visa", "last4": "4242", "exp_month": 8, "exp_year": 2041}}}}
            if path.startswith("/checkout/sessions/cs_1"):
                return {"id": "cs_1", "client_reference_id": number, "payment_status": "paid", "payment_intent": "pi_1"}
            if path == "/payment_intents":
                return {"id": "pi_2", "status": "succeeded"}
            return {}
        s._stripe = fake
        self.assertTrue(s.start_card_payment(uid, number, "https://shop.example/", save=True).startswith("https://checkout"))
        self.assertEqual(sent[0][2]["payment_intent_data[setup_future_usage]"], "off_session")
        self.assertTrue(s.finish_stripe(number, "cs_1"))
        card = s.saved_cards(uid)[0]
        self.assertEqual((card["gateway"], card["last4"]), ("stripe", "4242"))
        s.save_cart(uid, {str(p.id): 1})
        n2 = s.place_order(uid, aid, "card")
        s.pay_with_saved_card(uid, n2, card["id"])
        method, path, data = sent[-1]
        self.assertEqual((path, data["customer"], data["payment_method"], data["off_session"]),
                         ("/payment_intents", "cus_9", "pm_9", "true"))
        self.assertEqual(s.get_order(uid, n2)["payment_status"], "Paid")


# ====================================================================== 9 + 10. maps and the courier app
class TestArrival(unittest.TestCase):
    def setUp(self):
        self.s = support.make_store(seed=False)

    def test_parcel_arrival_time(self):
        base = {"status": "Out for delivery", "done": False, "courier": {"lat": 28.60, "lng": 77.20},
                "pickup": {"lat": 28.5, "lng": 77.1, "label": "Delhi"}, "drop": {"lat": 28.70, "lng": 77.20}, "road": []}
        at = datetime(2027, 3, 1, 10, 0)
        with mock.patch.object(v9.V9Mixin, "live", return_value=dict(base)):
            d = self.s.live("YC1", None, at)
        km = self.s._km((28.60, 77.20), (28.70, 77.20)) * 1.3
        self.assertAlmostEqual(d["eta"]["km"], round(km, 1))
        self.assertEqual(d["eta"]["minutes"], round(km / 25 * 60 + 3))                   # fixed speed 25 km/h
        self.assertEqual(d["eta"]["at"], (at + timedelta(minutes=d["eta"]["minutes"])).strftime("%H:%M"))
        road = [[28.60, 77.20], [28.65, 77.20], [28.70, 77.20]]
        with mock.patch.object(v9.V9Mixin, "live", return_value=dict(base, road=road)):
            d2 = self.s.live("YC1", None, at)
        self.assertLess(d2["eta"]["km"], d["eta"]["km"])                                 # along the road, not x 1.3
        with mock.patch.object(v9.V9Mixin, "live", return_value=dict(base, done=True)):
            self.assertIsNone(self.s.live("YC1", None, at)["eta"])
        with mock.patch.object(v9.V9Mixin, "live", return_value=dict(base, status="Assigned")):
            self.assertEqual(self.s.live("YC1", None, at)["eta"]["to"], "pickup")

    def test_trip_arrival_time(self):
        booking = {"arrive_utc": "2027-03-01 12:00:00", "depart_utc": "2027-03-01 10:00:00", "delay": 10,
                   "arrive_local": "2027-03-01 17:30:00"}
        trip = {"done": False, "status": "On the way", "source": "timetable", "courier": {"lat": 0, "lng": 0},
                "pickup": {"lat": 28.6, "lng": 77.2}, "drop": {"lat": 30.7, "lng": 76.8}}
        with mock.patch.object(v9.V9Mixin, "trip_live", return_value=dict(trip)), \
                mock.patch.object(self.s, "get_booking", return_value=booking):
            d = self.s.trip_live("PNR1", 1, at=datetime(2027, 3, 1, 11, 0))
        self.assertEqual((d["eta"]["at"], d["eta"]["late"], d["eta"]["basis"]), ("17:40", 10, "timetable"))
        live = dict(trip, source="operator", courier={"lat": 28.6, "lng": 77.2})       # still at the start after 1 hour
        with mock.patch.object(v9.V9Mixin, "trip_live", return_value=live), \
                mock.patch.object(self.s, "get_booking", return_value=booking):
            d = self.s.trip_live("PNR1", 1, at=datetime(2027, 3, 1, 11, 10))
        self.assertEqual(d["eta"]["basis"], "operator")
        self.assertGreater(d["eta"]["late"], 60)
        with mock.patch.object(v9.V9Mixin, "trip_live", return_value=dict(trip, status="Booked")), \
                mock.patch.object(self.s, "get_booking", return_value=booking):
            self.assertIsNone(self.s.trip_live("PNR1", 1)["eta"])                         # not before the trip starts

    def test_courier_steps_without_network_are_used_once(self):
        self.assertTrue(self.s.courier_offline_step(1, "q-abc12345", "YC1", "pickup", "2027-03-01 10:00:00"))
        self.assertFalse(self.s.courier_offline_step(1, "q-abc12345", "YC1", "pickup", "2027-03-01 10:00:00"))
        with self.assertRaises(ShopError):
            self.s.courier_offline_step(1, "x", "YC1", "pickup", "")
        self.s.courier_offline_result("q-abc12345", "Picked up. Drive safely!")
        self.assertEqual(self.s.courier_offline_steps(1)[0]["result"], "Picked up. Drive safely!")
        js = Path(os.path.join(ROOT, "static", "v10.js")).read_text(encoding="utf-8")
        self.assertIn("offline_id", js)
        job = Path(os.path.join(ROOT, "templates", "driver", "job.html")).read_text(encoding="utf-8")
        self.assertEqual(job.count("data-offline="), 4)


# ====================================================================== 11-14. people
class TestPeople(Base):
    def next_monday(self):
        d = date.today() + timedelta(days=1)
        return d + timedelta(days=(7 - d.weekday()) % 7)

    def test_working_time_rules(self):
        sid, uid = self.worker(self.ambala, "hub", kind="hub")
        day = self.next_monday()
        with self.assertRaises(ShopError) as e:
            self.s.plan_shift(self.admin, sid, day.isoformat(), "07:00", "19:00")         # 12 h, India allows 10
        self.assertIn("10 h a day", str(e.exception))
        self.s.plan_shift(self.admin, sid, day.isoformat(), "09:00", "17:00")
        with self.assertRaises(ShopError) as e:                                          # 17:00 -> 01:00 = 8 h of rest
            self.s.plan_shift(self.admin, sid, (day + timedelta(days=1)).isoformat(), "01:00", "08:00")
        self.assertIn("rest", str(e.exception))
        with self.assertRaises(ShopError) as e:                                          # 7 x 9.5 h = 66.5 h > 60
            self.s.plan_shift(self.admin, sid, day.isoformat(), "08:00", "17:30", repeat_days=7)
        self.assertIn("in that week", str(e.exception))
        self.s.save_work_rule(self.admin, "IN", 10, 70, 11, "changed for the test")
        self.assertEqual(self.s.plan_shift(self.admin, sid, day.isoformat(), "08:00", "17:30", repeat_days=7), 7)
        self.assertIn("RW", {r["country"] for r in self.s.work_rules()})
        _, cust = self.worker(self.ambala, "hub", kind="hub")
        with self.assertRaises(ShopError):
            self.s.save_work_rule(cust, "IN", 24, 100, 0)                                # a worker may not change rules
        with self.assertRaises(ShopError):
            self.s.save_work_rule(self.admin, "India", 8, 40, 11)

    def test_swap_follows_the_rules(self):
        a_sid, a_uid = self.worker(self.ambala, "hub", kind="hub")
        b_sid, b_uid = self.worker(self.ambala, "hub", kind="hub")
        day = self.next_monday()
        self.s.plan_shift(self.admin, a_sid, (day + timedelta(days=1)).isoformat(), "06:00", "14:00")
        self.s.plan_shift(self.admin, b_sid, day.isoformat(), "14:00", "23:30")
        with self.s.db() as conn:
            rota = conn.execute("SELECT id FROM staff_rota WHERE staff_id = ?", (a_sid,)).fetchone()[0]
        with self.assertRaises(ShopError) as e:                                          # 23:30 -> 06:00: 6.5 h rest
            self.s.offer_swap(a_uid, rota, b_sid)
        self.assertIn("working-time rule", str(e.exception))

    def test_first_days_by_job(self):
        sid, uid = self.worker(self.ambala, "courier", kind="courier")
        ob = self.s.onboarding_of(sid)
        keys = [i["key"] for i in ob["items"]]
        self.assertIn("courier:kit", keys)
        self.assertEqual(ob["role"], "courier")
        self.assertEqual(len(keys), len(v9.ONBOARDING) + len(v10.ROLE_ONBOARDING["courier"]))
        self.s.tick_onboarding(uid, sid, "courier:kit")
        self.assertTrue(next(i for i in self.s.onboarding_of(sid)["items"] if i["key"] == "courier:kit")["done"])
        hub_sid, hub_uid = self.worker(self.ambala, "hub", kind="hub")
        with self.assertRaises(ShopError):
            self.s.tick_onboarding(hub_uid, sid, "courier:kit")                         # not his checklist
        self.assertNotIn("courier:kit", [i["key"] for i in self.s.onboarding_of(hub_sid)["items"]])

    def test_holidays_from_the_official_calendar(self):
        answer = [{"date": "2027-05-07", "localName": "परीक्षा दिवस", "name": "Test Day", "global": True, "types": ["Public"]},
                  {"date": "2027-08-15", "localName": "Independence Day", "name": "Independence Day", "global": True, "types": ["Public"]},
                  {"date": "2027-03-03", "localName": "Local fair", "name": "Local fair", "global": False, "types": ["Public"]},
                  {"date": "2027-06-01", "localName": "Bank day", "name": "Bank day", "global": True, "types": ["Bank"]}]
        self.s.save_holiday(self.admin, "IN", "2027-08-15", "Independence Day (our name)")
        self.s.http = FakeHTTP({"https://date.nager.at/api/v3/PublicHolidays/2027/IN": answer})
        r = self.s.import_holidays(self.admin, "in", 2027)
        self.assertEqual((r["added"], r["skipped"]), (1, 3))
        with self.s.db() as conn:
            rows = {x[0]: x[1] for x in conn.execute("SELECT day, name FROM public_holidays WHERE country = 'IN' AND day LIKE '2027-%'")}
        self.assertEqual(rows["2027-05-07"], "Test Day (परीक्षा दिवस)")
        self.assertEqual(rows["2027-08-15"], "Independence Day (our name)")             # a manager's change is kept
        import urllib.error
        self.s.http = FakeHTTP({"https://date.nager.at": urllib.error.HTTPError("u", 404, "nf", {}, None)})
        with self.assertRaises(ShopError) as e:
            self.s.import_holidays(self.admin, "XX", 2027)
        self.assertIn("no holidays", str(e.exception))
        _, worker = self.worker(self.ambala, "hub", kind="hub")
        with self.assertRaises(ShopError):
            self.s.import_holidays(worker, "IN", 2027)

    def test_photo_on_the_clock_in_screen(self):
        sid, uid = self.worker(self.ambala, "hub", kind="hub")
        self.assertFalse(self.s.save_staff_photo(uid, sid, png(), "image/png"))           # no face in a plain picture
        self.assertTrue(self.s.staff_photo(sid).startswith(b"\xff\xd8"))                  # kept as a small JPEG
        with self.assertRaises(ShopError):
            self.s.save_staff_photo(uid, sid, b"MZ\x90\x00", "image/png")
        other_sid, other_uid = self.worker(self.kigali, "hub", kind="hub")
        with self.assertRaises(ShopError):
            self.s.save_staff_photo(other_uid, sid, png(), "image/png")                   # not his photo
        with self.s.db() as conn:
            conn.execute("INSERT INTO staff_shifts (staff_id, office_id, start_at, in_proof) VALUES (?, ?, ?, 'code')",
                         (sid, self.ambala, now()))
        seen = self.s.recent_clock_ins(self.ambala)
        self.assertEqual((seen[0]["staff_id"], seen[0]["photo"], seen[0]["name"]), (sid, True, "Worker"))


# ====================================================================== 15 + 16. sellers and content
class TestSellersAndContent(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = support.make_store(seed=True)
        cls.shop = cls.s.seller_of(cls.s.find_user("seller@example.com")["id"])

    def mine(self):
        with self.s.db() as conn:
            r = conn.execute("SELECT slug FROM products WHERE seller_id = ? AND approved = 1 ORDER BY id LIMIT 1",
                             (self.shop["id"],)).fetchone()
        return self.s.get_product(slug=r[0])

    def test_csv_changes_price_and_stock_at_once(self):
        p = self.mine()
        r = self.s.import_products_csv(self.shop["id"], f"slug,price,mrp,stock\n{p.slug},{p.price / 100 - 1:.0f},{p.mrp / 100:.0f},17\n")
        self.assertEqual((r["updated"], r["added"], r["errors"]), (1, 0, []))
        q = self.s.get_product(slug=p.slug)
        self.assertEqual((q.stock, q.approved, q.price), (17, 1, round(p.price / 100 - 1) * 100))
        self.assertEqual(self.s.product_paise("1.005"), 101)
        with self.assertRaises(ValueError):
            self.s.product_paise("NaN")
        with self.s.db() as conn:
            conn.execute("INSERT INTO listing_details(product_id,sku,length_cm,width_cm) VALUES(?,?,?,?) "
                         "ON CONFLICT(product_id) DO UPDATE SET sku=excluded.sku,length_cm=excluded.length_cm,"
                         "width_cm=excluded.width_cm", (p.id, "book-42", 31, 22))
        r = self.s.import_products_csv(self.shop["id"], f"slug,name\n{p.slug},A completely new name\nnot-mine-at-all,x\n")
        self.assertEqual(r["updated"], 1)
        self.assertEqual([n for n, _ in r["errors"]], [3])
        q = self.s.get_product(slug=p.slug)
        self.assertEqual((q.name, q.approved), ("A completely new name", 0))              # text change: checked again
        details = self.s.listing_details(q.id)
        self.assertEqual((details["sku"], details["length_cm"], details["width_cm"]), ("book-42", 31, 22))
        self.assertEqual(q.specs, p.specs)                                                # nothing else was lost
        self.s.approve_product(q.id)

    def test_picture_by_link(self):
        p = self.mine()
        self.s.url_fetcher = lambda url: ("image/png", png((10, 200, 10), (300, 300)))
        try:
            r = self.s.import_products_csv(self.shop["id"], f"slug,image_url\n{p.slug},https://pics.example/a.png\n")
            self.assertEqual((r["pictures"], r["errors"]), (1, []))
            self.assertTrue(self.s.media(f"products/{p.slug}-1.jpg"))
            self.s.url_fetcher = lambda url: ("text/html", b"<html>")
            r = self.s.import_products_csv(self.shop["id"], f"slug,image_url\n{p.slug},https://pics.example/b\n")
            self.assertIn("not a JPG", r["errors"][0][1])
        finally:
            self.s.url_fetcher = None
        for bad in ("http://pics.example/a.png", "https://127.0.0.1/a.png", "https://user:pw@pics.example/a.png",
                    "https://pics.example:8443/a.png", "https://localhost/a.png", "https://169.254.169.254/latest/meta-data"):
            with self.assertRaises(ShopError):
                v10.safe_fetch(bad)

    def test_csv_is_checked_for_code(self):
        with self.assertRaises(ShopError):
            self.s.import_products_csv(self.shop["id"], "name,brand\n<script>alert(1)</script>,x\n")

    def test_questions_and_answers(self):
        p = self.mine()
        buyer = self.s.register("Asking Buyer", "asking.buyer@realmail.local", "9876500800", "Secret123")
        before = len(self.s.product_questions(p.id))                                      # the demo has some answers
        qid = self.s.ask_question(buyer, p.id, "Is this waterproof in heavy rain?")
        for bad in ("short", "Write me at someone@mail.example please", "See https://spam.example now please"):
            with self.assertRaises(ShopError):
                self.s.ask_question(buyer, p.id, bad)
        self.assertEqual(len(self.s.product_questions(p.id)), before)                     # strangers: not before the answer
        self.assertEqual(len(self.s.product_questions(p.id, buyer)), before + 1)          # the asker sees it waiting
        stranger = self.s.register("Stranger", "stranger.q@realmail.local", "9876500801", "Secret123")
        with self.assertRaises(ShopError):
            self.s.answer_question(stranger, qid, "Yes")
        owner = self.s.find_user("seller@example.com")["id"]
        self.assertIn(qid, [q["id"] for q in self.s.questions_to_answer(owner)])
        self.s.answer_question(owner, qid, "Yes, it is waterproof.")
        shown = next(q for q in self.s.product_questions(p.id) if q["id"] == qid)
        self.assertEqual((shown["answer"], shown["asker"]), ("Yes, it is waterproof.", "Asking B."))
        for i in range(4):
            self.s.ask_question(buyer, p.id, f"Another long question number {i}?")
        with self.assertRaises(ShopError):
            self.s.ask_question(buyer, p.id, "One question too many today?")
        last = self.s.questions_to_answer(owner)[-1]
        self.s.answer_question(owner, last["id"], "", hide=True)
        self.assertNotIn(last["id"], [q["id"] for q in self.s.product_questions(p.id, buyer)])

    def test_price_and_stock_alerts(self):
        p = self.mine()
        buyer = self.s.register("Alert Buyer", "alert.buyer@realmail.local", "9876500802", "Secret123")
        self.s.watch_product(buyer, p.id, "price")
        with self.assertRaises(ShopError):
            self.s.watch_product(buyer, p.id, "stock")                                    # it is in stock now
        with self.s.db() as conn:
            conn.execute("UPDATE products SET stock = 0 WHERE id = ?", (p.id,))
        self.s.watch_product(buyer, p.id, "stock")
        self.assertEqual(self.s.check_watches(), 0)
        with self.s.db() as conn:
            conn.execute("UPDATE products SET stock = 4, price = price - 100 WHERE id = ?", (p.id,))
        self.assertEqual(self.s.check_watches(), 2)
        self.assertEqual(self.s.check_watches(), 0)                                       # each alert once
        with self.s.db() as conn:
            subj = [r[0] for r in conn.execute("SELECT subject FROM notifications WHERE user_id = ?", (buyer,))]
        self.assertTrue(any(x.startswith("Price drop") for x in subj) and any(x.startswith("Back in stock") for x in subj))

    def test_cart_reminder_once(self):
        p = self.mine()
        buyer = self.s.register("Cart Buyer", "cart.buyer@realmail.local", "9876500803", "Secret123")
        self.s.save_cart(buyer, {str(p.id): 2})
        self.assertEqual(self.s.remind_carts(), 0)                                        # too early
        later = datetime.now() + timedelta(hours=25)
        self.assertGreaterEqual(self.s.remind_carts(at=later), 1)
        self.assertEqual(self.s.remind_carts(at=later), 0)                                # once per cart
        with self.s.db() as conn:
            subj = [r[0] for r in conn.execute("SELECT subject FROM notifications WHERE user_id = ?", (buyer,))]
        self.assertEqual(subj.count("You left 2 items in your cart"), 1)
        self.s.save_cart(buyer, {})
        with self.s.db() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM cart_touch WHERE user_id = ?", (buyer,)).fetchone())

    def test_invite_a_friend(self):
        inviter = self.s.register("Inviting Person", "inviting.person@realmail.local", "9876500804", "Secret123")
        code = self.s.referral_code(inviter)
        self.assertEqual(code, self.s.referral_code(inviter))
        self.assertTrue(code.startswith("INVITI"))
        friend = self.s.register("New Friend", "new.friend@realmail.local", "9876500805", "Secret123")
        self.assertFalse(self.s.use_referral(inviter, code))                              # not oneself
        self.assertTrue(self.s.use_referral(friend, code.lower()))
        self.assertFalse(self.s.use_referral(friend, code))                               # once
        self.assertEqual(self.s.reward_referrals(), 0)                                    # no paid order yet
        aid = self.s.add_address(friend, dict(ADDR, mobile="9876500805"))
        p = self.mine()
        self.s.save_cart(friend, {str(p.id): 1})
        number = self.s.place_order(friend, aid, "card")
        self.s.pay_with_test_card(friend, number, "4242424242424242", "12/40", "123", "New Friend")
        self.assertEqual(self.s.reward_referrals(), 1)
        self.assertEqual(self.s.referrals_of(inviter)[0]["name"], "New")
        with self.s.db() as conn:
            pts = conn.execute("SELECT COALESCE(SUM(points), 0) FROM points_ledger WHERE reason = 'Invite a friend'").fetchone()[0]
        self.assertEqual(pts, 2 * self.s.REFERRAL_POINTS)


class TestDraftReview(Base):
    def test_second_person_approves(self):
        _, editor = self.worker(self.india, "", abilities=["site.manage"])
        self.assertTrue(self.s.can(editor, "site.manage"))
        self.assertTrue(self.s.two_person_rule())
        self.s.save_site_page(self.admin, "terms", "en", "Terms", "The terms of today.")
        self.s.save_page_draft(editor, "terms", "en", "Terms", "The terms of next month.")
        with self.assertRaises(ShopError):
            self.s.publish_page_draft(editor, "terms", "en")                              # nobody checked it yet
        with self.assertRaises(ShopError):
            self.s.review_draft(editor, "terms", "en", True)                              # not the own draft
        with self.assertRaises(ShopError):
            self.s.review_draft(self.admin, "terms", "en", False, "")                     # sending back needs a note
        self.s.review_draft(self.admin, "terms", "en", False, "Please add the date.")
        self.assertEqual(self.s.draft_review("terms", "en")["status"], "Changes")
        self.s.save_page_draft(editor, "terms", "en", "Terms", "The terms of 1 May.")      # a new draft: checked again
        self.assertEqual(self.s.draft_review("terms", "en")["status"], "Waiting")
        self.s.review_draft(self.admin, "terms", "en", True)
        self.s.publish_page_draft(editor, "terms", "en")
        self.assertEqual(self.s.site_page("terms")["body"], "The terms of 1 May.")

    def test_planned_draft_waits_for_the_check(self):
        _, editor = self.worker(self.india, "", abilities=["site.manage"])
        self.s.save_site_page(self.admin, "terms", "en", "Terms", "The terms of today.")
        when = (datetime.now() + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
        self.s.save_page_draft(editor, "terms", "en", "Terms", "The planned terms.", when)
        later = datetime.now() + timedelta(hours=2)
        self.assertEqual(self.s.publish_due_pages(at=later), 0)
        self.s.review_draft(self.admin, "terms", "en", True)
        self.assertEqual(self.s.publish_due_pages(at=later), 1)

    def test_one_editor_publishes_alone_and_gallery(self):
        self.assertFalse(self.s.two_person_rule())
        self.s.save_site_page(self.admin, "terms", "en", "Terms", "The terms of today.")
        self.s.save_page_draft(self.admin, "terms", "en", "Terms", "Shown: ![x](/img/site/pic-used.jpg)")
        self.s.publish_page_draft(self.admin, "terms", "en")
        self.s.save_media("site/pic-used.jpg", "image/jpeg", b"\xff\xd8\xff used")
        self.s.save_media("site/pic-free.jpg", "image/jpeg", b"\xff\xd8\xff free")
        pics = {p["name"]: p["used"] for p in self.s.gallery()}
        self.assertEqual(pics, {"site/pic-used.jpg": True, "site/pic-free.jpg": False})
        with self.assertRaises(ShopError):
            self.s.delete_picture(self.admin, "site/pic-used.jpg")
        with self.assertRaises(ShopError):
            self.s.delete_picture(self.admin, "products/x-1.jpg")
        self.s.delete_picture(self.admin, "site/pic-free.jpg")
        self.assertEqual([p["name"] for p in self.s.gallery()], ["site/pic-used.jpg"])


# ====================================================================== 17-19. quality
class TestQualityV10(unittest.TestCase):
    def setUp(self):
        self.s = support.make_store(seed=False)

    def test_restore_test(self):
        self.s.load_catalog()
        bid, blob = self.s.save_backup("auto", "v10 test")
        res = self.s.check_backup(bid, blob)
        self.assertTrue(res["ok"], res["note"])
        if self.s.database.is_postgres:
            self.assertIn("PostgreSQL", res["note"])
            with self.s.db() as conn:
                left = conn.execute("SELECT COUNT(*) FROM information_schema.schemata WHERE schema_name LIKE 'yo_restore_%'").fetchone()[0]
            self.assertEqual(left, 0)                                                     # the temporary schema is gone
        self.assertEqual(set(v10.V10_TABLES) - set(self.s.unpack(blob)["tables"]), set())

    def test_servers_on_the_status_page(self):
        self.s.env = dict(self.s.env, FLY_MACHINE_ID="m-one", FLY_REGION="ams")
        self.s.machine_beat()
        self.s.env = dict(self.s.env, FLY_MACHINE_ID="m-two", FLY_REGION="sin")
        self.s.machine_beat()
        parts = {p["part"]: p for p in self.s.system_status()}
        self.assertIn("2 answered", parts["Servers"]["note"])
        self.assertEqual({m["version"] for m in self.s.machines()}, {self.s.release_version})
        self.assertIn("ams, sin", parts["Servers"]["note"])
        self.assertRegex(parts["Release"]["note"], r"^Version \d+\.\d+$")          # the newest release (2.1 now)
        with self.s.db() as conn:
            conn.execute("UPDATE machine_beats SET last_seen = '2000-01-01 00:00:00' WHERE machine = 'm-two'")
        self.assertEqual([m["alive"] for m in self.s.machines()], [True, False])

    def test_limits_per_network(self):
        n, _ = v9.LIMITS["login"]
        for i in range(n * v10.NET_TIMES):
            self.assertTrue(self.s.rate_ok("login", f"203.0.113.{i % 200}") or i % 200 >= n, i)
        self.assertFalse(self.s.rate_ok("login", "203.0.113.250"))                         # a fresh address, same network
        self.assertTrue(self.s.rate_ok("login", "198.51.100.1"))
        self.assertIn("login (network)", self.s.rate_report()["by"])

    def test_release_check_runs_before_deploy(self):
        wf = Path(os.path.join(ROOT, ".github", "workflows", "fly-deploy.yml")).read_text(encoding="utf-8")
        self.assertIn("release_check.py", wf)
        self.assertLess(wf.index("release_check.py"), wf.index("flyctl deploy"))
        self.assertIn("flask-sock", Path(os.path.join(ROOT, "requirements.txt")).read_text(encoding="utf-8"))


class TestPagesV10(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = support.make_app(seed=True)
        cls.s = cls.app.store

    def test_security_headers(self):
        c = self.app.test_client()
        r = c.get("/login")
        csp = r.headers["Content-Security-Policy"]
        nonce = re.search(r"'nonce-([^']+)'", csp).group(1)
        page = r.get_data(as_text=True)
        scripts = re.findall(r"<script\b[^>]*>", page)
        self.assertTrue(scripts)
        self.assertTrue(all(f'nonce="{nonce}"' in t for t in scripts))
        handler = "const p=document.getElementById('password');p.type=p.type==='password'?'text':'password';" \
                  "this.textContent=p.type==='password'?'Show':'Hide'"
        self.assertIn("'sha256-" + base64.b64encode(hashlib.sha256(handler.encode()).digest()).decode() + "'", csp)
        for part in ("default-src 'self'", "frame-ancestors 'none'", "object-src 'none'"):
            self.assertIn(part, csp)
        self.assertNotEqual(nonce, re.search(r"'nonce-([^']+)'", c.get("/login").headers["Content-Security-Policy"]).group(1))
        for root, _, files in os.walk(os.path.join(ROOT, "templates")):
            for f in files:
                text = Path(os.path.join(root, f)).read_text(encoding="utf-8")
                self.assertFalse(re.search(r'\son[a-z]+="[^"]*\{\{', text), f)        # handlers stay fixed text

    def test_text_is_compressed(self):
        c = self.app.test_client()
        r = c.get("/", headers={"Accept-Encoding": "gzip, br"})
        self.assertEqual(r.headers.get("Content-Encoding"), "gzip")
        import gzip
        self.assertIn("Yo Delivery", gzip.decompress(r.data).decode())
        self.assertIn("Accept-Encoding", r.headers["Vary"])
        r = c.get("/static/images/favicon.png", headers={"Accept-Encoding": "gzip"})
        self.addCleanup(r.close)
        self.assertIsNone(r.headers.get("Content-Encoding"))                              # pictures as they are
        self.assertIsNone(c.get("/").headers.get("Content-Encoding"))

    def test_dark_look(self):
        c = self.app.test_client()
        self.assertIn('data-theme="auto"', c.get("/").get_data(as_text=True))
        c.get("/theme/dark")
        self.assertIn('data-theme="dark"', c.get("/").get_data(as_text=True))
        css = Path(os.path.join(ROOT, "static", "dark.css")).read_text(encoding="utf-8")
        self.assertIn("body[data-theme=dark]", css)
        self.assertIn("prefers-color-scheme: dark", css)
        c.get("/theme/auto")
        self.assertIn('data-theme="auto"', c.get("/").get_data(as_text=True))

    def test_every_look_is_readable(self):
        """Light on a dark device: typed text must stay dark. Dark: bars and banners stay dark, text gets light."""
        c = self.app.test_client()
        for look, scheme in (("light", "only light"), ("dark", "dark"), ("auto", "light dark")):
            c.get(f"/theme/{look}")
            for url in ("/", "/login"):
                self.assertIn(f'<meta name="color-scheme" content="{scheme}">', c.get(url).get_data(as_text=True), (look, url))
        css = Path(os.path.join(ROOT, "static", "dark.css")).read_text(encoding="utf-8")
        self.assertIn("body[data-theme=light], body[data-theme=light] * { color-scheme: only light; }", css)
        fields = Path(os.path.join(ROOT, "static", "v10.css")).read_text(encoding="utf-8")
        self.assertIn("-webkit-text-fill-color: currentColor", fields)                    # typed text never takes the
        self.assertRegex(css, r"body\[data-theme=dark\] :where\(input[^{]*\{ color: #[0-9a-f]{6}")  # browser's colour
        self.assertNotRegex(fields, r"(?m)^\.pill\b")                                   # the banner label keeps its look
        self.assertNotIn("var(--#", css)                                                  # a broken colour
        dark_vars = re.search(r"body\[data-theme=dark\] \{([^}]*)\}", css).group(1)
        self.assertNotIn("--navy", dark_vars)                                             # the navy bar stays navy
        self.assertNotIn(".btn-yellow { color", css)                                      # dark text on yellow stays
        self.assertIn('[style*="background:#f8fafc"]', css)                               # inline light boxes too

    def test_new_pages_open(self):
        c = self.app.test_client()
        support.login(c, "demo@example.com", "Demo@1234")
        for url in ("/account/sign-in", "/account/devices", "/account/cards", "/account/invite"):
            self.assertEqual(c.get(url).status_code, 200, url)
        a = self.app.test_client()
        support.login(a, "admin@example.com", "Admin@1234")
        for url in ("/admin/site/synonyms", "/admin/site/reviews", "/admin/site/gallery", "/admin/monitor/files",
                    "/admin/staff/work-rules", "/admin/couriers/offline", "/seller/questions"):
            self.assertEqual(a.get(url).status_code, 200, url)
        self.assertEqual(c.get("/admin/site/synonyms").status_code in (302, 403), True)
        p = self.s.products()[0]
        page = c.get(f"/p/{p.slug}").get_data(as_text=True)
        self.assertIn('id="questions"', page)
        self.assertTrue("Tell me when the price drops" in page or "Price alert is on" in page)

    def test_referral_link_gives_points_later(self):
        c = self.app.test_client()
        inviter = self.s.find_user("demo@example.com")["id"]
        code = self.s.referral_code(inviter)
        c.get(f"/r/{code}")
        tok = support.token(c, "/signup")
        c.post("/signup", data={"csrf_token": tok, "name": "Invited Person", "country": "IN", "mobile": "9876500900",
                                "email": "invited.person@realmail.local", "password": "Secret123", "password2": "Secret123"})
        uid = self.s.find_user("invited.person@realmail.local")["id"]
        with self.s.db() as conn:
            row = conn.execute("SELECT inviter_id FROM referral_uses WHERE invitee_id = ?", (uid,)).fetchone()
        self.assertEqual(row[0], inviter)


if __name__ == "__main__":
    unittest.main()


class TestDemoV10(unittest.TestCase):
    def test_demo_content(self):
        s = support.make_store(seed=True)
        uid = s.find_user("demo@example.com")["id"]
        self.assertEqual(len(s.sessions_of(uid)), 2)
        self.assertEqual(s.saved_cards(uid)[0]["label"], "Visa •••• 4242")
        self.assertTrue(s.watches_of(uid))
        self.assertEqual(len(s.referrals_of(uid)), 1)
        with s.db() as conn:
            q = conn.execute("SELECT COUNT(*), SUM(CASE WHEN status = 'Answered' THEN 1 ELSE 0 END) FROM product_questions").fetchone()
            photos = conn.execute("SELECT COUNT(*) FROM staff_photos").fetchone()[0]
            emails = [r[0] for r in conn.execute("SELECT email FROM users")]
        self.assertEqual((q[0], q[1]), (4, 3))
        self.assertEqual(photos, 4)
        self.assertTrue(s.file_scans()["refused"] >= 2)
        self.assertEqual(sorted(p["used"] for p in s.gallery()), [False, True])
        self.assertTrue(all(e.endswith(".example") or e.endswith("example.com") or e.endswith(".local") for e in emails))
        import demo_v10
        self.assertFalse(demo_v10.ensure_v10(s))                                          # only once


class TestApplePost(unittest.TestCase):
    def test_apple_post_goes_on_as_a_get_of_this_site(self):
        app = support.make_app(seed=False)
        c = app.test_client()
        r = c.post("/auth/apple/callback", data={"code": "c1", "state": "s1", "user": '{"name": {"firstName": "A"}}'})
        self.assertEqual(r.status_code, 303)                                              # no CSRF token needed here
        self.assertIn("/auth/apple/callback?code=c1&state=s1", r.headers["Location"])
        r = c.get(r.headers["Location"])
        self.assertEqual(r.headers["Location"], "/login")                                  # no saved state: refused
