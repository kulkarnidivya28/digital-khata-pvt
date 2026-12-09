"""Digital Khata - credit & payment ledger for Kirana shops. Flask + SQLite.
Flat layout: every file lives in one folder (templates, css, js included)."""
import csv, hmac, io, os, re, secrets, sqlite3, tempfile, time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import wraps
from urllib.parse import quote
from xml.sax.saxutils import escape as xesc

from flask import (Flask, Response, abort, flash, g, redirect, render_template,
                   request, send_file, send_from_directory, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DATABASE_PATH", os.path.join(BASE, "digital_khata.db"))
IST = timezone(timedelta(hours=5, minutes=30))
MODES = ["Cash", "UPI", "Google Pay", "PhonePe", "Bank Transfer", "Other"]


def _database_url():
    """Supabase/Postgres if configured, otherwise local SQLite."""
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        proj, pw = os.environ.get("SUPABASE_URL", "").strip(), os.environ.get("SUPABASE_DB_PASSWORD", "")
        m = re.match(r"https://([a-z0-9]+)\.supabase\.co/?$", proj)
        if m and pw:  # direct connection (IPv6 only on Supabase - prefer the pooler string in DATABASE_URL)
            url = f"postgresql://postgres:{quote(pw, safe='')}@db.{m.group(1)}.supabase.co:5432/postgres"
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url and "sslmode=" not in url:
        url += ("&" if "?" in url else "?") + "sslmode=require"
    return url


DATABASE_URL = _database_url()
PG = bool(DATABASE_URL)
if PG:
    import psycopg2
    import psycopg2.extras
    DB_ERRORS = (sqlite3.IntegrityError, psycopg2.IntegrityError)
else:
    DB_ERRORS = (sqlite3.IntegrityError,)
RETURNING_TABLES = {"shopkeepers", "customers", "transactions", "reminders", "audit_logs"}


def today():
    return datetime.now(IST).date()


def _secret():
    k = os.environ.get("SECRET_KEY")
    if k:
        return k
    p = os.path.join(os.path.dirname(DB_PATH), "secret.key")
    if not os.path.exists(p):
        with open(p, "w") as f:
            f.write(secrets.token_hex(32))
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
    with open(p) as f:
        return f.read().strip()


app = Flask(__name__, template_folder=BASE, static_folder=None)
app.config.update(
    SECRET_KEY=_secret(), SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE") == "1",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8), MAX_CONTENT_LENGTH=1024 * 1024)
if os.environ.get("TRUSTED_PROXY") == "1":
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

SCHEMA = """
CREATE TABLE IF NOT EXISTS shopkeepers(id INTEGER PRIMARY KEY, shop_name TEXT NOT NULL, owner_name TEXT NOT NULL,
 email TEXT NOT NULL UNIQUE, mobile TEXT NOT NULL, password_hash TEXT NOT NULL, address TEXT DEFAULT '', created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS shop_settings(shopkeeper_id INTEGER PRIMARY KEY REFERENCES shopkeepers(id),
 shop_mobile TEXT DEFAULT '', default_due_days INTEGER NOT NULL DEFAULT 7, cooldown_hours INTEGER NOT NULL DEFAULT 24);
CREATE TABLE IF NOT EXISTS customers(id INTEGER PRIMARY KEY, shopkeeper_id INTEGER NOT NULL REFERENCES shopkeepers(id),
 code TEXT NOT NULL, name TEXT NOT NULL, mobile TEXT NOT NULL, address TEXT DEFAULT '',
 opening_balance INTEGER NOT NULL DEFAULT 0 CHECK(opening_balance>=0), opening_due TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'Active' CHECK(status IN ('Active','Inactive')), created_at TEXT NOT NULL,
 UNIQUE(shopkeeper_id, code));
CREATE TABLE IF NOT EXISTS transactions(id INTEGER PRIMARY KEY, shopkeeper_id INTEGER NOT NULL REFERENCES shopkeepers(id),
 customer_id INTEGER NOT NULL REFERENCES customers(id),
 type TEXT NOT NULL CHECK(type IN ('CREDIT','PAYMENT','ADJUSTMENT','REVERSAL')),
 effect INTEGER NOT NULL CHECK(effect IN (1,-1)), amount INTEGER NOT NULL CHECK(amount>0),
 txn_date TEXT NOT NULL, due_date TEXT, payment_mode TEXT, description TEXT DEFAULT '', notes TEXT DEFAULT '',
 reverses_id INTEGER REFERENCES transactions(id), created_at TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS one_reversal ON transactions(reverses_id) WHERE reverses_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS tx_cust ON transactions(shopkeeper_id, customer_id, txn_date);
CREATE TABLE IF NOT EXISTS reminders(id INTEGER PRIMARY KEY, shopkeeper_id INTEGER NOT NULL REFERENCES shopkeepers(id),
 customer_id INTEGER NOT NULL REFERENCES customers(id), type TEXT NOT NULL CHECK(type IN ('WhatsApp','SMS')),
 message TEXT NOT NULL, amount INTEGER NOT NULL, reminder_date TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'Prepared' CHECK(status IN ('Prepared','Sent','Failed')));
CREATE TABLE IF NOT EXISTS audit_logs(id INTEGER PRIMARY KEY, shopkeeper_id INTEGER, action TEXT NOT NULL,
 detail TEXT DEFAULT '', created_at TEXT NOT NULL);
"""


PG_DDL = """
CREATE TABLE IF NOT EXISTS shopkeepers(id BIGSERIAL PRIMARY KEY, shop_name TEXT NOT NULL, owner_name TEXT NOT NULL,
 email TEXT NOT NULL UNIQUE, mobile TEXT NOT NULL, password_hash TEXT NOT NULL, address TEXT DEFAULT '', created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS shop_settings(shopkeeper_id BIGINT PRIMARY KEY REFERENCES shopkeepers(id),
 shop_mobile TEXT DEFAULT '', default_due_days INTEGER NOT NULL DEFAULT 7, cooldown_hours INTEGER NOT NULL DEFAULT 24);
CREATE TABLE IF NOT EXISTS customers(id BIGSERIAL PRIMARY KEY, shopkeeper_id BIGINT NOT NULL REFERENCES shopkeepers(id),
 code TEXT NOT NULL, name TEXT NOT NULL, mobile TEXT NOT NULL, address TEXT DEFAULT '',
 opening_balance BIGINT NOT NULL DEFAULT 0 CHECK(opening_balance>=0), opening_due TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'Active' CHECK(status IN ('Active','Inactive')), created_at TEXT NOT NULL,
 UNIQUE(shopkeeper_id, code));
CREATE TABLE IF NOT EXISTS transactions(id BIGSERIAL PRIMARY KEY, shopkeeper_id BIGINT NOT NULL REFERENCES shopkeepers(id),
 customer_id BIGINT NOT NULL REFERENCES customers(id),
 type TEXT NOT NULL CHECK(type IN ('CREDIT','PAYMENT','ADJUSTMENT','REVERSAL')),
 effect INTEGER NOT NULL CHECK(effect IN (1,-1)), amount BIGINT NOT NULL CHECK(amount>0),
 txn_date TEXT NOT NULL, due_date TEXT, payment_mode TEXT, description TEXT DEFAULT '', notes TEXT DEFAULT '',
 reverses_id BIGINT REFERENCES transactions(id), created_at TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS one_reversal ON transactions(reverses_id) WHERE reverses_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS tx_cust ON transactions(shopkeeper_id, customer_id, txn_date);
CREATE TABLE IF NOT EXISTS reminders(id BIGSERIAL PRIMARY KEY, shopkeeper_id BIGINT NOT NULL REFERENCES shopkeepers(id),
 customer_id BIGINT NOT NULL REFERENCES customers(id), type TEXT NOT NULL CHECK(type IN ('WhatsApp','SMS')),
 message TEXT NOT NULL, amount BIGINT NOT NULL, reminder_date TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'Prepared' CHECK(status IN ('Prepared','Sent','Failed')));
CREATE TABLE IF NOT EXISTS audit_logs(id BIGSERIAL PRIMARY KEY, shopkeeper_id BIGINT, action TEXT NOT NULL,
 detail TEXT DEFAULT '', created_at TEXT NOT NULL);
ALTER TABLE shopkeepers ENABLE ROW LEVEL SECURITY;
ALTER TABLE shop_settings ENABLE ROW LEVEL SECURITY;
ALTER TABLE customers ENABLE ROW LEVEL SECURITY;
ALTER TABLE transactions ENABLE ROW LEVEL SECURITY;
ALTER TABLE reminders ENABLE ROW LEVEL SECURITY;
ALTER TABLE audit_logs ENABLE ROW LEVEL SECURITY
"""


class _Cur:
    """Gives a psycopg2 cursor the bits of the sqlite3 cursor API this app uses."""
    def __init__(self, cur, lastrowid=None):
        self._c, self.lastrowid = cur, lastrowid
        self.rowcount = cur.rowcount

    def fetchone(self):
        return self._c.fetchone()

    def fetchall(self):
        return self._c.fetchall()

    def __iter__(self):
        return iter(self._c.fetchall())


class PGConn:
    def __init__(self):
        self.raw = psycopg2.connect(DATABASE_URL, connect_timeout=10, cursor_factory=psycopg2.extras.DictCursor)

    def execute(self, sql, params=()):
        sql = sql.replace("?", "%s")
        m = re.match(r"\s*INSERT INTO (\w+)", sql)
        ret = bool(m and m.group(1) in RETURNING_TABLES)
        if ret:
            sql += " RETURNING id"
        cur = self.raw.cursor()
        cur.execute(sql, tuple(params))
        return _Cur(cur, cur.fetchone()[0] if ret else None)

    def commit(self):
        self.raw.commit()

    def close(self):
        try:
            self.raw.close()
        except Exception:
            pass


def connect():
    if PG:
        return PGConn()
    c = sqlite3.connect(DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c


def init_db():
    if PG:
        c = PGConn()
        c.execute("SELECT pg_advisory_lock(727272)")  # several workers may boot at once
        for stmt in [x.strip() for x in PG_DDL.split(";") if x.strip()]:
            c.execute(stmt)
        c.commit()
        c.execute("SELECT pg_advisory_unlock(727272)")
        c.close()
        return
    c = sqlite3.connect(DB_PATH)
    c.executescript(SCHEMA)
    try:
        c.execute("PRAGMA journal_mode=WAL")
    except sqlite3.DatabaseError:
        pass
    c.commit()
    c.close()


def db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def _close(_):
    d = g.pop("db", None)
    if d:
        d.close()


def now_s():
    return datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")


def audit(action, detail="", sid=None):
    db().execute("INSERT INTO audit_logs(shopkeeper_id,action,detail,created_at) VALUES(?,?,?,?)",
                 (sid or session.get("sid"), action, detail[:300], now_s()))


# ---------- formatting helpers ----------
def money(p):
    p = int(p or 0)
    neg, p = p < 0, abs(p)
    r, paise = divmod(p, 100)
    s = str(r)
    if len(s) > 3:
        s = re.sub(r"(\d)(?=(\d\d)+$)", r"\1,", s[:-3]) + "," + s[-3:]
    return ("-" if neg else "") + "₹" + s + (f".{paise:02d}" if paise else "")


def rs(p):
    p = int(p or 0)
    return ("-" if p < 0 else "") + f"{abs(p) // 100}.{abs(p) % 100:02d}"


def dmy(s):
    try:
        return date.fromisoformat(s).strftime("%d-%m-%Y") if s else ""
    except ValueError:
        return s or ""


def txn_code(i):
    return f"TXN-{int(i):06d}"


def wa_link(mobile, msg):
    return f"https://wa.me/91{mobile}?text={quote(msg, safe='')}"


def sms_link(mobile, msg):
    return f"sms:+91{mobile}?body={quote(msg, safe='')}"


app.jinja_env.filters.update(money=money, dmy=dmy, txn_code=txn_code, wa=wa_link, sms=sms_link)


def csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_hex(16)
    return session["_csrf"]


@app.context_processor
def _ctx():
    return dict(csrf_token=csrf_token, shop=getattr(g, "shop", None), MODES=MODES, today=today().isoformat())


@app.before_request
def _csrf():
    if request.method == "POST":
        if not hmac.compare_digest(request.form.get("_csrf", ""), session.get("_csrf", "")):
            abort(400)


@app.after_request
def _headers(r):
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["X-Frame-Options"] = "DENY"
    r.headers["Referrer-Policy"] = "same-origin"
    r.headers["Content-Security-Policy"] = ("default-src 'self'; script-src 'self' https://cdn.jsdelivr.net; "
                                            "style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'")
    if request.endpoint != "static_files":
        r.headers["Cache-Control"] = "no-store"
    return r


def login_required(f):
    @wraps(f)
    def w(*a, **k):
        sid = session.get("sid")
        if not sid:
            return redirect(url_for("login"))
        g.sid = sid
        g.shop = db().execute("SELECT s.*, ss.shop_mobile, ss.default_due_days, ss.cooldown_hours FROM shopkeepers s "
                              "JOIN shop_settings ss ON ss.shopkeeper_id=s.id WHERE s.id=?", (sid,)).fetchone()
        if not g.shop:
            session.clear()
            return redirect(url_for("login"))
        return f(*a, **k)
    return w


STATIC_OK = {"style.css", "script.js"}


@app.route("/static/<name>")
def static_files(name):
    if name not in STATIC_OK:
        abort(404)
    return send_from_directory(BASE, name, max_age=3600)


@app.route("/healthz")
def healthz():
    try:
        db().execute("SELECT 1").fetchone()
    except Exception:
        return "database unreachable", 503
    return "ok " + ("postgres" if PG else "sqlite")


# ---------- parsing / validation ----------
def parse_amount(s):
    try:
        d = Decimal((s or "").strip().replace(",", ""))
    except InvalidOperation:
        return None
    if not d.is_finite() or d <= 0 or d > Decimal("10000000") or d.as_tuple().exponent < -2:
        return None
    return int(d * 100)


def parse_date(s):
    try:
        return date.fromisoformat((s or "").strip())
    except ValueError:
        return None


def clean_mobile(s):
    s = re.sub(r"[\s-]", "", s or "")
    s = re.sub(r"^(\+91|91|0)(?=\d{10}$)", "", s)
    return s if re.fullmatch(r"[6-9]\d{9}", s) else None


# ---------- ledger engine ----------
def compute(cust, txns):
    """Balance, FIFO (oldest-due-first) allocation, due status for one customer."""
    t = today().isoformat()
    rev = {x["reverses_id"] for x in txns if x["type"] == "REVERSAL"}
    live = [x for x in txns if x["type"] != "REVERSAL" and x["id"] not in rev]
    given = sum(x["amount"] for x in live if x["effect"] == 1)
    received = sum(x["amount"] for x in live if x["effect"] == -1)
    balance = cust["opening_balance"] + given - received
    debts = []
    if cust["opening_balance"] > 0:
        debts.append(dict(due=cust["opening_due"], date=cust["created_at"][:10], id=0, amount=cust["opening_balance"]))
    for x in live:
        if x["effect"] == 1:
            debts.append(dict(due=x["due_date"] or x["txn_date"], date=x["txn_date"], id=x["id"], amount=x["amount"]))
    debts.sort(key=lambda d: (d["due"], d["date"], d["id"]))
    pool = received
    for d in debts:
        take = min(pool, d["amount"])
        d["remaining"] = d["amount"] - take
        pool -= take
    open_ = [d for d in debts if d["remaining"] > 0]
    over = [d for d in open_ if d["due"] < t]
    if balance < 0:
        status = "Advance"
    elif balance == 0:
        status = "Paid"
    elif over:
        status = "Overdue"
    elif any(d["due"] == t for d in open_):
        status = "Due Today"
    else:
        status = "Not Due"
    return dict(balance=balance, given=given, received=received, due_status=status, open=open_,
                overdue_amount=sum(d["remaining"] for d in over),
                overdue_days=(today() - date.fromisoformat(over[0]["due"])).days if over else 0,
                next_due=open_[0]["due"] if open_ else None,
                partial=balance > 0 and any(d["remaining"] < d["amount"] for d in open_), live_ids=rev)


def load_all():
    d = db()
    custs = d.execute("SELECT * FROM customers WHERE shopkeeper_id=? ORDER BY LOWER(name)", (g.sid,)).fetchall()
    by = {}
    for x in d.execute("SELECT * FROM transactions WHERE shopkeeper_id=? ORDER BY txn_date,id", (g.sid,)):
        by.setdefault(x["customer_id"], []).append(x)
    return [{**dict(c), **compute(c, by.get(c["id"], []))} for c in custs], by


def get_customer(cid):
    if not 0 < cid < 2 ** 31:
        abort(404)
    c = db().execute("SELECT * FROM customers WHERE id=? AND shopkeeper_id=?", (cid, g.sid)).fetchone()
    if not c:
        abort(404)
    return c


def cust_txns(cid):
    return db().execute("SELECT * FROM transactions WHERE customer_id=? AND shopkeeper_id=? ORDER BY txn_date,id",
                        (cid, g.sid)).fetchall()


def cust_info(c):
    return {**dict(c), **compute(c, cust_txns(c["id"]))}


def statement_rows(c, txns):
    bal, rows = c["opening_balance"], []
    rev = {x["reverses_id"] for x in txns if x["type"] == "REVERSAL"}
    for x in txns:
        bal += x["effect"] * x["amount"]
        rows.append({**dict(x), "balance": bal, "reversed": x["id"] in rev})
    return rows


def period(a):
    r, t = a.get("range", "all"), today()
    if r == "today":
        return t, t
    if r == "7":
        return t - timedelta(days=6), t
    if r == "30":
        return t - timedelta(days=29), t
    if r == "month":
        return t.replace(day=1), t
    if r == "custom":
        return parse_date(a.get("from")), parse_date(a.get("to"))
    return None, None


def filtered_rows(c, a):
    rows = statement_rows(c, cust_txns(c["id"]))
    f, t = period(a)
    if f:
        rows = [r for r in rows if r["txn_date"] >= f.isoformat()]
    if t:
        rows = [r for r in rows if r["txn_date"] <= t.isoformat()]
    k = a.get("kind")
    if k == "credit":
        rows = [r for r in rows if r["effect"] == 1]
    elif k == "payment":
        rows = [r for r in rows if r["effect"] == -1]
    return rows


# ---------- auth ----------
FAILS = {}


@app.route("/")
def index():
    return redirect(url_for("dashboard" if session.get("sid") else "login"))


@app.route("/register", methods=["GET", "POST"])
def register():
    if os.environ.get("ALLOW_REGISTER", "1") != "1":
        abort(404)
    if request.method == "POST":
        f = request.form
        shop_name, owner, email = f.get("shop_name", "").strip(), f.get("owner_name", "").strip(), f.get("email", "").strip().lower()
        mobile, pw = clean_mobile(f.get("mobile")), f.get("password", "")
        err = None
        if not shop_name or not owner:
            err = "Shop name and owner name are required."
        elif not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            err = "Enter a valid email address."
        elif not mobile:
            err = "Enter a valid 10-digit Indian mobile number."
        elif len(pw) < 8:
            err = "Password must be at least 8 characters."
        elif pw != f.get("confirm"):
            err = "Passwords do not match."
        elif db().execute("SELECT 1 FROM shopkeepers WHERE email=?", (email,)).fetchone():
            err = "This email is already registered."
        if err:
            flash(err, "error")
            return render_template("register.html", f=f)
        cur = db().execute("INSERT INTO shopkeepers(shop_name,owner_name,email,mobile,password_hash,address,created_at) VALUES(?,?,?,?,?,?,?)",
                           (shop_name[:80], owner[:80], email, mobile, generate_password_hash(pw), f.get("address", "").strip()[:200], now_s()))
        db().execute("INSERT INTO shop_settings(shopkeeper_id,shop_mobile) VALUES(?,?)", (cur.lastrowid, mobile))
        audit("register", email, cur.lastrowid)
        db().commit()
        flash("Account created. Please log in.", "ok")
        return redirect(url_for("login"))
    return render_template("register.html", f={})


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        key, now = (request.remote_addr, email), time.time()
        FAILS[key] = [x for x in FAILS.get(key, []) if now - x < 600]
        if len(FAILS[key]) >= 5:
            flash("Too many failed attempts. Try again in 10 minutes.", "error")
            return render_template("login.html"), 429
        u = db().execute("SELECT * FROM shopkeepers WHERE email=?", (email,)).fetchone()
        if u and check_password_hash(u["password_hash"], request.form.get("password", "")):
            FAILS.pop(key, None)
            session.clear()
            session.permanent = True
            session["sid"] = u["id"]
            csrf_token()
            audit("login", email, u["id"])
            db().commit()
            return redirect(url_for("dashboard"))
        FAILS[key].append(now)
        flash("Wrong email or password.", "error")
    return render_template("login.html")


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---------- dashboard ----------
@app.route("/dashboard")
@login_required
def dashboard():
    custs, by = load_all()
    t = today()
    given = sum(c["given"] for c in custs) + sum(c["opening_balance"] for c in custs)
    received = sum(c["received"] for c in custs)
    owed = sum(c["balance"] for c in custs if c["balance"] > 0)
    overdue = [c for c in custs if c["due_status"] == "Overdue"]
    rev = {x["reverses_id"] for l in by.values() for x in l if x["type"] == "REVERSAL"}
    live = [x for l in by.values() for x in l if x["type"] != "REVERSAL" and x["id"] not in rev]
    months = []
    y, m = t.year, t.month
    for _ in range(6):
        months.append(f"{y}-{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    months.reverse()
    mg = {k: 0 for k in months}
    mr = dict(mg)
    for x in live:
        k = x["txn_date"][:7]
        if k in mg:
            (mg if x["effect"] == 1 else mr)[k] += x["amount"]
    top = sorted([c for c in custs if c["balance"] > 0], key=lambda c: -c["balance"])[:5]
    stat = {s: sum(1 for c in custs if c["due_status"] == s) for s in ["Paid", "Not Due", "Due Today", "Overdue", "Advance"]}
    charts = dict(cvp=[given / 100, received / 100], months=months, mg=[v / 100 for v in mg.values()],
                  mr=[v / 100 for v in mr.values()], top=[c["name"] for c in top], topv=[c["balance"] / 100 for c in top],
                  stat_labels=list(stat), stat=list(stat.values()))
    recent = db().execute("SELECT t.*, c.name FROM transactions t JOIN customers c ON c.id=t.customer_id "
                          "WHERE t.shopkeeper_id=? ORDER BY t.id DESC LIMIT 8", (g.sid,)).fetchall()
    return render_template("dashboard.html", n=len(custs), given=given, received=received, owed=owed,
                           overdue_amt=sum(c["overdue_amount"] for c in custs), overdue_n=len(overdue),
                           today_coll=sum(x["amount"] for x in live if x["effect"] == -1 and x["txn_date"] == t.isoformat()),
                           advance=-sum(c["balance"] for c in custs if c["balance"] < 0), charts=charts, recent=recent)


# ---------- customers ----------
@app.route("/customers")
@login_required
def customers():
    custs, _ = load_all()
    q = request.args.get("q", "").strip().lower()
    if q:
        custs = [c for c in custs if q in c["name"].lower() or q in c["mobile"] or q in c["code"].lower()]
    return render_template("customers.html", custs=custs, q=q)


def save_customer(cid=None):
    c = get_customer(cid) if cid else None
    has_tx = bool(c and cust_txns(cid))
    if request.method == "GET":
        return render_template("customer_form.html", c=c, f=dict(c) if c else {}, has_tx=has_tx, dup=False)
    f = request.form
    name, mobile = f.get("name", "").strip(), clean_mobile(f.get("mobile"))
    ob_raw = (f.get("opening_balance") or "").strip()
    try:
        zero = not ob_raw or Decimal(ob_raw.replace(",", "")) == 0
    except InvalidOperation:
        zero = False
    ob = 0 if zero or has_tx else parse_amount(ob_raw)
    if c and has_tx:
        ob = c["opening_balance"]
    err = None
    if not name:
        err = "Customer name is required."
    elif not mobile:
        err = "Enter a valid 10-digit mobile number."
    elif ob is None:
        err = "Opening balance must be a positive amount with at most 2 decimals (or blank)."
    if err:
        flash(err, "error")
        return render_template("customer_form.html", c=c, f=f, has_tx=has_tx, dup=False)
    dupq = db().execute("SELECT name FROM customers WHERE shopkeeper_id=? AND mobile=? AND id != ?", (g.sid, mobile, cid or 0)).fetchone()
    if dupq and not f.get("confirm_dup"):
        flash(f"A customer with this mobile already exists ({dupq['name']}). Tick the box to save anyway.", "error")
        return render_template("customer_form.html", c=c, f=f, has_tx=has_tx, dup=True)
    if c:
        db().execute("UPDATE customers SET name=?,mobile=?,address=?,opening_balance=? WHERE id=? AND shopkeeper_id=?",
                     (name[:80], mobile, f.get("address", "").strip()[:200], ob, cid, g.sid))
        audit("customer_edit", f"{c['code']}")
    else:
        n = db().execute("SELECT COUNT(*) FROM customers WHERE shopkeeper_id=?", (g.sid,)).fetchone()[0] + 1
        due = (today() + timedelta(days=g.shop["default_due_days"])).isoformat()
        cur = db().execute("INSERT INTO customers(shopkeeper_id,code,name,mobile,address,opening_balance,opening_due,created_at) VALUES(?,?,?,?,?,?,?,?)",
                           (g.sid, f"C{n:03d}", name[:80], mobile, f.get("address", "").strip()[:200], ob, due, now_s()))
        cid = cur.lastrowid
        audit("customer_add", f"C{n:03d} {name}")
    db().commit()
    flash("Customer saved.", "ok")
    return redirect(url_for("statement", cid=cid))


@app.route("/customers/add", methods=["GET", "POST"])
@login_required
def customer_add():
    return save_customer()


@app.route("/customers/<int:cid>/edit", methods=["GET", "POST"])
@login_required
def customer_edit(cid):
    return save_customer(cid)


@app.post("/customers/<int:cid>/toggle")
@login_required
def customer_toggle(cid):
    c = get_customer(cid)
    new = "Inactive" if c["status"] == "Active" else "Active"
    db().execute("UPDATE customers SET status=? WHERE id=? AND shopkeeper_id=?", (new, cid, g.sid))
    audit("customer_status", f"{c['code']} {new}")
    db().commit()
    return redirect(request.referrer or url_for("customers"))


# ---------- transactions ----------
@app.route("/transactions/new", methods=["GET", "POST"])
@login_required
def txn_new():
    custs = db().execute("SELECT id,code,name,mobile FROM customers WHERE shopkeeper_id=? AND status='Active' ORDER BY LOWER(name)", (g.sid,)).fetchall()
    bal = {c["id"]: compute(c, cust_txns(c["id"]))["balance"] for c in db().execute("SELECT * FROM customers WHERE shopkeeper_id=?", (g.sid,))}
    ctx = dict(custs=custs, bal=bal, over=False)
    f = request.form if request.method == "POST" else request.args
    ctx["f"] = f
    ctx["kind"] = f.get("type", "credit") if f.get("type") in ("credit", "payment", "adjust") else "credit"
    if request.method == "GET":
        return render_template("transaction_form.html", **ctx)
    kind = ctx["kind"]
    try:
        cid = int(f.get("customer_id", ""))
    except ValueError:
        cid = 0
    cid = cid if 0 < cid < 2 ** 31 else 0
    c = db().execute("SELECT * FROM customers WHERE id=? AND shopkeeper_id=? AND status='Active'", (cid, g.sid)).fetchone()
    amt, d = parse_amount(f.get("amount")), parse_date(f.get("txn_date"))
    desc, due, err = f.get("description", "").strip()[:200], None, None
    if not c:
        err = "Select an active customer."
    elif amt is None:
        err = "Amount must be greater than zero (max 2 decimals, up to ₹1,00,00,000)."
    elif d is None or d > today():
        err = "Enter a valid date that is not in the future."
    if not err and kind == "credit":
        due = parse_date(f.get("due_date")) if f.get("due_date") else d + timedelta(days=g.shop["default_due_days"])
        if due is None or due < d:
            err = "Due date must be on or after the transaction date."
    if not err and kind == "payment" and f.get("payment_mode") not in MODES:
        err = "Choose a payment mode."
    if not err and kind == "adjust" and (not desc or f.get("direction") not in ("up", "down")):
        err = "Adjustments need a direction and a reason in the description."
    if err:
        flash(err, "error")
        return render_template("transaction_form.html", **ctx)
    balance = compute(c, cust_txns(cid))["balance"]
    if kind == "payment" and amt > max(balance, 0) and not f.get("confirm_over"):
        ctx["over"] = amt - max(balance, 0)
        flash("This payment is more than the outstanding balance. Confirm to record the excess as advance.", "error")
        return render_template("transaction_form.html", **ctx)
    typ = {"credit": "CREDIT", "payment": "PAYMENT", "adjust": "ADJUSTMENT"}[kind]
    eff = -1 if kind == "payment" or (kind == "adjust" and f.get("direction") == "down") else 1
    cur = db().execute("INSERT INTO transactions(shopkeeper_id,customer_id,type,effect,amount,txn_date,due_date,payment_mode,description,notes,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (g.sid, cid, typ, eff, amt, d.isoformat(), due.isoformat() if due else (d.isoformat() if eff == 1 else None),
                        f.get("payment_mode") if kind == "payment" else None, desc, f.get("notes", "").strip()[:300], now_s()))
    audit("txn_add", f"{txn_code(cur.lastrowid)} {typ} {rs(amt)} {c['code']}")
    db().commit()
    flash(f"{typ.title()} of {money(amt)} saved as {txn_code(cur.lastrowid)}.", "ok")
    return redirect(url_for("statement", cid=cid))


@app.post("/transactions/<int:tid>/reverse")
@login_required
def txn_reverse(tid):
    if not 0 < tid < 2 ** 31:
        abort(404)
    x = db().execute("SELECT * FROM transactions WHERE id=? AND shopkeeper_id=?", (tid, g.sid)).fetchone()
    if not x:
        abort(404)
    reason = request.form.get("reason", "").strip()[:150]
    if x["type"] == "REVERSAL" or db().execute("SELECT 1 FROM transactions WHERE reverses_id=?", (tid,)).fetchone():
        flash("This entry is already reversed or is itself a reversal.", "error")
    elif not reason:
        flash("Enter a reason for the reversal.", "error")
    else:
        try:
            db().execute("INSERT INTO transactions(shopkeeper_id,customer_id,type,effect,amount,txn_date,description,reverses_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                         (g.sid, x["customer_id"], "REVERSAL", -x["effect"], x["amount"], today().isoformat(),
                          f"Reversal of {txn_code(tid)}: {reason}", tid, now_s()))
            audit("txn_reverse", f"{txn_code(tid)} {reason}")
            db().commit()
            flash(f"{txn_code(tid)} reversed. The original entry is kept for audit.", "ok")
        except DB_ERRORS:
            db().raw.rollback() if PG else db().rollback()
            flash("This entry was already reversed.", "error")
    return redirect(url_for("statement", cid=x["customer_id"]))


def fetch_txns(where="", params=(), limit=None):
    sql = ("SELECT t.*, c.name, c.code FROM transactions t JOIN customers c ON c.id=t.customer_id WHERE t.shopkeeper_id=? "
           + where + " ORDER BY t.txn_date DESC, t.id DESC" + (f" LIMIT {int(limit)}" if limit else ""))
    return db().execute(sql, (g.sid, *params)).fetchall()


@app.route("/transactions")
@login_required
def txn_history():
    w, p = "", []
    k = request.args.get("kind")
    if k in ("credit", "payment"):
        w += " AND t.effect=?"
        p.append(1 if k == "credit" else -1)
    f, t = parse_date(request.args.get("from")), parse_date(request.args.get("to"))
    if f:
        w += " AND t.txn_date>=?"
        p.append(f.isoformat())
    if t:
        w += " AND t.txn_date<=?"
        p.append(t.isoformat())
    return render_template("transactions.html", rows=fetch_txns(w, p, 300), a=request.args)


# ---------- statement ----------
@app.route("/customers/<int:cid>/statement")
@login_required
def statement(cid):
    c = get_customer(cid)
    info = cust_info(c)
    return render_template("statement.html", c=info, rows=filtered_rows(c, request.args)[::-1], a=request.args,
                           msg=build_message(info) if info["balance"] > 0 else "")


@app.route("/customers/<int:cid>/statement.pdf")
@login_required
def statement_pdf(cid):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    c = get_customer(cid)
    info, rows = cust_info(c), filtered_rows(c, request.args)
    st = getSampleStyleSheet()
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=30, rightMargin=30, topMargin=30, bottomMargin=30,
                            title=f"Statement {c['code']}")
    R = lambda p: "Rs. " + rs(p)
    story = [Paragraph(xesc(g.shop["shop_name"]), st["Title"]),
             Paragraph(xesc(f"{g.shop['address'] or ''} | Phone: {g.shop['shop_mobile'] or g.shop['mobile']}"), st["Normal"]),
             Spacer(1, 10), Paragraph("Customer Account Statement", st["Heading2"]),
             Paragraph(xesc(f"{c['name']} ({c['code']}) | Mobile: {c['mobile']} | Generated: {dmy(today().isoformat())}"), st["Normal"]),
             Spacer(1, 6),
             Paragraph(f"Opening balance: {R(c['opening_balance'])} | Total credit: {R(info['given'])} | Total payments: "
                       f"{R(info['received'])} | <b>Outstanding: {R(info['balance'])}</b>", st["Normal"]), Spacer(1, 10)]
    data = [["Date", "ID", "Description", "Mode", "Credit", "Payment", "Balance"]]
    for r in rows:
        desc = (r["description"] or "") + (" [REVERSED]" if r["reversed"] else "")
        data.append([dmy(r["txn_date"]), txn_code(r["id"]), Paragraph(xesc(desc), st["BodyText"]), r["payment_mode"] or "",
                     rs(r["amount"]) if r["effect"] == 1 else "", rs(r["amount"]) if r["effect"] == -1 else "", rs(r["balance"])])
    tb = Table(data, repeatRows=1, colWidths=[55, 60, 150, 60, 55, 55, 60])
    tb.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#14213d")), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                            ("FONTSIZE", (0, 0), (-1, -1), 8), ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
                            ("VALIGN", (0, 0), (-1, -1), "TOP"), ("ALIGN", (4, 0), (-1, -1), "RIGHT")]))
    story += [tb, Spacer(1, 8), Paragraph("Balances are cumulative from the opening balance. Computer-generated statement.", st["Italic"])]
    doc.build(story)
    buf.seek(0)
    return send_file(buf, mimetype="application/pdf", download_name=f"statement_{c['code']}.pdf")


