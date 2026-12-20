"""
v2_1_views.py - version 2.1 pages and the checks that run around every request.

    every request       maintenance gate (503 with the message in the visitor's language), request id, JSON log line,
                        Server-Timing header, traces of slow requests, counters for /metrics
    /metrics            the numbers in the Prometheus format (Authorization: Bearer METRICS_TOKEN)
    /login/phone        sign in with a code sent by SMS;  /account/recover-phone  a new password with an SMS code
    /account/privacy    consents (marketing, personal recommendations, analytics)
    /pay/<n>/upi        pay an order with a UPI app (upi://pay link and QR code)
    /api/inbound-email/mailgun, /api/inbound-email/postmark    e-mail replies in the formats of the two providers
    /admin/maintenance, /admin/flags, /admin/audit (+ .csv), /admin/kpi (+ .json), /admin/monitor/traces,
    /admin/sms-outbox, /admin/documents, /admin/site/search-learning, /admin/staff/staffing,
    /admin/staff/work-rules/check, /admin/staff/<id>/photo-check, /admin/privacy/residency
"""

import json
import logging
import os
import re
import secrets
import sys
import threading
import time

from flask import Response, abort, flash, g, jsonify, redirect, render_template, request, session, url_for

import db as DB
import staff as staff_rules
import world
from core import ShopError
from v2_1 import FLAGS, MODULES, PURPOSES

_log = logging.getLogger("yo.request")
_counters = {"codes": {}, "hist": {}}
_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, float("inf"))
_lock = threading.Lock()
_RID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")

# the abilities of the new admin pages (the first matching prefix wins, so they go to the front)
staff_rules.ABILITY_FOR_PATH[:0] = [
    ("/admin/maintenance", "settings.manage", "settings.manage"), ("/admin/flags", "settings.manage", "settings.manage"),
    ("/admin/audit", "activity.view", "activity.view"), ("/admin/kpi", "dashboard.view", "dashboard.view"),
    ("/admin/sms-outbox", "settings.manage", "settings.manage"), ("/admin/documents", "invoices.view", "tax.manage"),
    ("/admin/site/search-learning", "site.manage", "site.manage"), ("/admin/staff/staffing", "shifts.manage", "shifts.manage"),
    ("/admin/privacy/residency", "privacy.manage", "privacy.manage"),
]


def _count(status, seconds):
    with _lock:
        k = f"{status // 100}xx"
        _counters["codes"][k] = _counters["codes"].get(k, 0) + 1
        for le in _BUCKETS:
            if seconds <= le:
                _counters["hist"][le] = _counters["hist"].get(le, 0) + 1
                break


