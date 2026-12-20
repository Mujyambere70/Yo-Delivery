"""
tools/collect_strings.py - lists the English texts of the shop pages that a language does not translate yet.

It opens the customer, seller and courier pages (the admin panel is English only) in the chosen
language, records every text the page translator cannot find in translations/<lang>.json, and adds
the messages written in the Python code (errors, flash messages, notifications).
Run:  python tools/collect_strings.py --lang=ru            (default ru)
"""

import ast
import os
import re
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import i18n  # noqa: E402

LANG = next((a.split("=")[1] for a in sys.argv if a.startswith("--lang=")), "ru")
ONLY_V3 = "--all" not in sys.argv
seen = []
_orig = i18n.translate_text


def record(text, lang=None):
    if lang and lang != LANG:                   # e.g. a message for an English-speaking customer
        return _orig(text, lang)
    done = _orig(text, lang or LANG)
    key = " ".join(str(text or "").split())
    if done == text and key and key not in i18n.catalog(LANG)[0] and re.search(r"[A-Za-z]{2}", key) and key not in seen \
            and not re.search(r"\b(YC|OD|TOP|TRF|RWD)\d{6}", key):       # filled-in messages: see the {0} patterns
        seen.append(key)
    return done


i18n.translate_text = record

from app import create_app  # noqa: E402

app = create_app(os.path.join(tempfile.mkdtemp(), "c.db"), env={"FX_ON_SEED": "0", "GOOGLE_CLIENT_ID": "x",
                                                                 "GOOGLE_CLIENT_SECRET": "y"}, housekeeping=False)
store = app.store


def client(login=None, password=None):
    c = app.test_client()
    if login:
        html = c.get("/login").get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
        c.post("/login", data={"csrf_token": token, "login": login, "password": password})
    c.get("/lang/" + LANG)
    return c


with store.db() as conn:
    numbers = [r[0] for r in conn.execute("SELECT number FROM shipments ORDER BY id")]
    slugs = [r[0] for r in conn.execute("SELECT slug FROM posts WHERE status = 'Published'")]
guest = client()
for url in ["/courier", "/courier/track", "/courier/track/" + numbers[0], "/blog", "/blog/c/guides", "/blog/c/deals",
            "/rewards", "/pay/emi", "/pay/emi?amount=60000", "/driver/apply", "/blog/nope"] + \
           ["/blog/" + s for s in slugs]:
    guest.get(url)
ravi = client("demo@example.com", "Demo@1234")
for url in ["/courier/book", "/courier/shipments", "/pay", "/pay/add", "/pay/send", "/rewards", "/rewards/quiz",
            "/driver/apply", "/", "/checkout", "/p/nova-pro-12", "/account"] + \
           [f"/courier/s/{n}" for n in numbers[:4]] + [f"/courier/s/{numbers[0]}/label"]:
    ravi.get(url)
html = ravi.get("/rewards/quiz").get_data(as_text=True)
token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
ravi.post("/rewards/quiz", data={"csrf_token": token, **{f"q{q}": "0" for q in set(re.findall(r'name="q(\d+)"', html))}})
ravi.get("/rewards/quiz")
courier = client("courier@example.com", "Courier@1234")
for url in ["/driver", "/board/courier", f"/driver/job/{numbers[0]}"]:
    courier.get(url)
seller = client("seller@example.com", "Seller@1234")
for url in ["/seller/stories", "/seller/stories/new", "/board/seller", "/seller", "/seller/products"]:
    seller.get(url)

# version 1.4: Yo Tickets (guest, traveller with a held booking, conductor)
from datetime import date, timedelta  # noqa: E402
day = (date.today() + timedelta(days=3)).isoformat()
for q in ["mode=bus&from=Ambala+Cantt&to=New+Delhi", "mode=bus&from=Chandigarh&to=Jaipur",
          "mode=train&from=Ambala+Cantt&to=New+Delhi", "mode=train&from=Chandigarh&to=Mumbai",
          "mode=flight&from=Ambala+Cantt&to=Mumbai", "mode=flight&from=New+Delhi&to=Moscow",
          "mode=train&from=Mullana&to=Mumbai", "mode=bus&from=Ambala+Cantt&to=Chennai"]:
    guest.get(f"/tickets/search?{q}&date={day}&pax=2")
