import os, re, tempfile, unittest
from datetime import timedelta
_d = tempfile.mkdtemp()
os.environ["DATABASE_PATH"] = os.path.join(_d, "t.db")

if os.environ.get("TEST_PG_SHIM") == "1":
    # Fake psycopg2 on top of SQLite: exercises the Postgres code path (placeholders, RETURNING id, DDL list,
    # advisory locks) without a Postgres server. It does NOT prove real Postgres semantics.
    import sys, types, sqlite3 as _s

    class _FC:
        def __init__(self, c):
            self.c, self.rowcount, self.rows, self.cur = c, -1, None, None

        def execute(self, sql, params=()):
            assert "?" not in sql, "placeholder must be converted to %s"
            sql = sql.replace("%s", "?")
            if "pg_advisory" in sql or sql.strip().startswith("ALTER TABLE"):
                self.rows, self.cur, self.rowcount = [(1,)], None, 0
                return
            sql = sql.replace("BIGSERIAL PRIMARY KEY", "INTEGER PRIMARY KEY").replace("BIGINT", "INTEGER")
            ret = sql.rstrip().endswith("RETURNING id")
            if ret:
                sql = sql.rstrip()[:-len(" RETURNING id")]
            self.cur = self.c.execute(sql, tuple(params))
            self.rowcount = self.cur.rowcount
            self.rows = [(self.cur.lastrowid,)] if ret else None

        def fetchone(self):
            return self.rows[0] if self.rows is not None else self.cur.fetchone()

        def fetchall(self):
            return self.cur.fetchall()

    class _FConn:
        def __init__(self):
            self.c = _s.connect(os.environ["DATABASE_PATH"])
            self.c.row_factory = _s.Row

        def cursor(self):
            return _FC(self.c)

        def commit(self): self.c.commit()
        def rollback(self): self.c.rollback()
        def close(self): self.c.close()

    _p = types.ModuleType("psycopg2")
    _p.connect = lambda url, **kw: _FConn()
    _p.IntegrityError = _s.IntegrityError
    _p.extras = types.ModuleType("psycopg2.extras")
    _p.extras.DictCursor = object
    sys.modules["psycopg2"], sys.modules["psycopg2.extras"] = _p, _p.extras
    os.environ["DATABASE_URL"] = "postgresql://u:p@localhost/db"
import app as A


def tok(c, url):
    return re.search(r'name="_csrf" value="([^"]+)"', c.get(url).get_data(as_text=True)).group(1)


def post(c, url, data, page=None):
    data = dict(data, _csrf=tok(c, page or url))
    return c.post(url, data=data, follow_redirects=True)


def mk(email, shop="Shop"):
    c = A.app.test_client()
    post(c, "/register", dict(shop_name=shop, owner_name="O", email=email, mobile="9876500000", password="password1", confirm="password1"))
    post(c, "/login", dict(email=email, password="password1"))
    return c


def day(n):
    return (A.today() + timedelta(days=n)).isoformat()