# ---------- due list & reminders ----------
def build_message(c):
    first = c["name"].split()[0]
    line = f"Your outstanding balance is {money(c['balance'])}."
    if c["overdue_amount"]:
        line += f" Of this, {money(c['overdue_amount'])} was due by {dmy(c['open'][0]['due'])}."
    elif c["next_due"]:
        line += f" Next due date: {dmy(c['next_due'])}."
    shop, ph = g.shop["shop_name"], g.shop["shop_mobile"] or g.shop["mobile"]
    return (f"Hello {first},\n\nThis is a friendly payment reminder from {shop}.\n\n{line}\n\n"
            f"Kindly clear the pending amount at your convenience. For any query, call {ph}.\n\nThank you for your support!\n{shop}")


@app.route("/due-list")
@login_required
def due_list():
    custs, _ = load_all()
    custs = [c for c in custs if c["balance"] > 0]
    q, fl, sort = request.args.get("q", "").strip().lower(), request.args.get("f", ""), request.args.get("sort", "days")
    if q:
        custs = [c for c in custs if q in c["name"].lower() or q in c["mobile"]]
    if fl == "partial":
        custs = [c for c in custs if c["partial"]]
    elif fl:
        custs = [c for c in custs if c["due_status"] == fl]
    custs.sort(key=(lambda c: -c["balance"]) if sort == "amount" else (lambda c: c["name"].lower()) if sort == "name" else (lambda c: (-c["overdue_days"], -c["balance"])))
    last = {r["customer_id"]: r["m"] for r in db().execute("SELECT customer_id, MAX(reminder_date) AS m FROM reminders WHERE shopkeeper_id=? GROUP BY customer_id", (g.sid,))}
    cutoff = (datetime.now(IST) - timedelta(hours=g.shop["cooldown_hours"])).strftime("%Y-%m-%d %H:%M:%S")
    return render_template("due_list.html", custs=custs, total=sum(c["balance"] for c in custs), last=last, cutoff=cutoff,
                           q=q, fl=fl, sort=sort)


