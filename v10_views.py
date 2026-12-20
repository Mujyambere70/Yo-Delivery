"""
v10_views.py - version 1.10 pages:

    /auth/<provider>, /auth/<provider>/callback, /auth/complete      Google, Microsoft, Apple, Facebook, Yandex, GitHub
    /passkeys/...                       passkeys (WebAuthn): add one, sign in with one
    /account/sign-in, /account/devices, /account/cards, /account/invite, /r/<code>
    /support/<n>/ws                     the help-desk chat over a WebSocket (the 5-second check stays as fallback)
    /p/<slug>/watch, /p/<slug>/ask      price and stock alerts; questions about a product
    /seller/questions                   answers of the seller
    /driver/offline                     steps the courier did without network
    /admin/site/synonyms, /admin/site/reviews, /admin/site/gallery, /admin/monitor/files, /admin/staff/work-rules
    /staff/photo, /staff/photo/<id>     the photo of a worker for the clock-in screen
Also: a Content-Security-Policy with a nonce for every script, gzip for text answers, the dark look.
"""

import logging
import gzip
import hashlib
import base64
import html
import json
import os
import re
import secrets
import time

from flask import Response, abort, flash, g, jsonify, redirect, render_template, request, session, url_for
from jinja2 import BaseLoader

import sso
import world
from core import ShopError

WS_MAX = 6                         # WebSocket chats at the same time per process (each keeps one thread busy)
_ws_open = [0]


# ------------------------------------------------------------------ CSP: a nonce on every <script> of our templates
class NonceLoader(BaseLoader):
    """Adds nonce="{{ csp_nonce() }}" to each <script> tag written in a template - never to text of the database,
    so a script that somebody manages to put into a page still cannot run."""

    def __init__(self, inner):
        self.inner = inner

    def get_source(self, environment, template):
        src, filename, uptodate = self.inner.get_source(environment, template)
        return re.sub(r"<script(?=[\s>])", '<script nonce="{{ csp_nonce() }}"', src), filename, uptodate

    def list_templates(self):
        return self.inner.list_templates()


def handler_hashes(folder):
    """'sha256-...' of every inline event handler (onclick="...") in the templates, for 'unsafe-hashes'."""
    found = set()
    for root, _, files in os.walk(folder):
        for name in files:
            if name.endswith(".html"):
                with open(os.path.join(root, name), encoding="utf-8") as f:
                    for m in re.finditer(r'\son[a-z]+="([^"]*)"', f.read()):
                        if "{{" not in m.group(1):
                            found.add(html.unescape(m.group(1)))
    return sorted("'sha256-" + base64.b64encode(hashlib.sha256(v.encode()).digest()).decode() + "'" for v in found)


class Gzip:
    """WSGI middleware: text answers over 1 KB are sent compressed when the browser accepts it."""
    TYPES = ("text/html", "text/css", "application/javascript", "text/javascript", "application/json", "image/svg+xml",
             "text/plain", "application/manifest+json")

    def __init__(self, wsgi):
        self.wsgi = wsgi

    def __call__(self, environ, start_response):
        if "gzip" not in environ.get("HTTP_ACCEPT_ENCODING", "") or environ.get("HTTP_UPGRADE"):
            return self.wsgi(environ, start_response)
        held = {}

        def catch(status, headers, exc_info=None):
            h = {k.lower(): v for k, v in headers}
            mime = h.get("content-type", "").split(";")[0].strip()
            if mime in self.TYPES and "content-encoding" not in h and status[:3] == "200":
                held.update(status=status, headers=headers, exc_info=exc_info, parts=[])
                return held["parts"].append
            return start_response(status, headers, exc_info)       # pictures, files, redirects: as they are
        body_iter = self.wsgi(environ, catch)
        if not held:
            return body_iter
        try:
            body = b"".join(held["parts"]) + b"".join(body_iter)
        finally:
            if hasattr(body_iter, "close"):
                body_iter.close()
        headers = [(k, v) for k, v in held["headers"] if k.lower() != "content-length"]
        if len(body) >= 1024:
            body = gzip.compress(body, 6)
            vary = [v for k, v in headers if k.lower() == "vary"]
            headers = [(k, v) for k, v in headers if k.lower() != "vary"]
            headers += [("Content-Encoding", "gzip"), ("Vary", ", ".join(vary + ["Accept-Encoding"]))]
        headers.append(("Content-Length", str(len(body))))
        start_response(held["status"], headers, held["exc_info"])
        return [body]