def register(app, store, h):

    def ip():
        return (request.access_route or [request.remote_addr or ""])[0].strip() or "?"

    def lang():
        return session.get("lang") or "en"

    def is_boss():
        uid = h.user_id()
        if not uid:
            return False
        u = store.get_user(uid)
        return bool(u and (u["is_admin"] or store.can(uid, "settings.manage")))

    if str(store.env.get("YO_REQUEST_LOG", os.environ.get("YO_REQUEST_LOG", "1"))) != "0" and not _log.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(message)s"))
        _log.addHandler(handler)
        _log.setLevel(logging.INFO)
        _log.propagate = False

    app.jinja_env.globals.update(
        flag=lambda key: store.flag_on(key, h.user_id(), session.get("country", ""), None, ""),
        down_parts=lambda: [m for m in store.modules() if m["mode"] == "maintenance"],
        money_mode=store.money_mode, upi_on=lambda: bool(store.env.get("UPI_VPA")),
        planned_windows=store.planned_windows)

    # ================================================================ around every request
    @app.before_request
    def v21_start():
        g.v21_t0 = time.perf_counter()
        rid = request.headers.get("X-Request-ID", "")
        g.request_id = rid if _RID.match(rid) else secrets.token_hex(8)
        DB.trace_start()

    @app.before_request
    def v21_maintenance():
        if request.endpoint in (None, "static") or request.path.startswith("/admin"):
            return None
        stop = store.blocked_for(request.endpoint, request.method, lang())
        if not stop:
            return None
        if is_boss():                                   # the administrator can still test the part
            g.maintenance_preview = stop
            return None
        wants_json = request.path.startswith("/api/") or request.accept_mimetypes.best == "application/json"
        if wants_json:
            resp = jsonify(error="maintenance", part=stop["key"], message=stop["message"], until=stop["until"])
        else:
            resp = app.make_response(render_template("maintenance.html", stop=stop))
        resp.status_code = 503
        resp.headers["Retry-After"] = "600"
        return resp

    @app.after_request
    def v21_finish(resp):
        q = DB.trace_stop()
        t0 = getattr(g, "v21_t0", None)
        ms = (time.perf_counter() - t0) * 1000 if t0 else 0.0
        db_ms = sum(x[1] for x in q)
        rid = getattr(g, "request_id", "")
        resp.headers["X-Request-ID"] = rid
        resp.headers["Server-Timing"] = f'app;dur={ms:.1f}, db;dur={db_ms:.1f};desc="{len(q)} queries"'
        if request.endpoint != "static":
            _count(resp.status_code, ms / 1000)
            if request.endpoint not in ("metrics", "health"):
                store.save_trace(rid, request.method, request.path, request.endpoint or "", resp.status_code, ms, q,
                                 h.user_id(), sample=secrets.randbelow(1000) == 0)
            if _log.handlers:
                _log.info(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "rid": rid, "m": request.method,
                                      "path": request.path[:200], "ep": request.endpoint, "st": resp.status_code,
                                      "ms": round(ms, 1), "db_ms": round(db_ms, 1), "q": len(q), "u": h.user_id(),
                                      "net": ip().rsplit(".", 1)[0] + ".0" if "." in ip() else ""}))
        return resp

    @app.teardown_request
    def v21_teardown(exc):
        DB.trace_stop()

    # ================================================================ /metrics
    @app.route("/metrics")
    def metrics():
        token = str(store.env.get("METRICS_TOKEN") or "")
        sent = request.headers.get("Authorization", "")
        if not token:
            abort(404)
        if not secrets.compare_digest(sent, "Bearer " + token):
            return Response("unauthorized\n", 401, {"WWW-Authenticate": "Bearer"})
        with _lock:
            snap = {"codes": dict(_counters["codes"]), "hist": dict(_counters["hist"]), "buckets": _BUCKETS}
        return Response(store.metrics_text(snap), mimetype="text/plain; version=0.0.4")

    # ================================================================ 1. maintenance and 2. flags
    @app.route("/admin/maintenance", methods=["GET", "POST"])
    @h.admin_required
    def admin_maintenance():
        if request.method == "POST":
            f = request.form
            try:
                msgs = {code: f.get(f"msg_{code}", "") for code in world.LANGUAGES}
                if f.get("action") == "window":
                    store.plan_window(h.user_id(), f.get("module"), f.get("starts"), f.get("ends"), f.get("note", ""), msgs)
                    flash("The maintenance window is planned. It shows on the status page.", "success")
                elif f.get("action") == "cancel":
                    store.cancel_window(h.user_id(), f.get("window_id"))
                    flash("The window was cancelled.", "success")
                else:
                    store.set_module(h.user_id(), f.get("module"), f.get("mode"), f.get("reason", ""), msgs)
                    flash("Saved. Every server uses it within 10 seconds.", "success")
            except ShopError as e:
                flash(str(e), "error")
            return redirect(url_for("admin_maintenance"))
        return h.admin_page("admin/maintenance.html", modules=store.modules(), windows=store.planned_windows(30),
                            langs=world.LANGUAGES, production=__import__("v2_1").production(store.env),
                            money_mode=store.money_mode())

    @app.route("/admin/flags", methods=["GET", "POST"])
    @h.admin_required
    def admin_flags():
        if request.method == "POST":
            f = request.form
            try:
                store.save_flag(h.user_id(), f.get("key"), f.get("enabled") == "1", f.get("percent", 100),
                                f.get("countries", ""), f.get("offices", ""), f.get("roles", ""), f.get("note", ""))
                flash("Saved. Every server uses it within 10 seconds.", "success")
            except ShopError as e:
                flash(str(e), "error")
            return redirect(url_for("admin_flags"))
        return h.admin_page("admin/flags.html", flags=store.flags(), known=FLAGS)

    # ================================================================ 3. audit trail
    @app.route("/admin/audit")
    @h.admin_required
    def admin_audit():
        a = request.args
        flt = dict(category=a.get("category", ""), q=a.get("q", "")[:60], since=a.get("since", "")[:10], until=a.get("until", "")[:10])
        try:
            rows = store.audit_rows(limit=300, **flt)
        except ValueError:
            rows = []
        check = store.verify_audit() if a.get("verify") else None
        return h.admin_page("admin/audit.html", rows=rows, f=flt, check=check)

    @app.route("/admin/audit.csv")
    @h.admin_required
    def admin_audit_csv():
        a = request.args
        try:
            text = store.audit_csv(category=a.get("category", ""), q=a.get("q", "")[:60], since=a.get("since", "")[:10],
                                   until=a.get("until", "")[:10])
        except ValueError:
            abort(400)
        h.act("Audit export", a.get("category", "all"))
        return Response(text, mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=yo-audit.csv"})

    # ================================================================ 4-6. traces, KPIs, staffing
    @app.route("/admin/monitor/traces")
    @h.admin_required
    def admin_traces():
        return h.admin_page("admin/traces.html", traces=store.traces(60), anomalies=store.anomaly_list(20),
                            metrics_on=bool(store.env.get("METRICS_TOKEN")))

    @app.route("/admin/kpi")
    @h.admin_required
    def admin_kpi():
        return h.admin_page("admin/kpi.html", k=store.kpis(h.user_id()),
                            live=store.flag_on("kpi_live", h.user_id()))

    @app.route("/admin/kpi.json")
    @h.admin_required
    def admin_kpi_json():
        return jsonify(store.kpis(h.user_id()))

    @app.route("/admin/staff/staffing")
    @h.admin_required
    def admin_staffing():
        offices = [o for o in store.office_tree() if o["kind"] == "hub"]
        try:
            oid = int(request.args.get("office") or (offices[0]["id"] if offices else 0))
        except ValueError:
            oid = 0
        try:
            rows = store.staffing_gaps(h.user_id(), oid) if oid else []
        except ShopError as e:
            flash(str(e), "error")
            rows = []
        return h.admin_page("admin/staffing.html", rows=rows, offices=offices, office_id=oid)

    # ================================================================ 8. sign-in with an SMS code
    @app.route("/login/phone", methods=["GET", "POST"])
    def phone_login():
        if h.user_id():
            return redirect(url_for("account"))
        return phone_flow("login", "login_phone.html")

    @app.route("/account/recover-phone", methods=["GET", "POST"])
    def phone_recover():
        return phone_flow("recover", "recover_phone.html")

    def phone_flow(purpose, template):
        f = request.form
        step = session.get(f"phone_{purpose}")
        if request.method == "POST" and f.get("step") == "send":
            try:
                r = store.send_phone_code(f.get("country", "IN"), f.get("mobile", ""), purpose, ip())
                session[f"phone_{purpose}"] = {"m": r["mobile"], "at": time.time()}
                if r["test_code"]:
                    session[f"phone_{purpose}_test"] = r["test_code"]
                else:
                    session.pop(f"phone_{purpose}_test", None)
                flash("If this number has an account, a code is on its way.", "info")
            except ShopError as e:
                flash(str(e), "error")
            return redirect(request.path)
        if request.method == "POST" and f.get("step") == "check" and step:
            if time.time() - step["at"] > 600:
                session.pop(f"phone_{purpose}", None)
                flash("Too slow. Please ask for a new code.", "error")
                return redirect(request.path)
            try:
                uid = store.check_phone_code(step["m"], f.get("code", ""), purpose)
            except ShopError as e:
                flash(str(e), "error")
                return redirect(request.path)
            session.pop(f"phone_{purpose}", None)
            session.pop(f"phone_{purpose}_test", None)
            if purpose == "recover":
                return redirect(url_for("reset", token=store.reset_token_for(uid)))
            u = store.get_user(uid)
            if u.get("totp_enabled"):
                session.update(pending_uid=uid, pending_at=time.time(), pending_tries=0, pending_next="", how="SMS code")
                return redirect(url_for("login_verify"))
            resp = h.after_login(u)
            session["how"] = "SMS code"
            return resp
        if request.args.get("again"):
            session.pop(f"phone_{purpose}", None)
            return redirect(request.path)
        return render_template(template, step=step, test_code=session.get(f"phone_{purpose}_test"),
                               countries=world.countries(world.current_lang()), dial=world.DIAL_CODES)

    @app.route("/admin/sms-outbox")
    @h.admin_required
    def admin_sms_outbox():
        return h.admin_page("admin/sms_outbox.html", rows=store.sms_outbox(80),
                            test=MODULES["sms_login"][1](store.env))

    # ================================================================ 9. e-mail providers
    @app.route("/api/inbound-email/mailgun", methods=["POST"])
    def inbound_mailgun():
        files = [(f.filename, f.mimetype, f.read()) for f in list(request.files.values())[:5] if f and f.filename]
        try:
            result, number, added = store.mailgun_inbound(request.form, files)
        except PermissionError:
            return jsonify(error="bad signature"), 401
        return jsonify(result=result, ticket=number, files=added)

    @app.route("/api/inbound-email/postmark", methods=["POST"])
    def inbound_postmark():
        try:
            payload = json.loads(request.get_data(cache=False)[:5_000_000].decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return jsonify(error="bad json"), 400
        try:
            result, number, added = store.postmark_inbound(request.headers.get("Authorization", ""), payload)
        except PermissionError:
            return jsonify(error="unauthorized"), 401
        return jsonify(result=result, ticket=number, files=added)

    # ================================================================ 10. money
    @app.route("/pay/<number>/upi")
    @h.login_required
    def upi_link(number):
        try:
            r = store.upi_request(h.user_id(), number)
        except ShopError as e:
            flash(str(e), "error")
            return redirect(url_for("order", number=number))
        return render_template("pay_upi.html", r=r, number=number)

    @app.route("/admin/documents", methods=["GET", "POST"])
    @h.admin_required
    def admin_documents():
        if request.method == "POST":
            try:
                iid = int(request.form.get("invoice_id", 0))
                queued = store.queue_upd(iid) if request.form.get("kind") == "edo" else store.queue_einvoice(iid)
                flash("Queued: it is sent when its part is live." if queued else "It is already in the queue.",
                      "success")
            except (ShopError, ValueError, TypeError) as e:
                flash(str(e) or "Unknown invoice.", "error")
            return redirect(url_for("admin_documents"))
        return h.admin_page("admin/documents.html", docs=store.documents(80), einvoice=store.module_down("einvoice"),
                            edo=store.module_down("edo"))

    # ================================================================ 12. search learning
    @app.route("/admin/site/search-learning", methods=["GET", "POST"])
    @h.admin_required
    def admin_search_learning():
        if request.method == "POST":
            f = request.form
            try:
                store.decide_suggestion(h.user_id(), f.get("miss", ""), f.get("hit", ""), f.get("action") == "add")
                flash("Added to the search words." if f.get("action") == "add" else "Ignored.", "success")
            except ShopError as e:
                flash(str(e), "error")
            return redirect(url_for("admin_search_learning"))
        return h.admin_page("admin/search_learning.html", rows=store.search_suggestions(),
                            on=store.flag_on("search_learning"))

    @app.after_request
    def v21_learn_search(resp):
        """/find?q=... : a search that found nothing, then one that found something within 2 minutes."""
        if request.endpoint != "find_page" or resp.status_code != 200 or not request.args.get("q"):
            return resp
        q = " ".join(request.args.get("q", "").lower().split())[:60]
        hits = getattr(g, "find_total", None)
        last = session.get("last_miss")
        try:
            if hits == 0:
                session["last_miss"] = {"q": q, "at": time.time()}
            elif hits and last and time.time() - last["at"] < 120 and last["q"] != q:
                if store.flag_on("search_learning", h.user_id()):
                    store.learn_from_search(last["q"], q)
                session.pop("last_miss", None)
        except Exception:
            logging.getLogger(__name__).debug("Optional operation failed at %s", __name__)
        return resp

    # ================================================================ 13. people
    @app.route("/admin/staff/work-rules/check", methods=["POST"])
    @h.admin_required
    def admin_work_rule_check():
        f = request.form
        try:
            store.mark_rule_checked(h.user_id(), f.get("country", ""), f.get("checked_by", ""), f.get("source_url", ""),
                                    f.get("ok", "1") == "1")
            flash("Saved: the rule is marked as checked.", "success")
        except ShopError as e:
            flash(str(e), "error")
        return redirect(url_for("admin_work_rules"))

    @app.route("/admin/staff/<int:staff_id>/photo-check", methods=["POST"])
    @h.admin_required
    def admin_photo_check(staff_id):
        try:
            r = store.compare_staff_photo(h.user_id(), staff_id)
            flash(f"Face check: {r['verdict']}" + (f" (score {r['score']:g} of 100)" if r["score"] is not None else "")
                  + ". A person decides.", "info")
        except ShopError as e:
            flash(str(e), "error")
        return redirect(request.referrer or url_for("admin_dashboard"))

    # ================================================================ 14. privacy
    @app.route("/account/privacy", methods=["GET", "POST"])
    @h.login_required
    def account_privacy():
        if request.method == "POST":
            for p in PURPOSES:
                store.set_consent(h.user_id(), p, request.form.get(p) == "1", ip())
            flash("Saved. You can change it at any time.", "success")
            return redirect(url_for("account_privacy"))
        return render_template("account_privacy.html", rows=store.consents_of(h.user_id()))

    @app.route("/admin/privacy/residency")
    @h.admin_required
    def admin_residency():
        return h.admin_page("admin/residency.html", r=store.residency_report())


def csrf_free():
    """Endpoints that providers call with their own signature (no CSRF token)."""
    return ("inbound_mailgun", "inbound_postmark")
