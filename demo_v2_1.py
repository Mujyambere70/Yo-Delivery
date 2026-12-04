"""
demo_v2_1.py - the demo content of version 2.1, added once to a new database or to a database of an earlier version
(the same "claim a settings key" rule as demo_v3.py ... demo_v10.py). All people and numbers are fictional.

    * privacy choices of the demo customer (marketing off, recommendations on) with their log
    * three pairs of searches that learned "words of the same meaning" and wait for the staff
    * the audit trail filled from the money, access, content and partner tables (a hash chain)
    * two documents waiting in the queue for the tax services (an e-invoice for India, a UPD for Russia)
    * one earlier alert about unusual numbers (failed sign-ins two days ago)
"""

from datetime import datetime, timedelta

from core import ShopError, now


def ensure_v2_1(store):
    with store.db() as conn:
        claimed = conn.execute("INSERT INTO settings (key, value) VALUES ('v2_1_demo', ?) ON CONFLICT (key) DO NOTHING",
                               (now(),)).rowcount
        if not claimed:
            return False
    for part in (_consents, _learned, _audit, _documents, _anomaly):
        try:
            part(store)
        except (ShopError, LookupError, TypeError, ValueError):     # the demo goes on without this part
            pass
    return True


def _ago(**kw):
    return (datetime.now() - timedelta(**kw)).strftime("%Y-%m-%d %H:%M:%S")


def _consents(store):
    u = store.find_user("demo@example.com")
    if u:
        store.set_consent(u["id"], "marketing", False, "203.0.113.10")
        store.set_consent(u["id"], "personalisation", True, "203.0.113.10")


def _learned(store):
    with store.db() as conn:
        for miss, hit, times in (("mobail", "mobile", 5), ("sneekers", "sneakers", 4), ("наушник беспров", "наушники", 3)):
            conn.execute("INSERT INTO search_learn (miss, hit, times, last_at) VALUES (?, ?, ?, ?) ON CONFLICT (miss, hit) "
                         "DO NOTHING", (miss, hit, times, _ago(hours=times)))


def _audit(store):
    store.collect_audit()


def _documents(store):
    with store.db() as conn:
        rows = [r[0] for r in conn.execute("SELECT id FROM invoices ORDER BY id LIMIT 2")]
    if rows:
        store.queue_einvoice(rows[0])
        store.queue_upd(rows[-1])


def _anomaly(store):
    with store.db() as conn:
        conn.execute("INSERT INTO anomalies (metric, at, value, expected, z, note) VALUES ('logins_failed', ?, 31, 2.4, 6.2, "
                     "'demo: a password-guessing try from one network, stopped by the limits')", (_ago(days=2, hours=3),))