for url in ["/tickets", "/tickets/bus/ambala-cantt-to-new-delhi", "/tickets/train/chandigarh-to-mumbai",
            "/tickets/flight/new-delhi-to-moscow", "/tickets/v/NOPE12.000000000000"]:
    guest.get(url)
with store.db() as conn:
    trip_ids = [r[0] for r in conn.execute("SELECT MIN(t.id) FROM ticket_trips t JOIN ticket_services s "
                                           "ON s.id = t.service_id WHERE t.day = ? GROUP BY s.mode, s.classes", (day,))]
    pnrs = [r[0] for r in conn.execute("SELECT pnr FROM ticket_bookings ORDER BY id")]
for t in trip_ids:
    guest.get(f"/tickets/trip/{t}?pax=2")
    ravi.get(f"/tickets/trip/{t}?pax=2")
for url in ["/tickets", "/tickets/my"] + [f"/tickets/b/{p}" for p in pnrs]:
    ravi.get(url)
_, secs = store.seat_map(trip_ids[0])
free = [x["code"] for sec in secs for row in sec["rows"] for x in row if x and not x["taken"]][:2]
pnr = store.hold_seats(store.login("demo@example.com", "Demo@1234")["id"], trip_ids[0], free)
ravi.get(f"/tickets/b/{pnr}/pay")
ravi.get(f"/tickets/v/{store.ticket_token(pnrs[0])}")
conductor = client("conductor@example.com", "Conductor@1234")
conductor.get("/conductor")
with store.db() as conn:
    srw = conn.execute("SELECT t.id FROM ticket_trips t JOIN ticket_services s ON s.id = t.service_id JOIN "
                       "ticket_operators o ON o.id = s.operator_id WHERE o.code = 'SRW' ORDER BY t.id").fetchone()
if srw:
    conductor.get(f"/conductor/trip/{srw[0]}")
conductor.get(f"/tickets/v/{store.ticket_token(pnrs[0])}")

# version 1.5: places of the world, courier anywhere, tickets with connections / waiting list / round trips,
# messages, my data, product texts
for url in ["/places", "/places?q=Mugunga", "/places?q=133207&cc=IN", "/places/search?q=Gakenke",
            f"/tickets/search?mode=flight&from=Krasnoyarsk&to=Kigali&date={day}&pax=1",
            f"/tickets/search?mode=bus&from=Kigali&to=rw6833&date={day}&pax=1&ret={day}",
            f"/tickets/search?mode=train&from=Kigali&to=Huye&date={day}&pax=1",
            f"/tickets/search?mode=train&from=Krasnoyarsk&to=Moscow&date={day}&pax=1"]:
    guest.get(url)
    ravi.get(url)
for url in ["/messages", "/account/data", "/courier/book?from_country=RW&from_city=Kigali&from_place=Kigali",
            "/courier", "/addresses", "/p/homeease-cooker"]:
    ravi.get(url)
with store.db() as conn:
    threads = [r[0] for r in conn.execute("SELECT id FROM chat_threads")]
    full = conn.execute("SELECT trip_id, COUNT(*) FROM ticket_seats WHERE booking_id = 0 GROUP BY trip_id "
                        "ORDER BY 2 DESC").fetchone()
for t in threads:
    ravi.get(f"/messages/{t}")
    seller.get(f"/messages/{t}")
if full:
    ravi.get(f"/tickets/trip/{full[0]}?pax=1&cls=" + (store.seat_map(full[0])[0]["classes"][-1]["cls"]))
for url in ["/seller/orders", "/messages"] + [f"/seller/products/{p.id}/texts" for p in store.products(limit=200)
                                             if p.seller_id][:1]:
    seller.get(url)
c2 = client()
c2.get(f"/tickets/search?mode=flight&from=Krasnoyarsk&to=Kigali&date={day}&pax=1")

# version 1.6: the pages of the workers (/staff, /hub, staff card), ID check, bank payouts and team of a seller,
# mobile money, multi-city trips, customs forms and the route plan of a courier
hub = client("sunil.kumar@example.com", "Staff@2026")
for url in ["/staff", "/staff/card", "/hub", "/id-check"]:
    hub.get(url)