class T(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = mk("a@x.com", "Sri Lakshmi")
        cls.o = mk("b@x.com", "Other")

    def bal(self, cid):
        with A.app.test_request_context():
            A.g.sid = 1
            return A.cust_info(A.db().execute("SELECT * FROM customers WHERE id=?", (cid,)).fetchone())

    def test_a_flow(self):
        c = self.c
        r = post(c, "/customers/add", dict(name="Rahul Patil", mobile="9876543210", opening_balance="500"))
        self.assertIn("Customer saved", r.get_data(as_text=True))
        cid = 1
        self.assertEqual(self.bal(cid)["balance"], 50000)
        # spec example
        for amt, d, due in [("800", -4, -1), ("500", -3, 5)]:
            post(c, "/transactions/new", dict(type="credit", customer_id=cid, amount=amt, txn_date=day(d), due_date=day(due)))
        post(c, "/transactions/new", dict(type="payment", customer_id=cid, amount="300", txn_date=day(-2), payment_mode="Cash"))
        post(c, "/transactions/new", dict(type="credit", customer_id=cid, amount="200", txn_date=day(-1), due_date=day(9)))
        post(c, "/transactions/new", dict(type="payment", customer_id=cid, amount="500", txn_date=day(0), payment_mode="UPI"))
        b = self.bal(cid)
        self.assertEqual(b["balance"], 120000)  # 500+800+500-300+200-500
        # FIFO: opening(due +7) 500, 800 (due -1), 500, 200 ; payments 800 consume oldest due first (800 due -1, then 300 of opening? no:
        self.assertEqual(sum(d["remaining"] for d in b["open"]), 120000)
        self.assertEqual(b["due_status"], "Not Due" if b["overdue_amount"] == 0 else "Overdue")
        self.assertEqual(b["overdue_amount"], 0)  # 800 credit due yesterday fully paid by oldest-first
        self.assertFalse(b["partial"])  # 800 paid exactly clears the 800 credit that was due first
        self.assertEqual(sorted(d["remaining"] for d in b["open"]), [20000, 50000, 50000])
        # invalid amounts
        for bad in ["0", "-5", "abc", "1.234", ""]:
            r = post(c, "/transactions/new", dict(type="credit", customer_id=cid, amount=bad, txn_date=day(0)))
            self.assertIn("Amount must be greater", r.get_data(as_text=True))
        r = post(c, "/transactions/new", dict(type="credit", customer_id=cid, amount="5", txn_date=day(3)))
        self.assertIn("not in the future", r.get_data(as_text=True))
        # overpayment needs confirmation
        r = post(c, "/transactions/new", dict(type="payment", customer_id=cid, amount="1500", txn_date=day(0), payment_mode="Cash"))
        self.assertIn("advance", r.get_data(as_text=True))
        self.assertEqual(self.bal(cid)["balance"], 120000)
        post(c, "/transactions/new", dict(type="payment", customer_id=cid, amount="1500", txn_date=day(0), payment_mode="Cash", confirm_over="1"))
        b = self.bal(cid)
        self.assertEqual(b["balance"], -30000)
        self.assertEqual(b["due_status"], "Advance")
        # reversal keeps history and restores balance
        last = A.sqlite3.connect(A.DB_PATH).execute("SELECT MAX(id) FROM transactions").fetchone()[0]
        post(c, f"/transactions/{last}/reverse", dict(reason="typo"), page=f"/customers/{cid}/statement")
        self.assertEqual(self.bal(cid)["balance"], 120000)
        post(c, f"/transactions/{last}/reverse", dict(reason="again"), page=f"/customers/{cid}/statement")
        n = A.sqlite3.connect(A.DB_PATH).execute("SELECT COUNT(*) FROM transactions WHERE reverses_id=?", (last,)).fetchone()[0]
        self.assertEqual(n, 1)
        # pages render
        for u in ["/dashboard", "/customers", f"/customers/{cid}/statement", f"/customers/{cid}/statement?range=7&kind=credit", "/transactions", "/due-list",
                  "/reminders", "/reports", "/settings", "/transactions/new?type=payment&customer_id=1", f"/customers/{cid}/edit", "/customers/add"]:
            self.assertEqual(c.get(u).status_code, 200, u)
        pdf = c.get(f"/customers/{cid}/statement.pdf")
        self.assertTrue(pdf.data.startswith(b"%PDF"))
        for k in ["daily", "monthly", "collection", "transactions", "outstanding", "overdue"]:
            self.assertEqual(c.get(f"/reports?kind={k}").status_code, 200, k)
            self.assertIn("csv", c.get(f"/reports?kind={k}&csv=1").mimetype)

    def test_b_overdue_and_reminder(self):
        c = self.c
        post(c, "/customers/add", dict(name="Amit Desai", mobile="9876543212"))
        cid = 2
        post(c, "/transactions/new", dict(type="credit", customer_id=cid, amount="1200", txn_date=day(-12), due_date=day(-5)))
        post(c, "/transactions/new", dict(type="payment", customer_id=cid, amount="500", txn_date=day(-4), payment_mode="UPI"))
        b = self.bal(cid)
        self.assertEqual((b["balance"], b["due_status"], b["overdue_days"], b["overdue_amount"]), (70000, "Overdue", 5, 70000))
        r = post(c, f"/reminders/prepare/{cid}", dict(type="WhatsApp"), page="/due-list")
        h = r.get_data(as_text=True)
        self.assertIn("wa.me/919876543212", h)
        self.assertIn("Amit", h)
        self.assertIn("%E2%82%B9700", h)  # amount in message
        r = post(c, f"/reminders/prepare/{cid}", dict(type="WhatsApp"), page="/due-list")
        self.assertIn("already reminded", r.get_data(as_text=True))
        post(c, "/reminders/1/status", dict(status="Sent"), page="/reminders")
        self.assertIn("Sent", c.get("/reminders").get_data(as_text=True))
        self.assertIn("Amit Desai", c.get("/due-list?f=Overdue").get_data(as_text=True))

    def test_c_duplicate_mobile_and_validation(self):
        c = self.c
        r = post(c, "/customers/add", dict(name="Dup", mobile="98765 43210"))
        self.assertIn("already exists", r.get_data(as_text=True))
        r = post(c, "/customers/add", dict(name="Bad", mobile="12345"))
        self.assertIn("valid 10-digit", r.get_data(as_text=True))

    def test_d_isolation_and_security(self):
        o = self.o
        for u in ["/customers/1/statement", "/customers/1/statement.pdf", "/customers/1/edit"]:
            self.assertEqual(o.get(u).status_code, 404, u)
        r = o.post("/transactions/1/reverse", data=dict(reason="x", _csrf=tok(o, "/settings")))
        self.assertEqual(r.status_code, 404)
        r = post(o, "/transactions/new", dict(type="credit", customer_id=1, amount="10", txn_date=day(0)))
        self.assertIn("Select an active customer", r.get_data(as_text=True))
        self.assertEqual(o.post("/backup", data=dict(_csrf=tok(o, "/settings"))).status_code, 302 if A.PG else 403)
        self.assertEqual(self.c.post("/customers/1/toggle", data={}).status_code, 400)  # no CSRF
        anon = A.app.test_client()
        self.assertEqual(anon.get("/dashboard").status_code, 302)
        for f in ["app.py", "secret.key", "digital_khata.db", "t.db"]:
            self.assertEqual(anon.get("/static/" + f).status_code, 404)
        self.assertEqual(anon.get("/static/style.css").status_code, 200)
        self.assertEqual(self.c.post("/backup", data=dict(_csrf=tok(self.c, "/settings"))).status_code, 302 if A.PG else 200)
        self.assertIn("ok", self.c.get("/healthz").get_data(as_text=True))

    def test_e_xss_escaped(self):
        c = self.c
        post(c, "/customers/add", dict(name="<script>alert(1)</script>", mobile="9123456789"))
        h = c.get("/customers").get_data(as_text=True)
        self.assertNotIn("<script>alert(1)", h)

    def test_money_format(self):
        self.assertEqual(A.money(123456700), "₹12,34,567")
        self.assertEqual(A.money(80000), "₹800")
        self.assertEqual(A.money(-5050), "-₹50.50")


if __name__ == "__main__":
    unittest.main(verbosity=2)