@app.post("/reminders/prepare/<int:cid>")
@login_required
def reminder_prepare(cid):
    c = get_customer(cid)
    typ = request.form.get("type")
    if typ not in ("WhatsApp", "SMS"):
        abort(400)
    info = cust_info(c)
    if info["balance"] <= 0:
        flash("This customer has nothing pending.", "error")
        return redirect(url_for("due_list"))
    cutoff = (datetime.now(IST) - timedelta(hours=g.shop["cooldown_hours"])).strftime("%Y-%m-%d %H:%M:%S")
    recent = db().execute("SELECT reminder_date FROM reminders WHERE customer_id=? AND shopkeeper_id=? AND type=? AND status!='Failed' AND reminder_date>?",
                          (cid, g.sid, typ, cutoff)).fetchone()
    if recent and not request.form.get("force"):
        flash(f"{c['name']} was already reminded at {recent['reminder_date']}. Not sent again.", "error")
        return redirect(url_for("reminders"))
    msg = build_message(info)
    db().execute("INSERT INTO reminders(shopkeeper_id,customer_id,type,message,amount,reminder_date) VALUES(?,?,?,?,?,?)",
                 (g.sid, cid, typ, msg, info["balance"], now_s()))
    audit("reminder_prepare", f"{c['code']} {typ}")
    db().commit()
    flash("Reminder prepared. Open it, send it, then mark it as sent.", "ok")
    return redirect(url_for("reminders"))