boss = client("rohit.malhotra@example.com", "Staff@2026")
boss.get("/staff")
for url in ["/seller/team", "/seller/bank"]:
    seller.get(url)
for url in ["/pay/mobile", "/id-check", f"/tickets/multi?s0=Ambala+Cantt&s1=New+Delhi&s2=Mumbai&m0=train&m1=flight&date={day}&go=1",
            "/tickets/multi"]:
    ravi.get(url)
with store.db() as conn:
    abroad = [r[0] for r in conn.execute("SELECT s.number FROM shipments s JOIN customs_declarations d "
                                         "ON d.shipment_id = s.id LIMIT 1")]
for n in abroad:
    ravi.get(f"/courier/s/{n}/customs")
courier.get("/driver/route")
for p in [p for p in store.products(limit=200) if p.seller_id][:1]:
    html = seller.get(f"/seller/products/{p.id}/texts").get_data(as_text=True)
    tok = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
    seller.post(f"/seller/products/{p.id}/texts", data={"csrf_token": tok, "action": "draft"})

# version 1.7: my work and payslips, help desk and claims, tax invoices, the seller's tax page, the partner API page,
# the signature of a courier, delivery time windows
for url in ["/staff", "/staff/me", "/staff/payslips"]:
    hub.get(url)
with store.db() as conn:
    slips = [r[0] for r in conn.execute("SELECT p.id FROM payslips p JOIN staff s ON s.id = p.staff_id JOIN users u "
                                        "ON u.id = s.user_id WHERE u.email = 'eric.habimana@example.com'")]
    orders = [r[0] for r in conn.execute("SELECT o.number FROM orders o JOIN users u ON u.id = o.user_id "
                                         "WHERE u.email = 'demo@example.com' ORDER BY o.id DESC LIMIT 2")]
    invs = [r[0] for r in conn.execute("SELECT i.id FROM invoices i JOIN orders o ON o.id = i.order_id JOIN users u "
                                       "ON u.id = o.user_id WHERE u.email = 'demo@example.com' LIMIT 2")]
    tickets = [r[0] for r in conn.execute("SELECT number FROM support_tickets")]
    delivered = [r[0] for r in conn.execute("SELECT s.number FROM shipments s JOIN users u ON u.id = s.user_id "
                                            "WHERE u.email = 'demo@example.com' AND s.status = 'Delivered' LIMIT 1")]
eric = client("eric.habimana@example.com", "Staff@2026")
for url in ["/staff/me", "/staff/payslips"] + [f"/staff/payslips/{i}" for i in slips[:1]]:
    eric.get(url)
for url in ["/support", "/support?topic=parcel&about=YC1"] + [f"/support/{t}" for t in tickets] + \
           [f"/orders/{o}/invoices" for o in orders] + [f"/invoices/{i}" for i in invs] + \
           [f"/courier/s/{n}/claim" for n in delivered] + [f"/courier/s/{n}" for n in delivered] + \
           ["/courier/book"] + [f"/orders/{o}" for o in orders]:
    ravi.get(url)
for url in ["/partners/api", "/support"]:
    guest.get(url)
for url in ["/seller/tax", "/seller/invoices"]:
    seller.get(url)
courier.get("/driver/route")
courier.get(f"/driver/job/{numbers[-1]}")

# version 1.8: the menu with the profile, contact and help pages, pages written by the staff, the worker's pages
# (my work with news and holidays, colleagues, year statement, clock-in code), live help desk, e-invoice on the invoice
for url in ["/menu", "/menu?drawer=1", "/menu?q=track", "/menu?q=zzzzzz", "/contact", "/help", "/help?q=refund", "/help?q=zzzzzz",
            "/help/a/can-i-cancel-my-order", "/about", "/"]:
    guest.get(url)
    ravi.get(url)
neha = client("neha.gill@example.com", "Staff@2026")
for c8 in (hub, neha, eric, boss):
    for url in ["/staff", "/menu", "/menu?drawer=1", "/account", "/staff/directory", "/staff/statement", "/staff/clock-code?c=123456",
                "/staff/me", "/"]:
        c8.get(url)