def register(app, store, h):

    def ip():
        return (request.access_route or [request.remote_addr or ""])[0].strip() or "?"

    def who():
        return f"u{h.user_id()}" if h.user_id() else ip()

    # ================================================================ security headers, gzip, nonce
    app.jinja_env.loader = NonceLoader(app.jinja_loader)
    hashes = " ".join(handler_hashes(app.template_folder if os.path.isabs(app.template_folder)
                                     else os.path.join(app.root_path, app.template_folder)))
    app.wsgi_app = Gzip(app.wsgi_app)

    def csp_nonce():
        if not hasattr(g, "csp_nonce"):
            g.csp_nonce = secrets.token_urlsafe(16)
        return g.csp_nonce

    app.jinja_env.globals.update(
        csp_nonce=csp_nonce, sso_buttons=store.sso_providers, saved_cards=lambda: store.saved_cards(h.user_id()) if h.user_id() else [],
        product_questions=lambda pid: store.product_questions(pid, h.user_id()),
        my_watches=lambda pid: {w["kind"] for w in store.watches_of(h.user_id(), pid)} if h.user_id() else set(),
        staff_photo_on=lambda sid: store.staff_photo(sid) is not None, ws_on=bool(_sock()),
        draft_review=store.draft_review, two_person_rule=store.two_person_rule, theme=lambda: request.cookies.get("theme", ""))

    @app.after_request
    def csp(resp):
        if resp.mimetype == "text/html":
            nonce = getattr(g, "csp_nonce", None) or csp_nonce()
            wasm = " 'wasm-unsafe-eval'" if request.endpoint in {"driver_job", "seller_product_new", "seller_product_edit", "courier_book"} else ""
            resp.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                f"script-src 'self' 'nonce-{nonce}' 'unsafe-hashes'{wasm} {hashes}; "
                "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https://*.tile.openstreetmap.org; "
                "connect-src 'self' ws: wss:; font-src 'self' data:; media-src 'self' blob:; worker-src 'self'; "
                "frame-ancestors 'none'; base-uri 'self'; object-src 'none'")
        return resp

    # ================================================================ 3. devices: every signed-in browser is a session
    @app.before_request
    def session_record():
        uid = h.user_id()
        if not uid or request.endpoint in ("static", "img", "health"):
            return None
        sid = session.get("sid")
        if not sid:
            sid, _ = store.open_session(uid, session.pop("how", "Password"), request.headers.get("User-Agent", ""), ip())
            session["sid"] = sid
            return None
        if not store.session_ok(sid, uid):
            keep = {k: session[k] for k in ("lang", "currency") if k in session}
            session.clear()
            session.update(keep)
            flash("You were signed out on this device. Please sign in again.", "info")
            return redirect(url_for("login"))
        return None

    # ================================================================ 5. every uploaded file is checked
    @app.before_request
    def scan_uploads():
        if request.method != "POST" or not request.files:
            return None
        import filescan
        for f in request.files.values():
            if not f or not f.filename:
                continue
            blob = f.stream.read()
            f.stream.seek(0)
            if not blob:
                continue
            res = filescan.scan_upload(blob, f.filename, store.env)
            with store.db() as conn:
                conn.execute("INSERT INTO file_scans (what, name, size, ok, reason, engine, by_user, at) VALUES "
                             "(?, ?, ?, ?, ?, ?, ?, ?)", (request.path[:60], f.filename[:80], len(blob), 1 if res["ok"] else 0,
                                                          res["reason"][:160], res["engine"], h.user_id(), h.now()))
            if not res["ok"]:
                flash("The file was refused by the safety check: " + res["reason"], "error")
                back = request.referrer or url_for("index")
                return redirect(back if back.startswith(request.host_url) else url_for("index"))
        return None

    # ================================================================ 23. invitations are remembered until sign-up
    @app.route("/r/<code>")
    def referral_link(code):
        session["ref"] = re.sub(r"[^A-Za-z0-9]", "", code)[:12].upper()
        return redirect(url_for("signup") if not h.user_id() else url_for("index"))

    @app.before_request
    def referral_keep():
        if request.endpoint in ("signup", "auth_complete") and request.method == "POST":
            g.ref = session.get("ref")                     # the new session of the account forgets it

    @app.after_request
    def referral_after_signup(resp):
        ref = getattr(g, "ref", None)
        if ref and h.user_id():
            try:
                store.use_referral(h.user_id(), ref)
            except Exception:
                logging.getLogger(__name__).debug("Optional operation failed at %s", __name__)
            session.pop("ref", None)
        return resp

    # ================================================================ 1. social sign-in
    def redirect_uri(provider):
        return h.base_url().rstrip("/") + url_for("auth_callback", provider=provider)

    @app.route("/auth/<provider>")
    def auth_start(provider):
        if provider not in sso.PROVIDERS:
            abort(404)
        if not store.rate_ok("signin", ip()):
            return render_template("too_many.html", what="sign-in tries", wait="10 minutes"), 429
        try:
            cfg = store.sso_config(provider)
        except ShopError as e:
            flash(str(e), "error")
            return redirect(url_for("login"))
        url, saved = sso.start(cfg, redirect_uri(provider))
        saved["link"] = bool(h.user_id() and request.args.get("link"))
        nxt = request.args.get("next", "")
        saved["next"] = nxt if nxt.startswith("/") and not nxt.startswith("//") else ""
        session["sso"] = saved
        return redirect(url)

    @app.route("/auth/<provider>/callback", methods=["GET", "POST"])
    def auth_callback(provider):
        if provider not in sso.PROVIDERS:
            abort(404)
        if request.method == "POST":
            # Apple sends the answer with a POST from its own site: the session cookie (SameSite=Lax) is not sent with
            # it, so the answer goes on as a normal GET of this site, where the session and its "state" are known.
            keep = {k: request.form[k] for k in ("code", "state", "user", "error") if k in request.form}
            return redirect(url_for("auth_callback", provider=provider, **keep), code=303)
        saved = session.pop("sso", None)
        args = request.args
        try:
            who_is = store.sso_finish(provider, saved, args, redirect_uri(provider))
        except ShopError as e:
            h.act("Login failed", f"{provider}: {e}"[:80], uid=0)
            flash(str(e), "error")
            return redirect(url_for("account_sign_in") if saved and saved.get("link") else url_for("login"))
        name = sso.PROVIDERS[provider]["name"]
        if saved.get("link") and h.user_id():
            try:
                if store.link_identity(h.user_id(), provider, who_is):
                    flash(f"{name} is linked. You can now sign in with it.", "success")
                    h.act("Sign-in method", f"{name} linked")
            except ShopError as e:
                flash(str(e), "error")
            return redirect(url_for("account_sign_in"))
        kind, uid = store.sso_resolve(provider, who_is)
        if kind == "new":
            session["sso_new"] = {"provider": provider, "who": who_is, "at": time.time(), "next": saved.get("next", "")}
            return redirect(url_for("auth_complete"))
        return finish_login(store.get_user(uid), name, saved.get("next", ""))

    def finish_login(u, how, nxt=""):
        if u is None or u["blocked"]:
            flash("This account has been blocked. Please contact Yo Delivery customer support.", "error")
            return redirect(url_for("login"))
        if u.get("totp_enabled") and how != "Passkey":       # the code of the app is still asked
            session.update(pending_uid=u["id"], pending_at=time.time(), pending_tries=0, pending_next=nxt, how=how)
            return redirect(url_for("login_verify"))
        resp = h.after_login(u)
        session["how"] = how
        return redirect(nxt) if nxt else resp

    @app.route("/auth/complete", methods=["GET", "POST"])
    def auth_complete():
        data = session.get("sso_new")
        if not data or time.time() - data.get("at", 0) > 900:
            session.pop("sso_new", None)
            flash("Please start the sign-in again.", "info")
            return redirect(url_for("login"))
        who_is, provider = data["who"], data["provider"]
        lang = world.current_lang()
        form = request.form if request.method == "POST" else {"name": who_is.get("name", ""), "country": "IN"}
        if request.method == "POST":
            if not store.rate_ok("signup", ip()):
                return render_template("too_many.html", what="new accounts", wait="one hour"), 429
            try:
                if request.form.get("agree") != "1":
                    raise ShopError("Please accept the conditions of use.")
                uid = store.register_social(provider, who_is, request.form.get("country", ""), request.form.get("mobile", ""),
                                            lang, request.form.get("name", ""))
            except ShopError as e:
                flash(str(e), "error")
                return render_template("auth_complete.html", form=form, who=who_is, provider=sso.PROVIDERS[provider]["name"],
                                       countries=world.countries(lang), dial=world.DIAL_CODES), 400
            session.pop("sso_new", None)
            h.act("Signed up", f"with {sso.PROVIDERS[provider]['name']}", uid=uid)
            u = store.get_user(uid)
            h.start_session(uid)
            session["how"] = sso.PROVIDERS[provider]["name"]
            flash(f"Welcome to Yo Delivery, {u['name'].split()[0]}! Your account is ready. {world.price(store.setting('signup_wallet'))} demo balance was added to your Yo Pay wallet.",
                  "success")
            return redirect(data.get("next") or url_for("index"))
        return render_template("auth_complete.html", form=form, who=who_is, provider=sso.PROVIDERS[provider]["name"],
                               countries=world.countries(lang), dial=world.DIAL_CODES)

    @app.route("/account/sign-in", methods=["GET", "POST"])
    @h.login_required
    def account_sign_in():
        uid = h.user_id()
        if request.method == "POST":
            f = request.form
            try:
                if f.get("action") == "unlink":
                    store.unlink_identity(uid, int(f.get("id") or 0))
                    flash("The sign-in method was removed.", "success")
                elif f.get("action") == "remove_passkey":
                    store.remove_passkey(uid, int(f.get("id") or 0))
                    flash("The passkey was removed. Remove it from the device too.", "success")
                elif f.get("action") == "password":
                    if f.get("password") != f.get("password2"):
                        raise ShopError("The two passwords do not match.")
                    store.set_first_password(uid, f.get("password", ""))
                    flash("Your password is saved. You can now also sign in with it.", "success")
                h.act("Sign-in method", f.get("action", ""))
            except (ShopError, ValueError) as e:
                flash(str(e), "error")
            return redirect(url_for("account_sign_in"))
        m = store.sign_in_methods(uid)
        linked = {i["provider"] for i in m["identities"]}
        return render_template("account_signin.html", m=m, providers=store.sso_providers(), linked=linked)

    # ================================================================ 2. passkeys
    def rp():
        host = request.host.split(":")[0]
        origin = h.base_url().rstrip("/")
        return host, origin

    def body():
        try:
            return json.loads(request.form.get("data") or "{}")
        except ValueError:
            return {}

    @app.route("/passkeys/register/options", methods=["POST"])
    @h.login_required
    def passkey_register_options():
        challenge = secrets.token_urlsafe(32)
        session["pk_reg"] = {"c": challenge, "at": time.time()}
        return jsonify(store.passkey_register_options(h.user_id(), rp()[0], challenge))

    @app.route("/passkeys/register", methods=["POST"])
    @h.login_required
    def passkey_register():
        saved = session.pop("pk_reg", None)
        if not saved or time.time() - saved["at"] > 300:
            return jsonify(ok=False, error="Please try again."), 400
        try:
            host, origin = rp()
            store.add_passkey(h.user_id(), body(), saved["c"], origin, host, request.form.get("name", ""))
        except ShopError as e:
            return jsonify(ok=False, error=str(e)), 400
        h.act("Sign-in method", "Passkey added")
        return jsonify(ok=True)

    @app.route("/passkeys/login/options", methods=["POST"])
    def passkey_login_options():
        if not store.rate_ok("signin", ip()):
            return jsonify(ok=False, error="Too many tries. Please wait 10 minutes."), 429
        challenge = secrets.token_urlsafe(32)
        session["pk_login"] = {"c": challenge, "at": time.time()}
        return jsonify({"challenge": challenge, "rpId": rp()[0], "timeout": 120000, "userVerification": "preferred"})

    @app.route("/passkeys/login", methods=["POST"])
    def passkey_login():
        saved = session.pop("pk_login", None)
        if not saved or time.time() - saved["at"] > 300:
            return jsonify(ok=False, error="Please try again."), 400
        try:
            host, origin = rp()
            uid = store.passkey_login(body(), saved["c"], origin, host)
        except ShopError as e:
            h.act("Login failed", f"passkey: {e}"[:80], uid=0)
            return jsonify(ok=False, error=str(e)), 400
        nxt = request.form.get("next", "")
        finish_login(store.get_user(uid), "Passkey", nxt if nxt.startswith("/") and not nxt.startswith("//") else "")
        return jsonify(ok=True, go=nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("index"))

    # ================================================================ 3. devices
    @app.route("/account/devices", methods=["GET", "POST"])
    @h.login_required
    def account_devices():
        uid, mine = h.user_id(), session.get("sid")
        if request.method == "POST":
            if request.form.get("action") == "others":
                n = store.revoke_session(uid, keep=mine)
                flash(f"Signed out on {n} other devices." if n != 1 else "Signed out on 1 other device.", "success")
            else:
                sid = request.form.get("sid", "")
                if sid and sid != mine:
                    store.revoke_session(uid, sid=sid)
                    flash("That device is signed out.", "success")
            h.act("Devices", request.form.get("action", "one"))
            return redirect(url_for("account_devices"))
        return render_template("account_devices.html", rows=store.sessions_of(uid), mine=mine)

    # ================================================================ 8. saved cards
    @app.route("/account/cards", methods=["GET", "POST"])
    @h.login_required
    def my_cards():
        if request.method == "POST":
            try:
                store.remove_card(h.user_id(), int(request.form.get("id") or 0))
                flash("The card was removed.", "success")
            except (ShopError, ValueError) as e:
                flash(str(e), "error")
            return redirect(url_for("my_cards"))
        return render_template("account_cards.html", cards=store.saved_cards(h.user_id()))

    @app.route("/pay/<number>/saved", methods=["POST"])
    @h.login_required
    def pay_saved_card(number):
        try:
            store.pay_with_saved_card(h.user_id(), number, int(request.form.get("card_id") or 0))
            h.act("Payment", f"{number} paid with a saved card")
            return redirect(url_for("order_success", number=number))
        except (ShopError, ValueError) as e:
            flash(str(e), "error")
            return redirect(url_for("pay_order", number=number))

    # ================================================================ 23. invite a friend
    @app.route("/account/invite")
    @h.login_required
    def account_invite():
        code = store.referral_code(h.user_id())
        return render_template("account_invite.html", code=code, link=h.base_url().rstrip("/") + url_for("referral_link", code=code),
                               friends=store.referrals_of(h.user_id()), points=store.REFERRAL_POINTS)

    # ================================================================ 4. the help desk over a WebSocket
    Sock = _sock()
    if Sock:
        sock = Sock(app)

        @sock.route("/support/<number>/ws")
        def support_ws(ws, number):
            uid = h.user_id()
            origin = request.headers.get("Origin", "")
            if not uid or (origin and origin.split("://")[-1] != request.host) or _ws_open[0] >= WS_MAX:
                return
            data = store.support_messages_after(number, uid, request.args.get("after", 0))
            if data is None:
                return
            _ws_open[0] += 1
            try:
                staff = store.can(uid, "support.manage")
                try:
                    last = int(request.args.get("after", 0) or 0)       # what the page already shows
                except ValueError:
                    last = 0
                typing, idle, started = None, 0, time.time()
                while time.time() - started < 900 and idle < 300:            # 15 minutes, or 5 quiet minutes
                    msg = ws.receive(timeout=1)
                    if msg:
                        try:
                            if json.loads(msg).get("type") == "typing":
                                store.support_typing(number, uid)
                        except ValueError:
                            pass
                    data = store.support_messages_after(number, uid, last)
                    if data is None:
                        break
                    if data["messages"] or data.get("typing") != typing:
                        for m in data["messages"]:
                            m["mine"] = m["staff"] == staff
                        ws.send(json.dumps(data))
                        last = max([last] + [m["id"] for m in data["messages"]])
                        typing, idle = data.get("typing"), 0
                    else:
                        idle += 1
            except Exception:                 # the browser went away
                logging.getLogger(__name__).debug("Optional operation failed at %s", __name__)
            finally:
                _ws_open[0] -= 1
    else:
        @app.route("/support/<number>/ws")
        def support_ws(number):
            abort(404)

    # ================================================================ 10. courier steps done without network
    @app.before_request
    def courier_offline():
        if request.endpoint != "driver_action" or request.method != "POST" or not request.form.get("offline_id"):
            return None
        c = store.courier_of(h.user_id()) if h.user_id() else None
        if not c:
            return None
        try:
            fresh = store.courier_offline_step(c["id"], request.form["offline_id"], request.view_args.get("number"),
                                               request.view_args.get("action"), request.form.get("offline_at", ""))
        except ShopError:
            return jsonify(ok=False), 400
        if not fresh:
            return jsonify(ok=True, again=True)
        g.offline_id = request.form["offline_id"]
        return None

    @app.after_request
    def courier_offline_answer(resp):
        oid = getattr(g, "offline_id", None)
        if oid:
            msgs = [m for _, m in session.get("_flashes", [])][-1:]
            store.courier_offline_result(oid, msgs[0] if msgs else str(resp.status_code))
        return resp

    @app.route("/admin/couriers/offline")
    @h.admin_required
    def admin_offline_steps():
        return h.admin_page("admin/offline_steps.html", rows=store.courier_offline_steps(limit=100))

    # ================================================================ 20. alerts, 22. questions
    @app.route("/p/<slug>/watch", methods=["POST"])
    @h.login_required
    def product_watch(slug):
        try:
            p = store.get_product(slug=slug)
            kind = request.form.get("kind", "")
            if request.form.get("off"):
                store.unwatch_product(h.user_id(), p.id, kind)
                flash("The alert is off.", "success")
            else:
                store.watch_product(h.user_id(), p.id, kind)
                flash("We will tell you when the price drops." if kind == "price" else
                      "We will tell you when it is back in stock.", "success")
        except ShopError as e:
            flash(str(e), "error")
        return redirect(url_for("product", slug=slug) + "#watch")

    @app.route("/p/<slug>/ask", methods=["POST"])
    @h.login_required
    def product_ask(slug):
        try:
            p = store.get_product(slug=slug)
            store.ask_question(h.user_id(), p.id, request.form.get("question", ""))
            flash("Thank you! Your question is sent to the seller. Everybody sees it with the answer.", "success")
        except ShopError as e:
            flash(str(e), "error")
        return redirect(url_for("product", slug=slug) + "#questions")

    @app.route("/seller/questions", methods=["GET", "POST"])
    @h.login_required
    def seller_questions():
        uid = h.user_id()
        if request.method == "POST":
            try:
                store.answer_question(uid, int(request.form.get("id") or 0), request.form.get("answer", ""),
                                      hide=request.form.get("action") == "hide")
                flash("Saved. The customer gets a message." if request.form.get("action") != "hide" else "The question is hidden.",
                      "success")
            except (ShopError, ValueError) as e:
                flash(str(e), "error")
            return redirect(url_for("seller_questions"))
        rows = store.questions_to_answer(uid)
        if not rows and not store.seller_of(uid) and not store.can(uid, "catalog.manage"):
            abort(403)
        return render_template("seller/questions.html", rows=rows)

    # ================================================================ 7. synonyms; 16. reviews and gallery; files
    @app.route("/admin/site/synonyms", methods=["GET", "POST"])
    @h.admin_required
    def admin_synonyms():
        if request.method == "POST":
            try:
                store.save_synonyms(h.user_id(), int(request.form.get("id") or 0) or None, request.form.get("words", ""))
                flash("Saved. The search uses it at once.", "success")
            except (ShopError, ValueError) as e:
                flash(str(e), "error")
            return redirect(url_for("admin_synonyms"))
        return h.admin_page("admin/synonyms.html", rows=store.synonyms(), misses=store.search_misses()["missed"][:12])

    @app.route("/admin/site/reviews", methods=["GET", "POST"])
    @h.admin_required
    def admin_site_reviews():
        if request.method == "POST":
            f = request.form
            try:
                store.review_draft(h.user_id(), f.get("slug", ""), f.get("lang", "en"), f.get("action") == "approve", f.get("note", ""))
                flash("Approved. It can be published now." if f.get("action") == "approve" else "Sent back to the writer.",
                      "success")
            except ShopError as e:
                flash(str(e), "error")
            return redirect(url_for("admin_site_reviews"))
        rows = store.draft_reviews(waiting_only=False)
        pages = {(r["slug"], r["lang"]): store.site_page(r["slug"], r["lang"], exact=True) for r in rows}
        return h.admin_page("admin/site_reviews.html", rows=rows, pages=pages, rule=store.two_person_rule(),
                            editors=len(store.site_editors()))

    @app.route("/admin/site/gallery", methods=["GET", "POST"])
    @h.admin_required
    def admin_gallery():
        if request.method == "POST":
            try:
                store.delete_picture(h.user_id(), request.form.get("name", ""))
                flash("The picture was removed.", "success")
            except ShopError as e:
                flash(str(e), "error")
            return redirect(url_for("admin_gallery"))
        return h.admin_page("admin/gallery.html", pics=store.gallery())

    @app.route("/admin/monitor/files")
    @h.admin_required
    def admin_file_scans():
        return h.admin_page("admin/file_scans.html", r=store.file_scans(100), machines=store.machines())

    # ================================================================ 11. working-time rules, 13. holidays
    @app.route("/admin/staff/work-rules", methods=["GET", "POST"])
    @h.admin_required
    def admin_work_rules():
        if request.method == "POST":
            f = request.form
            try:
                store.save_work_rule(h.user_id(), f.get("country"), f.get("day_hours"), f.get("week_hours"), f.get("rest_hours"),
                                     f.get("note", ""))
                flash("Saved. New shifts and swaps are checked with this rule.", "success")
            except ShopError as e:
                flash(str(e), "error")
            return redirect(url_for("admin_work_rules"))
        return h.admin_page("admin/work_rules.html", rules=store.work_rules())

    @app.route("/admin/staff/holidays/import", methods=["POST"])
    @h.admin_required
    def admin_holidays_import():
        f = request.form
        try:
            r = store.import_holidays(h.user_id(), f.get("country"), f.get("year"))
            flash(f"{r['added']} holidays added from the official calendar service; {r['skipped']} were already there or only for one region.",
                  "success")
        except ShopError as e:
            flash(str(e), "error")
        return redirect(url_for("admin_holidays", country=f.get("country", ""), year=f.get("year", "")))

    # ================================================================ 14. photo of the worker
    @app.route("/staff/photo", methods=["POST"])
    @h.login_required
    def staff_photo_upload():
        w = store.worker_of(h.user_id())
        sid = int(request.form.get("staff_id") or (w["id"] if w else 0))
        file = request.files.get("photo")
        try:
            if not file or not file.filename:
                raise ShopError("Please choose a photo.")
            blob = file.read(V9_MAX + 1)
            mime = "image/png" if blob[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg" if blob[:3] == b"\xff\xd8\xff" else ""
            face = store.save_staff_photo(h.user_id(), sid, blob, mime)
            flash("The photo is saved." + ("" if face else " We could not see exactly one face - please use a clear photo "
                                                         "of your face only."), "success" if face else "info")
        except ShopError as e:
            flash(str(e), "error")
        return redirect(request.form.get("back") if str(request.form.get("back", "")).startswith("/") else url_for("staff_home"))

    @app.route("/staff/photo/<int:staff_id>")
    @h.login_required
    def staff_photo_file(staff_id):
        me = store.worker_of(h.user_id())
        u = store.get_user(h.user_id())
        if not (u and u["is_admin"]) and not me:
            abort(403)
        blob = store.staff_photo(staff_id)
        if blob is None:
            abort(404)
        return Response(blob, mimetype="image/jpeg", headers={"Cache-Control": "private, max-age=300"})

    # ================================================================ the dark look
    @app.route("/theme/<name>")
    def set_theme(name):
        resp = redirect(h.safe_next())
        if name in ("dark", "light"):
            resp.set_cookie("theme", name, max_age=365 * 86400, samesite="Lax", secure=request.is_secure)
        else:
            resp.delete_cookie("theme")
        return resp


V9_MAX = 2_000_000


def _sock():
    """The flask-sock class when it is installed (requirements.txt); without it the help desk uses the 5-second check."""
    try:
        from flask_sock import Sock
        return Sock
    except ImportError:
        return None