@app.route("/reminders")
@login_required
def reminders():
    s = request.args.get("status")
    w, p = "", [g.sid]
    if s in ("Prepared", "Sent", "Failed"):
        w, p = " AND r.status=?", [g.sid, s]
    rows = db().execute("SELECT r.*, c.name, c.mobile FROM reminders r JOIN customers c ON c.id=r.customer_id WHERE r.shopkeeper_id=?"
                        + w + " ORDER BY r.id DESC LIMIT 200", p).fetchall()
    return render_template("reminders.html", rows=rows, s=s)


@app.post("/reminders/<int:rid>/status")
@login_required
def reminder_status(rid):
    if not 0 < rid < 2 ** 31:
        abort(404)
    st = request.form.get("status")
    if st not in ("Sent", "Failed"):
        abort(400)
    cur = db().execute("UPDATE reminders SET status=? WHERE id=? AND shopkeeper_id=? AND status='Prepared'", (st, rid, g.sid))
    if cur.rowcount:
        audit("reminder_status", f"{rid} {st}")
    db().commit()
    return redirect(url_for("reminders"))


# ---------- reports ----------
def safe_cell(v):
    return "'" + v if isinstance(v, str) and v[:1] in "=+-@\t\r" else v


def report_data(kind, a):
    t = today()
    if kind == "daily":
        d = parse_date(a.get("date")) or t
        f = to = d
        title = f"Daily transactions {dmy(d.isoformat())}"
    elif kind == "monthly":
        m = a.get("month") or t.strftime("%Y-%m")
        d = parse_date(m + "-01") or t.replace(day=1)
        f = d
        to = (d.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        title = f"Monthly transactions {d.strftime('%B %Y')}"
    else:
        f, to = parse_date(a.get("from")) or t.replace(day=1), parse_date(a.get("to")) or t
        title = f"{'Payment collection' if kind == 'collection' else 'Transactions'} {dmy(f.isoformat())} to {dmy(to.isoformat())}"
    if kind in ("daily", "monthly", "collection", "transactions"):
        w, p = " AND t.txn_date BETWEEN ? AND ?", [f.isoformat(), to.isoformat()]
        if kind == "collection":
            w += " AND t.type='PAYMENT' AND t.id NOT IN (SELECT reverses_id FROM transactions WHERE reverses_id IS NOT NULL)"
        rows = list(reversed(fetch_txns(w, p)))
        cr = sum(r["amount"] for r in rows if r["effect"] == 1)
        pay = sum(r["amount"] for r in rows if r["effect"] == -1)
        head = ["Date", "ID", "Customer", "Type", "Credit (Rs)", "Payment (Rs)", "Mode", "Description"]
        body = [[dmy(r["txn_date"]), txn_code(r["id"]), r["name"], r["type"], rs(r["amount"]) if r["effect"] == 1 else "",
                 rs(r["amount"]) if r["effect"] == -1 else "", r["payment_mode"] or "", r["description"] or ""] for r in rows]
        body.append(["", "", "TOTAL", "", rs(cr), rs(pay), "", f"Net change in outstanding: {rs(cr - pay)}"])
        return title, head, body
    custs, _ = load_all()
    if kind == "overdue":
        cs = sorted([c for c in custs if c["due_status"] == "Overdue"], key=lambda c: -c["overdue_days"])
        return ("Overdue customers as of " + dmy(t.isoformat()), ["Customer", "Mobile", "Outstanding (Rs)", "Overdue (Rs)", "Oldest due date", "Days overdue"],
                [[c["name"], c["mobile"], rs(c["balance"]), rs(c["overdue_amount"]), dmy(c["open"][0]["due"]), c["overdue_days"]] for c in cs])
    cs = sorted([c for c in custs if c["balance"] != 0], key=lambda c: -c["balance"])
    body = [[c["code"], c["name"], c["mobile"], rs(c["balance"]), c["due_status"]] for c in cs]
    body.append(["", "TOTAL OWED", "", rs(sum(c["balance"] for c in cs if c["balance"] > 0)), ""])
    return ("Customer-wise outstanding as of " + dmy(t.isoformat()) + " (negative = advance)", ["ID", "Customer", "Mobile", "Balance (Rs)", "Status"], body)


@app.route("/reports")
@login_required
def reports():
    kind = request.args.get("kind", "")
    if kind not in ("daily", "monthly", "outstanding", "overdue", "collection", "transactions"):
        return render_template("reports.html", a=request.args, data=None)
    title, head, body = report_data(kind, request.args)
    if request.args.get("csv"):
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow([title])
        w.writerow(head)
        for r in body:
            w.writerow([safe_cell(v) for v in r])
        audit("report_csv", kind)
        db().commit()
        return Response(out.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename={kind}_report.csv"})
    return render_template("reports.html", a=request.args, data=(title, head, body))


# ---------- settings & backup ----------
@app.route("/settings", methods=["GET", "POST"])
@login_required
def settings():
    if request.method == "POST":
        f = request.form
        mob, sm = clean_mobile(f.get("mobile")), clean_mobile(f.get("shop_mobile")) if f.get("shop_mobile") else ""
        try:
            dd, ch = int(f.get("default_due_days")), int(f.get("cooldown_hours"))
        except (TypeError, ValueError):
            dd = ch = 0
        if not f.get("shop_name", "").strip() or not f.get("owner_name", "").strip() or not mob or sm is None or not 1 <= dd <= 365 or not 1 <= ch <= 720:
            flash("Check the form: names, valid mobile numbers, due days (1-365) and reminder gap (1-720 hours) are required.", "error")
        else:
            db().execute("UPDATE shopkeepers SET shop_name=?,owner_name=?,mobile=?,address=? WHERE id=?",
                         (f["shop_name"].strip()[:80], f["owner_name"].strip()[:80], mob, f.get("address", "").strip()[:200], g.sid))
            db().execute("UPDATE shop_settings SET shop_mobile=?,default_due_days=?,cooldown_hours=? WHERE shopkeeper_id=?", (sm, dd, ch, g.sid))
            audit("settings")
            db().commit()
            flash("Settings saved.", "ok")
        return redirect(url_for("settings"))
    return render_template("settings.html", is_admin=g.sid == 1, pg=PG)


@app.post("/settings/password")
@login_required
def change_password():
    f = request.form
    if not check_password_hash(g.shop["password_hash"], f.get("current", "")):
        flash("Current password is wrong.", "error")
    elif len(f.get("new", "")) < 8 or f.get("new") != f.get("confirm"):
        flash("New password must be at least 8 characters and match the confirmation.", "error")
    else:
        db().execute("UPDATE shopkeepers SET password_hash=? WHERE id=?", (generate_password_hash(f["new"]), g.sid))
        audit("password_change")
        db().commit()
        flash("Password changed.", "ok")
    return redirect(url_for("settings"))


@app.post("/backup")
@login_required
def backup():
    if PG:
        flash("The database is on Supabase. Use Supabase's own backups (Dashboard > Database > Backups).", "error")
        return redirect(url_for("settings"))
    if g.sid != 1:  # the database holds every shop's data, so only the owner account (id 1) may download it
        abort(403)
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    dst = sqlite3.connect(path)
    db().backup(dst)
    dst.close()
    with open(path, "rb") as fh:
        data = fh.read()
    os.remove(path)
    audit("backup")
    db().commit()
    return Response(data, mimetype="application/octet-stream",
                    headers={"Content-Disposition": f"attachment; filename=digital_khata_backup_{today().isoformat()}.db"})


@app.errorhandler(404)
@app.errorhandler(403)
@app.errorhandler(400)
@app.errorhandler(500)
def _err(e):
    code = getattr(e, "code", 500)
    msg = {404: "Page or record not found.", 403: "Not allowed.", 400: "Bad request or expired form. Go back, refresh and retry."}.get(code, "Something went wrong.")
    return render_template("error.html", code=code, msg=msg), code


# ---------- demo data ----------
@app.cli.command("seed-demo")
def seed_demo():
    """Create demo shop: demo@khata.test / demo1234"""
    init_db()
    d = connect()
    if d.execute("SELECT 1 FROM shopkeepers WHERE email='demo@khata.test'").fetchone():
        print("Demo shop already exists.")
        return
    cur = d.execute("INSERT INTO shopkeepers(shop_name,owner_name,email,mobile,password_hash,address,created_at) VALUES(?,?,?,?,?,?,?)",
                    ("Sri Lakshmi Kirana Store", "Demo Owner", "demo@khata.test", "9800000000", generate_password_hash("demo1234"), "Hubballi", now_s()))
    sid = cur.lastrowid
    d.execute("INSERT INTO shop_settings(shopkeeper_id,shop_mobile) VALUES(?,?)", (sid, "9800000000"))
    t = today()
    day = lambda n: (t + timedelta(days=n)).isoformat()
    people = [("Rahul Patil", "9876543210", 500), ("Priya Kulkarni", "9876543211", 0), ("Amit Desai", "9876543212", 1000),
              ("Sneha Joshi", "9876543213", 200), ("Kiran More", "9876543214", 0), ("Ramesh Naik", "9876543215", 300)]
    ids = []
    for i, (n, m, ob) in enumerate(people, 1):
        c = d.execute("INSERT INTO customers(shopkeeper_id,code,name,mobile,opening_balance,opening_due,created_at) VALUES(?,?,?,?,?,?,?)",
                      (sid, f"C{i:03d}", n, m, ob * 100, day(-10), now_s()))
        ids.append(c.lastrowid)
    tx = [(0, "CREDIT", 800, -9, -2, None, "Grocery items"), (0, "PAYMENT", 300, -7, None, "Cash", "Part payment"),
          (1, "CREDIT", 600, -3, 4, None, "Monthly groceries"), (2, "CREDIT", 1200, -12, -5, None, "Festival shopping"),
          (2, "PAYMENT", 500, -4, None, "UPI", "UPI payment"), (3, "CREDIT", 400, -1, 0, None, "Rice and oil"),
          (4, "CREDIT", 900, -6, 3, None, "Groceries"), (4, "PAYMENT", 900, -2, None, "PhonePe", "Cleared"),
          (5, "CREDIT", 250, 0, 6, None, "Tea and sugar")]
    for ci, typ, amt, dd, due, mode, desc in tx:
        d.execute("INSERT INTO transactions(shopkeeper_id,customer_id,type,effect,amount,txn_date,due_date,payment_mode,description,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                  (sid, ids[ci], typ, 1 if typ == "CREDIT" else -1, amt * 100, day(dd), day(due) if due is not None else None, mode, desc, now_s()))
    d.commit()
    print("Demo shop created. Login: demo@khata.test / demo1234")


init_db()

if __name__ == "__main__":
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", 5000)), debug=False)