for url in ["/support"] + [f"/support/{t}" for t in tickets] + [f"/invoices/{i}" for i in invs] + \
           [f"/tickets/b/{p}" for p in pnrs] + ["/account"]:
    ravi.get(url)
with store.db() as conn:
    gt = [r[0] for r in conn.execute("SELECT b.pnr FROM ticket_bookings b JOIN ticket_trips t ON t.id = b.trip_id JOIN "
                                     "ticket_services s ON s.id = t.service_id WHERE s.code LIKE 'GT%'")]
for p in gt:
    ravi.get(f"/tickets/b/{p}")
courier.get("/driver/route")

# version 1.9: one search, the status page, the signature tool, the stars and files of the help desk, my usual way to pay,
# buy again and a new address, the swaps and first days of a worker, the seller's insights and CSV import
for url in ["/find", "/find?q=sheos", "/find?q=zzzzzz", "/status", "/partners/api", "/search?q=zzzzzz"]:
    guest.get(url)
    ravi.get(url)
for url in ["/account", "/checkout"] + [f"/support/{t}" for t in tickets] + [f"/orders/{o}" for o in orders] + \
           [f"/tickets/b/{p}" for p in pnrs[:2]] + [f"/courier/s/{n}" for n in numbers[:2]]:
    ravi.get(url)
for c9 in (hub, neha, eric, boss):
    c9.get("/staff")
for url in ["/seller/insights", "/seller/import", "/seller/products"]:
    seller.get(url)

# version 1.10: sign-in methods, devices, cards, invitations, questions and alerts, the map times, the courier queue,
# a worker's photo and job checklist, the page that finishes an account made with Google
for url in ["/login", "/signup"]:
    guest.get(url)
for url in ["/account/sign-in", "/account/devices", "/account/cards", "/account/invite", "/p/nova-pro-12",
            "/p/homeease-cooker"] + [f"/courier/s/{n}" for n in numbers[:2]] + [f"/tickets/b/{p}" for p in pnrs[:2]] + \
           [f"/support/{t}" for t in tickets]:
    ravi.get(url)
with guest.session_transaction() as sess:
    sess["sso_new"] = {"provider": "google", "who": {"subject": "1", "email": "x@y.example", "verified": True, "name": "X"},
                       "at": __import__("time").time(), "next": ""}
guest.get("/auth/complete")
for c10 in (hub, neha, eric, boss):
    c10.get("/staff")
courier.get(f"/driver/job/{numbers[0]}")
seller.get("/seller/questions")
seller.get("/seller/import")
seller.get("/seller/products/new")
seller.get("/seller/settings")
ravi.get("/rewards/games")
ravi.get("/meals")

# version 2.1: SMS sign-in and a new password by SMS, privacy choices, UPI, the maintenance message, the status page
for url in ["/login", "/login/phone", "/account/recover-phone", "/forgot", "/status"]:
    guest.get(url)
for url in ["/account/privacy"] + [f"/orders/{o}" for o in orders[:1]]:
    ravi.get(url)
guest.post("/login/phone", data={"csrf_token": __import__("support").token(guest, "/login/phone"), "step": "send",
                                 "country": "IN", "mobile": "9000000002"})
guest.get("/login/phone")
store.set_module(None, "courier_booking", "maintenance", "")
ravi.post("/courier/book", data={"csrf_token": __import__("support").token(ravi, "/account")})
store.set_module(None, "courier_booking", "live", "")
store.set_module(None, "all", "maintenance", "")
guest.get("/cart")
store.set_module(None, "all", "live", "")

# messages written in the Python code of the new modules
files = ["courier.py", "courier_views.py", "yopay.py", "pay_views.py", "rewards.py", "rewards_views.py", "blog.py",
         "blog_views.py", "taskboard.py", "board_views.py", "photocheck.py", "store.py", "tickets.py", "tickets_views.py",
         "worldwide.py", "chat.py", "learn.py", "world_views.py", "v5_views.py", "app.py",
         "staff.py", "staff_views.py", "workforce.py", "workforce_views.py", "v6_views.py", "v6b_views.py",
         "mobilemoney.py", "customs.py", "bankpay.py", "addresscheck.py", "idcheck.py", "translate.py",
         "people.py", "invoices.py", "providers.py", "partners.py", "courierplus.py", "gtfsrt.py", "helpdesk.py",
         "v7_views.py", "v7b_views.py", "routeplan.py",
         "services.py", "sitecontent.py", "holidays.py", "einvoice.py", "webhooks.py", "v8extra.py", "v8_views.py",
         "v9.py", "v9_views.py", "v10.py", "v10_views.py", "sso.py", "passkeys.py", "filescan.py", "v2_1.py", "v2_1_views.py", "v2_2.py", "v2_2_views.py"]
for name in files if ONLY_V3 else [f for f in os.listdir(ROOT) if f.endswith(".py")]:
    src = open(os.path.join(ROOT, name), encoding="utf-8").read()
    # Python joins adjacent strings before calling flash or ShopError.
    calls = (node for node in ast.walk(ast.parse(src)) if isinstance(node, ast.Call))
    for call in sorted(calls, key=lambda node: (node.lineno, node.col_offset)):
        func = getattr(call.func, "id", getattr(call.func, "attr", None))
        pos = {"ShopError": 0, "WrongCode": 0, "flash": 0, "notify": 2}.get(func)
        if pos is None or len(call.args) <= pos:
            continue
        arg = call.args[pos]
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            record(arg.value)
        elif isinstance(arg, ast.JoinedStr):
            indexes = iter(range(len(arg.values)))
            record("".join(part.value if isinstance(part, ast.Constant)
                           else "{%s}" % next(indexes) for part in arg.values))
import courier as C  # noqa: E402
import blog as B  # noqa: E402
import yopay as Y  # noqa: E402
import taskboard as T  # noqa: E402
for d in (C.KINDS, C.SERVICES, C.ZONE_NAMES, B.POST_CATEGORIES, Y.WALLET_KINDS, T.BOARD_COLUMNS, T.PRIORITIES):
    for v in d.values():
        record(v)
for v in C.VEHICLES.values():
    record(v[0])
import tickets as TK  # noqa: E402
for d in (TK.MODES, TK.CLASS_NAMES):
    for v in d.values():
        record(v)
for v in TK.TRIP_STEPS + [TK.HELD, TK.CONFIRMED, TK.CANCELLED, TK.EXPIRED, TK.COMPLETED, "Scheduled",
                          "Window", "Aisle", "Middle", "Lower", "Upper", "Side lower", "Side upper", "Single",
                          "Double (aisle)", "Double (window)", "Extra legroom", "Front row", "Lower deck", "Upper deck",
                          "Seats", "Business", "Economy", "Narrow-body jet", "Wide-body jet",
                          "Multi-axle AC Sleeper (2+1)", "AC Seater Push-back (2+2)"]:
    record(v)
for s in C.NETWORK_STEPS + [C.FAILED, C.CANCELLED, C.RETURNED]:
    record(s)
import helpdesk as HD  # noqa: E402
import people as PE  # noqa: E402
for d in (HD.TOPICS, HD.CLAIM_KINDS, PE.CONTRACT_KINDS, C.DELIVERY_WINDOWS):
    for v in d.values():
        record(v)
for v in list(PE.LEAVE_KINDS) + [c[0] for c in PE.COURSES.values()] + ["Open", "Answered", "Closed", "Waiting", "Paid",
                                                                       "Refused", "Safety check", "Tax invoice",
                                                                       "Bill of supply", "Credit note"]:
    record(v)
import holidays as HO  # noqa: E402
import services as SV  # noqa: E402
import sitecontent as SC  # noqa: E402
import staff as ST  # noqa: E402
import v8extra as V8  # noqa: E402
for v in [x[2] for x in SV.NAV] + [x[2] for x in SV.WORKER_PAGES] + [x[2] for x in SV.PUBLIC] + [x[2] for x in SV.ACCOUNT] + \
        list(SV.HOME_LABELS.values()) + list(SC.KB_TOPICS) + list(HO.HOLIDAY_KINDS.values()) + list(V8.ALERT_EFFECTS.values()) + \
        list(V8.VEHICLE_STATUS.values()) + [v[0] for v in ST.ROLES.values()] + list(ST.WORKER_KINDS.values()) + \
        ["My work", "My shop", "Yo services", "Shop by category", "My account", "Found", "Administrator", "Admin panel",
         "Order", "Parcel", "Question", "Ticket", "Customer", "Worker", "Page"] + \
        [a[1] for a in SC.DEFAULT_ARTICLES]:
    record(v)
import v9 as V9  # noqa: E402
for v in [x[1] for x in V9.ONBOARDING] + ["Asked", "Accepted", "Approved", "Rejected", "Working", "Problem", "Test mode",
                                         "Shop and accounts", "Background work", "Messages and webhooks", "Live timetables",
                                         "Backups", "Card payments", "No backup yet", "Courier GPS", "Live position from the operator",
                                         "Position from the timetable (demo)", "last position"]:
    record(v)
import v10 as V10  # noqa: E402
for v in [t for items in V10.ROLE_ONBOARDING.values() for _, t in items] + ["Job", "Password", "Passkey", "Servers",
                                                                          "Price drop: {0}", "Back in stock: {0}"]:
    record(v)
import v2_1 as V21  # noqa: E402
for v in [m[0] for m in V21.MODULES.values()] + [p[0] for p in V21.PURPOSES.values()] + \
        ["The whole site", "Maintenance", "Every part works", "We expect it back at {0}.",
         "{0} cannot be used right now because of maintenance. Please try again later.",
         "The site is closed for a short maintenance. Please come back soon."]:
    record(v)
import geo  # noqa: E402
for v in list(TK.WORLD_CLASS_NAMES.values()) + list(geo.KIND_NAMES.values()) + [TK.WAITLISTED, "Nearby region",
                                                                                "Whole country", "Waiting list"]:
    record(v)
# content is not interface text: blog posts, quiz questions, products and people are written in their own language
import json  # noqa: E402
with store.db() as conn:
    content = " ".join(" ".join(r) for r in conn.execute("SELECT title, summary, body, tags FROM posts"))
    content += " ".join(" ".join([r[0], r[2]] + json.loads(r[1])) for r in conn.execute(
        "SELECT question, options, explanation FROM quiz_questions"))
    content += " ".join(" ".join(r) for r in conn.execute("SELECT name, brand FROM products"))
    content += " ".join(r[0] for r in conn.execute("SELECT name FROM users"))
    content += " ".join(" ".join(r) for r in conn.execute("SELECT title, notes FROM board_tasks"))
    content += " ".join(" ".join(r) for r in conn.execute("SELECT name, code FROM ticket_operators"))
    content += " ".join(r[0] for r in conn.execute("SELECT name FROM ticket_passengers"))
    content += " ".join(" ".join(r) for r in conn.execute("SELECT name, about FROM product_texts"))
    content += " ".join(" ".join(r) for r in conn.execute("SELECT title, body FROM staff_news"))          # version 1.8
    content += " ".join(" ".join(r) for r in conn.execute("SELECT title, body FROM site_pages WHERE slug != 'about'"))
    content += " ".join(" ".join(r) for r in conn.execute("SELECT header, details FROM gtfs_alerts"))
    content += " ".join(" ".join(r) for r in conn.execute("SELECT name, value FROM site_contacts"))
    content += " " + " ".join(d[2] for d in SC.CONTACT_FIELDS.values())
    content += " ".join(r[0] for r in conn.execute("SELECT body FROM chat_messages"))
    content += " ".join(r[0] for r in conn.execute("SELECT value FROM content_texts"))                    # version 1.9
    content += " ".join(" ".join(r) for r in conn.execute("SELECT draft_title, draft_body FROM site_pages"))
    content += " ".join(" ".join(r) for r in conn.execute("SELECT q, fixed FROM search_log"))
    content += " ".join(r[0] for r in conn.execute("SELECT note FROM support_ratings"))
    content += " ".join(" ".join(r) for r in conn.execute("SELECT question, answer FROM product_questions"))   # version 1.10
    content += " ".join(" ".join(r) for r in conn.execute("SELECT device, how FROM user_sessions"))
content = " ".join(content.replace("*", "").replace("#", "").split())
seen = [t for t in seen if t not in content]
print("\n".join(seen))
print(len(seen), "missing for", LANG, file=sys.stderr)
