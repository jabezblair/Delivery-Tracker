import os, io, csv, sqlite3, secrets, re, threading, json, urllib.request, urllib.error, hashlib, hmac
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from functools import wraps
from contextlib import contextmanager
from flask import Flask, render_template, request, redirect, url_for, flash, session, send_file, abort, send_from_directory, jsonify
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from openpyxl import load_workbook, Workbook

try:
    import psycopg
except ImportError:
    psycopg = None
DB_INTEGRITY_ERRORS = (sqlite3.IntegrityError,) + ((psycopg.IntegrityError,) if psycopg else ())

ROOT = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(ROOT, "instance", "tracker.db")
DATABASE_URL = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL")
IS_VERCEL = os.environ.get("VERCEL") == "1"
APP_TIMEZONE = os.environ.get("APP_TIMEZONE", "Asia/Kolkata")
UPLOAD_DIR = os.path.join(ROOT, "uploads")
PUBLIC_DIR = os.path.join(ROOT, "public")
ALLOWED = {"png", "jpg", "jpeg", "pdf", "webp"}
_DB_READY = False
_DB_INIT_LOCK = threading.Lock()

# Keep Flask's `static` endpoint available for templates using url_for('static', ...).
# The project also exposes /css and /js aliases for its existing templates.
app = Flask(__name__, static_folder=PUBLIC_DIR, static_url_path="/static")
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
    MAX_CONTENT_LENGTH=4 * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=IS_VERCEL,
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
)
app.config["SESSION_COOKIE_NAME"] = "muthoot_session"

STATUSES = [
    "Registered", "Courier Booked", "Courier In Transit", "Courier Out for Delivery",
    "Courier Delivered - CE Acknowledgement Pending", "Received by CE",
    "CE Holding - Branch Handover Pending", "Branch Delivery In Progress",
    "Handed Over to Branch - Proof Pending", "Verified and Closed",
    "Delivery Exception", "Returned to Sender", "On Hold"
]
COURIER_STATUSES = [
    "Courier Booked", "Courier In Transit", "Courier Out for Delivery",
    "Courier Delivered - CE Acknowledgement Pending", "Delivery Exception", "Returned to Sender"
]
CE_STATUSES = [
    "CE Holding - Branch Handover Pending", "Branch Delivery In Progress",
    "Handed Over to Branch - Proof Pending", "Delivery Exception", "On Hold"
]
CE_TRANSITIONS = {
    "Received by CE": ["CE Holding - Branch Handover Pending", "Delivery Exception", "On Hold"],
    "CE Holding - Branch Handover Pending": ["Branch Delivery In Progress", "Handed Over to Branch - Proof Pending", "Delivery Exception", "On Hold"],
    "Branch Delivery In Progress": ["Handed Over to Branch - Proof Pending", "Delivery Exception", "On Hold"],
    "Delivery Exception": ["On Hold"],
    "On Hold": ["CE Holding - Branch Handover Pending", "Delivery Exception"],
}


def local_now():
    return datetime.now(ZoneInfo(os.environ.get("APP_TIMEZONE", "Asia/Kolkata"))).replace(tzinfo=None)

def now():
    return local_now().replace(microsecond=0).isoformat(sep=" ")

def make_captcha():
    left, right = secrets.randbelow(8) + 2, secrets.randbelow(8) + 1
    challenge_id=secrets.token_urlsafe(24)
    answer_hash=hashlib.sha256(f"{challenge_id}:{left+right}:{app.config['SECRET_KEY']}".encode()).hexdigest()
    with db() as con:
        con.execute("INSERT INTO captcha_challenges(challenge_id,answer_hash,expires_at) VALUES(?,?,?)",(challenge_id,answer_hash,(local_now()+timedelta(minutes=10)).isoformat(sep=" ")))
        con.execute("DELETE FROM captcha_challenges WHERE expires_at<?",(now(),))
    session["captcha_id"]=challenge_id
    return f"{left} + {right} = ?"

def default_deadline():
    return local_now().replace(hour=17,minute=0,second=0,microsecond=0).strftime("%Y-%m-%dT%H:%M")

def deadline_iso(value):
    if not value:
        return ""
    return datetime.strptime(str(value),"%Y-%m-%d %H:%M:%S").replace(tzinfo=ZoneInfo(APP_TIMEZONE)).isoformat()

def valid_proof_content(data, ext):
    signatures={"pdf":data.startswith(b"%PDF-"),"png":data.startswith(b"\x89PNG\r\n\x1a\n"),"jpg":data.startswith(b"\xff\xd8\xff"),"jpeg":data.startswith(b"\xff\xd8\xff"),"webp":len(data)>=12 and data[:4]==b"RIFF" and data[8:12]==b"WEBP"}
    return bool(data) and signatures.get(ext,False)


class HybridRow:
    """Mapping row that also preserves sqlite.Row-style positional access."""
    def __init__(self, names, values):
        self._names = tuple(names)
        self._values = tuple(values)
        self._data = dict(zip(self._names, self._values))

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return self._data[key]

    def __iter__(self):
        return iter(self._values)

    def keys(self):
        return self._names

    def get(self, key, default=None):
        return self._data.get(key, default)


class PostgresCursor:
    def __init__(self, cursor):
        self.cursor = cursor
        self.lastrowid = None
        self._names = []

    def execute(self, sql, params=()):
        statement = sql.replace("?", "%s")
        match = re.match(r"\s*INSERT\s+INTO\s+([a-zA-Z_][\w]*)", statement, re.I)
        if match and "RETURNING" not in statement.upper():
            statement = statement.rstrip().rstrip(";") + " RETURNING id"
        self.cursor.execute(statement, params or ())
        self._names = [column.name for column in (self.cursor.description or [])]
        if match:
            inserted = self.cursor.fetchone()
            if inserted:
                self.lastrowid = inserted[0]
        return self

    def fetchone(self):
        row = self.cursor.fetchone()
        return HybridRow(self._names, row) if row is not None else None

    def fetchall(self):
        return [HybridRow(self._names, row) for row in self.cursor.fetchall()]

    def __iter__(self):
        for row in self.cursor:
            yield HybridRow(self._names, row)

    @property
    def rowcount(self):
        return self.cursor.rowcount


class PostgresConnection:
    def __init__(self, raw):
        self.raw = raw

    def execute(self, sql, params=()):
        return PostgresCursor(self.raw.cursor()).execute(sql, params)

    def executescript(self, script):
        for statement in script.split(";"):
            if statement.strip():
                self.execute(statement)

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        self.raw.close()


def is_postgres():
    return bool(DATABASE_URL)


@contextmanager
def db():
    if is_postgres():
        if psycopg is None:
            raise RuntimeError("Install the psycopg binary package to use DATABASE_URL.")
        conn = PostgresConnection(psycopg.connect(DATABASE_URL, connect_timeout=10, sslmode="require"))
    else:
        if IS_VERCEL:
            raise RuntimeError("Set DATABASE_URL to a persistent PostgreSQL database before deploying on Vercel.")
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        raw = sqlite3.connect(DB_PATH, timeout=20)
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA foreign_keys = ON")
        conn = raw
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    if not IS_VERCEL:
        os.makedirs(UPLOAD_DIR, exist_ok=True)
    id_type = "BIGSERIAL PRIMARY KEY" if is_postgres() else "INTEGER PRIMARY KEY AUTOINCREMENT"
    ref_type = "BIGINT" if is_postgres() else "INTEGER"
    blob_type = "BYTEA" if is_postgres() else "BLOB"
    with db() as con:
        con.executescript(f"""
        CREATE TABLE IF NOT EXISTS users(
          id {id_type}, username TEXT UNIQUE NOT NULL,
          password_hash TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('manager','ce')),
          full_name TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS consignments(
          id {id_type},
          ce_id TEXT UNIQUE NOT NULL, rvl_code TEXT NOT NULL UNIQUE, prc_code TEXT UNIQUE,
          customer_name TEXT NOT NULL, destination_branch TEXT NOT NULL,
          destination_address TEXT, courier_name TEXT DEFAULT 'Professional Courier',
          assigned_ce {ref_type}, status TEXT NOT NULL DEFAULT 'Registered',
          courier_booked_at TEXT, courier_delivered_at TEXT, ce_received_at TEXT,
          branch_handover_at TEXT, proof_path TEXT, proof_filename TEXT, proof_data {blob_type},
          proof_uploaded_at TEXT, verified_at TEXT, verified_by {ref_type},
          exception_reason TEXT, notes TEXT, deadline_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
          FOREIGN KEY(assigned_ce) REFERENCES users(id),
          FOREIGN KEY(verified_by) REFERENCES users(id)
        );
        CREATE TABLE IF NOT EXISTS events(
          id {id_type}, consignment_id {ref_type} NOT NULL,
          actor_id {ref_type}, event_type TEXT NOT NULL, old_status TEXT, new_status TEXT,
          note TEXT, created_at TEXT NOT NULL,
          FOREIGN KEY(consignment_id) REFERENCES consignments(id),
          FOREIGN KEY(actor_id) REFERENCES users(id)
        );
        CREATE TABLE IF NOT EXISTS reminders(
          id {id_type}, consignment_id {ref_type} NOT NULL,
          recipient_id {ref_type}, reminder_type TEXT NOT NULL, message TEXT NOT NULL,
          created_at TEXT NOT NULL, acknowledged_at TEXT,
          FOREIGN KEY(consignment_id) REFERENCES consignments(id),
          FOREIGN KEY(recipient_id) REFERENCES users(id)
        );
        CREATE TABLE IF NOT EXISTS login_attempts(
          id {id_type}, identity_hash TEXT NOT NULL, attempted_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS captcha_challenges(
          id {id_type}, challenge_id TEXT UNIQUE NOT NULL, answer_hash TEXT NOT NULL, expires_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS assistant_requests(
          id {id_type}, manager_id {ref_type} NOT NULL, requested_at TEXT NOT NULL,
          FOREIGN KEY(manager_id) REFERENCES users(id)
        );
        """)
        con.execute("CREATE INDEX IF NOT EXISTS idx_consignment_deadline ON consignments(deadline_at)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_consignment_assignment ON consignments(assigned_ce,status)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_reminders_recipient ON reminders(recipient_id,acknowledged_at)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_events_consignment ON events(consignment_id,created_at)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_assistant_requests_manager ON assistant_requests(manager_id,requested_at)")
        if is_postgres():
            con.execute("ALTER TABLE consignments ADD COLUMN IF NOT EXISTS deadline_at TEXT")
        elif "deadline_at" not in {row[1] for row in con.execute("PRAGMA table_info(consignments)").fetchall()}:
            con.execute("ALTER TABLE consignments ADD COLUMN deadline_at TEXT")
        if is_postgres():
            con.execute("ALTER TABLE consignments ADD COLUMN IF NOT EXISTS proof_data BYTEA")
        elif "proof_data" not in {row[1] for row in con.execute("PRAGMA table_info(consignments)").fetchall()}:
            con.execute("ALTER TABLE consignments ADD COLUMN proof_data BLOB")
        if not con.execute("SELECT id FROM users LIMIT 1").fetchone():
            if is_postgres():
                username = os.environ.get("INITIAL_MANAGER_USERNAME")
                password = os.environ.get("INITIAL_MANAGER_PASSWORD")
                full_name = os.environ.get("INITIAL_MANAGER_NAME", "Delivery Manager")
                if not username or not password:
                    raise RuntimeError("Set INITIAL_MANAGER_USERNAME and INITIAL_MANAGER_PASSWORD to create the first Vercel manager account.")
                if not re.fullmatch(r"[A-Za-z0-9_.-]{3,30}",username) or len(password)<12 or len(password)>256:
                    raise RuntimeError("Use a 3–30 character Manager username and a 12–256 character Manager password.")
                con.execute("INSERT INTO users(username,password_hash,role,full_name) VALUES(?,?,?,?) ON CONFLICT DO NOTHING",
                            (username, generate_password_hash(password), "manager", full_name))
            else:
                con.execute("INSERT INTO users(username,password_hash,role,full_name) VALUES(?,?,?,?)",
                            ("manager", generate_password_hash("Manager@123"), "manager", "Demo Manager"))
                con.execute("INSERT INTO users(username,password_hash,role,full_name) VALUES(?,?,?,?)",
                            ("ce001", generate_password_hash("CE@12345"), "ce", "Demo Consigned CE"))
        if not is_postgres() and not con.execute("SELECT id FROM consignments LIMIT 1").fetchone():
            ce = con.execute("SELECT id FROM users WHERE username='ce001'").fetchone()["id"]
            sample = [
                ("CE-DEMO-001","RVL-DEMO-001","PRC-DEMO-001","Sample Customer A","Demo Branch A","Demo destination address",ce,"Courier In Transit"),
                ("CE-DEMO-002","RVL-DEMO-002","PRC-DEMO-002","Sample Customer B","Demo Branch B","Demo destination address",ce,"Received by CE"),
                ("CE-DEMO-003","RVL-DEMO-003","PRC-DEMO-003","Sample Customer C","Demo Branch C","Demo destination address",None,"Registered"),
            ]
            for x in sample:
                cur = con.execute("""INSERT INTO consignments
                  (ce_id,rvl_code,prc_code,customer_name,destination_branch,destination_address,assigned_ce,status,created_at,updated_at)
                  VALUES(?,?,?,?,?,?,?,?,?,?)""", (*x,now(),now()))
                con.execute("INSERT INTO events(consignment_id,event_type,new_status,note,created_at) VALUES(?,?,?,?,?)",
                            (cur.lastrowid,"Created",x[-1],"Illustrative demo record",now()))
        # Backfill existing records using the original registration date.
        for record in con.execute("SELECT id,created_at FROM consignments WHERE deadline_at IS NULL").fetchall():
            created=str(record["created_at"] or now())[:10]
            con.execute("UPDATE consignments SET deadline_at=? WHERE id=?",(created+" 17:00:00",record["id"]))


def ensure_database():
    global _DB_READY
    if _DB_READY:
        return
    if IS_VERCEL and len(os.environ.get("SECRET_KEY", "")) < 32:
        raise RuntimeError("Set a SECRET_KEY with at least 32 characters in Vercel environment variables before deployment.")
    with _DB_INIT_LOCK:
        if not _DB_READY:
            init_db()
            _DB_READY = True


@app.before_request
def initialize_database_for_request():
    ensure_database()
    if request.method == "POST":
        supplied = request.headers.get("X-CSRF-Token", "") if request.is_json else request.form.get("_csrf_token", "")
        expected = session.get("_csrf_token", "")
        if not supplied or not expected or not secrets.compare_digest(supplied, expected):
            abort(400, description="Form security token expired. Refresh the page and try again.")

@app.after_request
def security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(self), microphone=(), geolocation=()")
    response.headers.setdefault("Cache-Control", "no-store" if request.endpoint in {"proof", "login"} else "private, no-cache")
    response.headers.setdefault("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'")
    if IS_VERCEL:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


@app.route("/css/<path:filename>")
def local_css(filename):
    """Serve public CSS locally; Vercel serves the same public files from its CDN."""
    return send_from_directory(os.path.join(PUBLIC_DIR, "css"), filename)


@app.route("/js/<path:filename>")
def local_js(filename):
    """Serve public JavaScript locally; Vercel serves the same public files from its CDN."""
    return send_from_directory(os.path.join(PUBLIC_DIR, "js"), filename)

def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if "user_id" not in session:
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapper

def role_required(role):
    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if session.get("role") != role:
                abort(403)
            return fn(*args, **kwargs)
        return wrapper
    return deco

def log_event(con, cid, event_type, old_status=None, new_status=None, note=""):
    con.execute("""INSERT INTO events(consignment_id,actor_id,event_type,old_status,new_status,note,created_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (cid,session.get("user_id"),event_type,old_status,new_status,note,now()))

def get_record(cid):
    with db() as con:
        return con.execute("""SELECT c.*,u.full_name AS ce_name,u.username AS ce_username
                              FROM consignments c LEFT JOIN users u ON c.assigned_ce=u.id
                              WHERE c.id=?""",(cid,)).fetchone()

def reminder_text(row):
    return (f"Dear {row['ce_name'] or 'CE'}, consignment {row['ce_id']} "
            f"(RVL: {row['rvl_code']} / PRC: {row['prc_code'] or 'Not recorded'}) "
            f"for {row['destination_branch']} is currently '{row['status']}'. "
            "Please complete the next handover step immediately, update the platform, "
            "and upload the signed/sealed proof where applicable. If delayed, record the reason.")

def create_reminder(con, row, kind="Manager reminder"):
    message = reminder_text(row)
    con.execute("""INSERT INTO reminders(consignment_id,recipient_id,reminder_type,message,created_at)
                   VALUES(?,?,?,?,?)""",
                (row["id"],row["assigned_ce"],kind,message,now()))

@app.context_processor
def inject_globals():
    if "_csrf_token" not in session:
        session["_csrf_token"] = secrets.token_urlsafe(32)
    return {"current_user": session.get("full_name"), "current_role": session.get("role"), "csrf_token": session["_csrf_token"], "current_time": now(), "deadline_iso": deadline_iso}

@app.route("/")
def home():
    if "user_id" not in session: return redirect(url_for("login"))
    return redirect(url_for("manager_dashboard" if session["role"]=="manager" else "ce_dashboard"))

@app.route("/login", methods=["GET","POST"])
def login():
    if request.method=="POST":
        username=request.form.get("username","").strip()
        password=request.form.get("password","")
        answer=request.form.get("captcha_answer","").strip()
        challenge_id=session.pop("captcha_id",None)
        with db() as con:
            challenge=con.execute("SELECT answer_hash FROM captcha_challenges WHERE challenge_id=? AND expires_at>=?",(challenge_id or "",now())).fetchone()
            if challenge_id:
                con.execute("DELETE FROM captcha_challenges WHERE challenge_id=?",(challenge_id,))
        submitted_hash=hashlib.sha256(f"{challenge_id}:{answer}:{app.config['SECRET_KEY']}".encode()).hexdigest()
        if not challenge or not hmac.compare_digest(submitted_hash,challenge["answer_hash"]):
            flash("Captcha answer is incorrect. Please try again.","danger")
            return render_template("login.html", captcha_question=make_captcha())
        identity=hashlib.sha256(((request.remote_addr or "unknown")+"::"+username.lower()).encode()).hexdigest()
        with db() as con:
            recent=con.execute("SELECT COUNT(*) FROM login_attempts WHERE identity_hash=? AND attempted_at>=?",(identity,(local_now()-timedelta(minutes=15)).isoformat(sep=" "))).fetchone()[0]
            user=con.execute("SELECT * FROM users WHERE username=? AND active=1",(username,)).fetchone() if recent < 8 else None
        if user and check_password_hash(user["password_hash"],password):
            with db() as con: con.execute("DELETE FROM login_attempts WHERE identity_hash=?",(identity,))
            session.clear()
            session.update(user_id=user["id"],username=user["username"],role=user["role"],full_name=user["full_name"])
            session.permanent=True
            return redirect(url_for("home"))
        with db() as con:
            con.execute("INSERT INTO login_attempts(identity_hash,attempted_at) VALUES(?,?)",(identity,now()))
            con.execute("DELETE FROM login_attempts WHERE attempted_at<?",((local_now()-timedelta(days=2)).isoformat(sep=" "),))
        if recent >= 7:
            flash("Too many sign-in attempts. Wait 15 minutes before trying again.","danger")
        else:
            flash("Invalid username or password.","danger")
        return render_template("login.html", captcha_question=make_captcha())
    return render_template("login.html", captcha_question=make_captcha())

@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))

@app.route("/manager")
@login_required
@role_required("manager")
def manager_dashboard():
    q=request.args.get("q","").strip()
    status=request.args.get("status","")
    bucket=request.args.get("bucket","")
    with db() as con:
        sql="""SELECT c.*,u.full_name AS ce_name FROM consignments c
               LEFT JOIN users u ON c.assigned_ce=u.id WHERE 1=1"""
        params=[]
        if q:
            sql+=" AND (c.ce_id LIKE ? OR c.rvl_code LIKE ? OR c.prc_code LIKE ? OR c.customer_name LIKE ? OR c.destination_branch LIKE ?)"
            params += [f"%{q}%"]*5
        if bucket == "open":
            sql+=" AND c.status NOT IN ('Verified and Closed','Returned to Sender')"
        elif bucket == "proof":
            sql+=" AND c.status='Handed Over to Branch - Proof Pending'"
        elif bucket == "closed":
            sql+=" AND c.status='Verified and Closed'"
        elif bucket == "exceptions":
            sql+=" AND c.status IN ('Delivery Exception','On Hold')"
        elif bucket == "unassigned":
            sql+=" AND c.assigned_ce IS NULL"
        if status:
            sql+=" AND c.status=?"; params.append(status)
        sql+=" ORDER BY CASE WHEN c.status IN ('Verified and Closed','Returned to Sender') THEN 2 WHEN c.deadline_at<=? THEN 0 ELSE 1 END, c.deadline_at ASC, c.updated_at ASC"
        params.append(now())
        rows=con.execute(sql,params).fetchall()
        counts={}
        for s,n in con.execute("SELECT status,COUNT(*) FROM consignments GROUP BY status"):
            counts[s]=n
        overview={
            "total":con.execute("SELECT COUNT(*) FROM consignments").fetchone()[0],
            "unassigned":con.execute("SELECT COUNT(*) FROM consignments WHERE assigned_ce IS NULL").fetchone()[0],
            "proof":con.execute("SELECT COUNT(*) FROM consignments WHERE status='Handed Over to Branch - Proof Pending'").fetchone()[0],
            "closed":con.execute("SELECT COUNT(*) FROM consignments WHERE status='Verified and Closed'").fetchone()[0],
            "returned":con.execute("SELECT COUNT(*) FROM consignments WHERE status='Returned to Sender'").fetchone()[0],
        }
        users=con.execute("SELECT id,username,full_name FROM users WHERE role='ce' AND active=1 ORDER BY full_name").fetchall()
        cutoff=(local_now()-timedelta(hours=24)).replace(microsecond=0).isoformat(sep=" ")
        alerts=con.execute("""SELECT c.*,u.full_name AS ce_name FROM consignments c
            LEFT JOIN users u ON c.assigned_ce=u.id
            WHERE c.status NOT IN ('Verified and Closed','Returned to Sender')
            AND c.updated_at <= ?
            ORDER BY c.updated_at ASC LIMIT 20""",(cutoff,)).fetchall()
        due=con.execute("""SELECT c.*,u.full_name AS ce_name FROM consignments c LEFT JOIN users u ON u.id=c.assigned_ce
            WHERE c.status NOT IN ('Verified and Closed','Returned to Sender') AND c.deadline_at IS NOT NULL AND c.deadline_at<=?
            ORDER BY c.deadline_at ASC LIMIT 30""",(now(),)).fetchall()
        horizon=(local_now()+timedelta(hours=2)).replace(microsecond=0).isoformat(sep=" ")
        soon=con.execute("""SELECT c.*,u.full_name AS ce_name FROM consignments c LEFT JOIN users u ON u.id=c.assigned_ce
            WHERE c.status NOT IN ('Verified and Closed','Returned to Sender') AND c.deadline_at>? AND c.deadline_at<=?
            ORDER BY c.deadline_at ASC LIMIT 30""",(now(),horizon)).fetchall()
    return render_template("manager.html",rows=rows,counts=counts,statuses=STATUSES,users=users,alerts=alerts,due=due,soon=soon,q=q,selected_status=status,bucket=bucket,overview=overview)

@app.route("/assistant", methods=["POST"])
@login_required
@role_required("manager")
def operations_assistant():
    payload=request.get_json(silent=True) or {}
    question=str(payload.get("question", "")).strip()
    allowed_questions={"Prioritize overdue delivery work","Summarize same-day deadlines","Suggest a CE workload review"}
    if question not in allowed_questions:
        return jsonify(error="Choose one of the available aggregate operations briefs."),400
    key=os.environ.get("OPENAI_API_KEY")
    if not key:
        return jsonify(error="AI assistant is not configured. Add OPENAI_API_KEY on the server to enable it."),503
    cutoff=(local_now()-timedelta(minutes=5)).replace(microsecond=0).isoformat(sep=" ")
    with db() as con:
        requests_recent=con.execute("SELECT COUNT(*) FROM assistant_requests WHERE manager_id=? AND requested_at>=?",(session["user_id"],cutoff)).fetchone()[0]
        if requests_recent>=5:
            return jsonify(error="The operations brief is limited to five requests every five minutes."),429
        con.execute("INSERT INTO assistant_requests(manager_id,requested_at) VALUES(?,?)",(session["user_id"],now()))
        con.execute("DELETE FROM assistant_requests WHERE requested_at<?",((local_now()-timedelta(days=2)).isoformat(sep=" "),))
        total=con.execute("SELECT COUNT(*) FROM consignments").fetchone()[0]
        open_items=con.execute("SELECT COUNT(*) FROM consignments WHERE status NOT IN ('Verified and Closed','Returned to Sender')").fetchone()[0]
        due_items=con.execute("SELECT COUNT(*) FROM consignments WHERE deadline_at<=? AND status NOT IN ('Verified and Closed','Returned to Sender')",(now(),)).fetchone()[0]
        proof_items=con.execute("SELECT COUNT(*) FROM consignments WHERE status='Handed Over to Branch - Proof Pending'").fetchone()[0]
        team=con.execute("SELECT COUNT(*) FROM users WHERE role='ce' AND active=1").fetchone()[0]
    context=f"Aggregate operational counters only: total consignments {total}; active {open_items}; overdue {due_items}; pending proof review {proof_items}; active CE count {team}. Do not claim to change records, send notifications, or perform actions. Explain that a manager must confirm any suggestion."
    body=json.dumps({"model":os.environ.get("OPENAI_MODEL","gpt-6.2-astra"),"instructions":"You are a concise delivery operations assistant. Use only provided aggregate counters. Never request customer names, addresses, account credentials, or shipment identifiers. Do not claim an action was performed. Return a short prioritized operational suggestion.","input":context+"\nManager question: "+question}).encode()
    req=urllib.request.Request("https://api.openai.com/v1/responses",data=body,headers={"Authorization":"Bearer "+key,"Content-Type":"application/json"},method="POST")
    try:
        with urllib.request.urlopen(req,timeout=20) as response:
            answer=json.loads(response.read().decode())
        output="\n".join(part.get("text","") for item in answer.get("output",[]) if item.get("type")=="message" for part in item.get("content",[]) if part.get("type")=="output_text")
        return jsonify(answer=output or "No response was returned.")
    except (urllib.error.URLError, TimeoutError, ValueError):
        return jsonify(error="AI service is unavailable right now. The delivery tracker continues to work without it."),502

@app.route("/ce")
@login_required
@role_required("ce")
def ce_dashboard():
    """Show the signed-in CE's consignments and records available to claim."""
    with db() as con:
        rows=con.execute("""SELECT c.*,u.full_name AS assigned_ce_name
                             FROM consignments c
                             LEFT JOIN users u ON c.assigned_ce=u.id
                             WHERE c.assigned_ce=? OR (c.assigned_ce IS NULL AND c.status NOT IN ('Verified and Closed','Returned to Sender'))
                             ORDER BY CASE WHEN c.assigned_ce IS NULL THEN 1 ELSE 0 END,
                                      CASE WHEN c.status IN ('Verified and Closed','Returned to Sender') THEN 1 ELSE 0 END,
                                      c.deadline_at ASC,c.updated_at ASC""",
                          (session["user_id"],)).fetchall()
        reminders=con.execute("""SELECT * FROM reminders
                                WHERE recipient_id=? AND acknowledged_at IS NULL
                                ORDER BY created_at DESC""",
                              (session["user_id"],)).fetchall()
        due_count=sum(1 for row in rows if row["assigned_ce"]==session["user_id"] and row["deadline_at"] and row["deadline_at"]<=now() and row["status"] not in ("Verified and Closed","Returned to Sender"))
        day_start=local_now().strftime("%Y-%m-%d 00:00:00")
        horizon=(local_now()+timedelta(hours=2)).replace(microsecond=0).isoformat(sep=" ")
        soon_count=0
        for record in rows:
            active=record["assigned_ce"]==session["user_id"] and record["deadline_at"] and record["status"] not in ("Verified and Closed","Returned to Sender")
            overdue=active and record["deadline_at"]<=now()
            soon=active and now()<record["deadline_at"]<=horizon
            if soon: soon_count+=1
            if overdue or soon:
                reminder_type="Deadline alert" if overdue else "Deadline soon"
                existing=con.execute("SELECT id FROM reminders WHERE consignment_id=? AND recipient_id=? AND reminder_type=? AND created_at>=? LIMIT 1",(record["id"],session["user_id"],reminder_type,day_start)).fetchone()
                if not existing and overdue:
                    text=f"DEADLINE PASSED: {record['ce_id']} for {record['destination_branch']} was due {record['deadline_at']}. Update status or record a delivery exception immediately."
                    con.execute("INSERT INTO reminders(consignment_id,recipient_id,reminder_type,message,created_at) VALUES(?,?,?,?,?)",(record["id"],session["user_id"],"Deadline alert",text,now()))
                elif not existing and soon:
                    text=f"DUE SOON: {record['ce_id']} for {record['destination_branch']} is due at {record['deadline_at']}. Complete the next delivery step and update the tracker."
                    con.execute("INSERT INTO reminders(consignment_id,recipient_id,reminder_type,message,created_at) VALUES(?,?,?,?,?)",(record["id"],session["user_id"],"Deadline soon",text,now()))
        reminders=con.execute("SELECT * FROM reminders WHERE recipient_id=? AND acknowledged_at IS NULL ORDER BY created_at DESC",(session["user_id"],)).fetchall()
    return render_template("ce.html",rows=rows,reminders=reminders,due_count=due_count,soon_count=soon_count)

@app.route("/manager/ces", methods=["GET", "POST"])
@login_required
@role_required("manager")
def manage_ces():

    if request.method == "POST":
        ce_id = request.form.get("ce_id", "").strip()
        full_name = request.form.get("full_name", "").strip()
        password = request.form.get("password", "")

        # Validate the submitted details
        if not ce_id or not full_name or not password:
            flash("Please fill in all fields.", "danger")

        elif len(ce_id) > 30 or len(full_name) > 100:
            flash("CE ID or name is too long.", "danger")

        elif not re.fullmatch(r"[A-Za-z0-9_.-]{3,30}", ce_id):
            flash("CE username must be 3–30 letters, digits, dots, dashes, or underscores.", "danger")

        elif len(password) < 12 or len(password) > 256:
            flash("CE passwords must contain 12–256 characters.", "danger")

        else:
            try:
                with db() as con:
                    con.execute("""
                        INSERT INTO users
                        (username, password_hash, role, full_name)
                        VALUES (?, ?, 'ce', ?)
                    """, (
                        ce_id,
                        generate_password_hash(password),
                        full_name
                    ))

                credentials=io.BytesIO(("MUTHOOT DELIVERY TRACKER — NEW CE CREDENTIAL\n\n"+f"Name: {full_name}\nUsername: {ce_id}\nTemporary password: {password}\n\n"+"Store this file securely and provide it to the CE. Delete this file after secure delivery. The password is stored only as a one-way hash in the tracker.\n").encode("utf-8"))
                return send_file(credentials,as_attachment=True,download_name=f"CE-{secure_filename(ce_id)}-credentials.txt",mimetype="text/plain")

            except DB_INTEGRITY_ERRORS:
                flash(
                    "This CE ID already exists. Please use a different ID.",
                    "danger"
                )

    with db() as con:
        ces = con.execute("""
            SELECT id, username, full_name, active
            FROM users
            WHERE role = 'ce'
            ORDER BY id DESC
        """).fetchall()

    return render_template("ce_register.html", ces=ces)


@app.route("/manager/performance")
@login_required
@role_required("manager")
def ce_performance():
    with db() as con:

        # Performance of each delivery executive
        performance = con.execute("""
            SELECT
                u.id,
                u.username,
                u.full_name,
                COUNT(c.id) AS total,
                SUM(CASE WHEN c.status = 'Verified and Closed'
                    THEN 1 ELSE 0 END) AS completed,
                SUM(CASE WHEN c.status = 'Delivery Exception'
                    THEN 1 ELSE 0 END) AS exceptions,
                SUM(CASE WHEN c.id IS NOT NULL
                    AND c.status NOT IN (
                        'Verified and Closed',
                        'Returned to Sender'
                    )
                    THEN 1 ELSE 0 END) AS pending
            FROM users u
            LEFT JOIN consignments c ON c.assigned_ce = u.id
            WHERE u.role = 'ce'
            GROUP BY u.id, u.username, u.full_name
            ORDER BY total DESC, u.full_name
        """).fetchall()

        # Overall dashboard summary
        summary = con.execute("""
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN status = 'Verified and Closed'
                    THEN 1 ELSE 0 END) AS completed,
                SUM(CASE WHEN status NOT IN (
                    'Verified and Closed',
                    'Returned to Sender'
                ) THEN 1 ELSE 0 END) AS pending,
                SUM(CASE WHEN status = 'Delivery Exception'
                    THEN 1 ELSE 0 END) AS exceptions
            FROM consignments
        """).fetchone()

        # Number of registered CEs
        ce_count = con.execute("""
            SELECT COUNT(*)
            FROM users
            WHERE role = 'ce'
        """).fetchone()[0]

        # Overall consignment status distribution
        status_rows = con.execute("""
            SELECT status, COUNT(*) AS total
            FROM consignments
            GROUP BY status
            ORDER BY total DESC
        """).fetchall()

    # Data for CE comparison bar chart
    ce_labels = [row["full_name"] for row in performance]
    completed_data = [row["completed"] or 0 for row in performance]
    pending_data = [row["pending"] or 0 for row in performance]
    exception_data = [row["exceptions"] or 0 for row in performance]

    # Data for status doughnut chart
    status_labels = [row["status"] for row in status_rows]
    status_data = [row["total"] for row in status_rows]

    return render_template(
        "performance.html",
        performance=performance,
        summary=summary,
        ce_count=ce_count,
        ce_labels=ce_labels,
        completed_data=completed_data,
        pending_data=pending_data,
        exception_data=exception_data,
        status_labels=status_labels,
        status_data=status_data
    )


@app.route("/consignment/new",methods=["GET","POST"])
@login_required
@role_required("manager")
def new_consignment():
    with db() as con:
        ces=con.execute("SELECT id,full_name FROM users WHERE role='ce' AND active=1").fetchall()
    if request.method=="POST":
        data={k:request.form.get(k,"").strip() for k in
              ["ce_id","rvl_code","prc_code","customer_name","destination_branch","destination_address","assigned_ce","notes","deadline_at"]}
        if not data["ce_id"] or not data["rvl_code"] or not data["customer_name"] or not data["destination_branch"]:
            flash("CE ID, RVL code, customer name and destination branch are required.","danger")
            return render_template("new.html",ces=ces,data=data,default_deadline=default_deadline())
        if not data["deadline_at"]:
            flash("A delivery deadline is required.","danger")
            return render_template("new.html",ces=ces,data=data,default_deadline=default_deadline())
        try:
            deadline=datetime.strptime(data["deadline_at"],"%Y-%m-%dT%H:%M").strftime("%Y-%m-%d %H:%M:00")
        except ValueError:
            flash("Enter a valid delivery deadline.","danger")
            return render_template("new.html",ces=ces,data=data,default_deadline=default_deadline())
        valid_ce_ids={str(user["id"]) for user in ces}
        if data["assigned_ce"] and data["assigned_ce"] not in valid_ce_ids:
            flash("Choose an active Customer Executive from the list.","danger")
            return render_template("new.html",ces=ces,data=data,default_deadline=default_deadline())
        assigned=int(data["assigned_ce"]) if data["assigned_ce"] else None
        try:
            with db() as con:
                cur=con.execute("""INSERT INTO consignments
                  (ce_id,rvl_code,prc_code,customer_name,destination_branch,destination_address,assigned_ce,notes,deadline_at,created_at,updated_at)
                  VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                  (data["ce_id"],data["rvl_code"],data["prc_code"] or None,data["customer_name"],
                   data["destination_branch"],data["destination_address"],assigned,data["notes"],deadline,now(),now()))
                log_event(con,cur.lastrowid,"Consignment registered",None,"Registered","Created by manager")
            flash("Consignment registered.","success")
            return redirect(url_for("manager_dashboard"))
        except DB_INTEGRITY_ERRORS:
            flash("CE ID and RVL code must be unique. PRC code must also be unique when provided.","danger")
    return render_template("new.html",ces=ces,data={},default_deadline=default_deadline())

@app.route("/consignment/<int:cid>")
@login_required
def detail(cid):
    row=get_record(cid)
    if not row: abort(404)
    if session["role"]=="ce" and row["assigned_ce"] not in (None,session["user_id"]): abort(403)
    with db() as con:
        events=con.execute("""SELECT e.*,u.full_name FROM events e LEFT JOIN users u ON e.actor_id=u.id
                              WHERE e.consignment_id=? ORDER BY e.created_at DESC""",(cid,)).fetchall()
        ces=con.execute("SELECT id,full_name FROM users WHERE role='ce' AND active=1").fetchall()
        reminders=con.execute("SELECT * FROM reminders WHERE consignment_id=? ORDER BY created_at DESC",(cid,)).fetchall()
    return render_template("detail.html",row=row,events=events,ces=ces,reminders=reminders,
                           courier_statuses=COURIER_STATUSES,
                           ce_statuses=CE_TRANSITIONS.get(row["status"], []))

@app.route("/consignment/<int:cid>/assign",methods=["POST"])
@login_required
@role_required("manager")
def assign(cid):
    ce=request.form.get("assigned_ce")
    with db() as con:
        row=con.execute("SELECT * FROM consignments WHERE id=?",(cid,)).fetchone()
        if not row: abort(404)
        if ce and (not ce.isdigit() or not con.execute("SELECT id FROM users WHERE id=? AND role='ce' AND active=1",(int(ce),)).fetchone()):
            flash("Choose a valid active Customer Executive.","danger")
            return redirect(url_for("detail",cid=cid))
        old=row["assigned_ce"]
        new=int(ce) if ce else None
        con.execute("UPDATE consignments SET assigned_ce=?,updated_at=? WHERE id=?",(new,now(),cid))
        log_event(con,cid,"CE assignment changed",row["status"],row["status"],f"Assigned CE user ID: {new}")
    flash("CE assignment updated.","success")
    return redirect(url_for("detail",cid=cid))

@app.route("/consignment/<int:cid>/deadline",methods=["POST"])
@login_required
@role_required("manager")
def update_deadline(cid):
    value=request.form.get("deadline_at","").strip()
    try:
        deadline=datetime.strptime(value,"%Y-%m-%dT%H:%M").strftime("%Y-%m-%d %H:%M:00")
    except ValueError:
        flash("Enter a valid delivery deadline.","danger")
        return redirect(url_for("detail",cid=cid))
    with db() as con:
        row=con.execute("SELECT * FROM consignments WHERE id=?",(cid,)).fetchone()
        if not row: abort(404)
        if row["status"] in ("Verified and Closed","Returned to Sender"):
            flash("A closed consignment deadline cannot be changed.","warning")
        else:
            old=row["deadline_at"]
            con.execute("UPDATE consignments SET deadline_at=?,updated_at=? WHERE id=?",(deadline,now(),cid))
            log_event(con,cid,"Delivery deadline changed",row["status"],row["status"],f"{old or 'Not set'} → {deadline}")
            flash("Delivery deadline updated.","success")
    return redirect(url_for("detail",cid=cid))

@app.route("/consignment/<int:cid>/claim",methods=["POST"])
@login_required
@role_required("ce")
def claim(cid):
    with db() as con:
        row=con.execute("SELECT * FROM consignments WHERE id=?",(cid,)).fetchone()
        if not row: abort(404)
        if row["assigned_ce"] not in (None,session["user_id"]):
            flash("This consignment is already assigned to another CE.","danger")
        else:
            cur=con.execute("UPDATE consignments SET assigned_ce=?,updated_at=? WHERE id=? AND assigned_ce IS NULL",(session["user_id"],now(),cid))
            if cur.rowcount==1:
                log_event(con,cid,"CE self-assigned",row["status"],row["status"],"Claimed by CE")
                flash("Consignment assigned to you.","success")
            else:
                flash("Another CE claimed this consignment first. Refresh to view the assignment.","warning")
    return redirect(url_for("ce_dashboard"))

@app.route("/consignment/<int:cid>/courier",methods=["POST"])
@login_required
@role_required("manager")
def courier_update(cid):
    new=request.form.get("status")
    if new not in COURIER_STATUSES: abort(400)
    with db() as con:
        row=con.execute("SELECT * FROM consignments WHERE id=?",(cid,)).fetchone()
        if not row: abort(404)
        old=row["status"]
        if new=="Courier Delivered - CE Acknowledgement Pending":
            con.execute("""UPDATE consignments SET status=?,courier_delivered_at=?,updated_at=? WHERE id=?""",(new,now(),now(),cid))
        else:
            con.execute("UPDATE consignments SET status=?,updated_at=? WHERE id=?",(new,now(),cid))
        log_event(con,cid,"Professional Courier status updated",old,new,request.form.get("note",""))
    flash("Courier milestone updated.","success")
    return redirect(url_for("detail",cid=cid))

@app.route("/consignment/<int:cid>/ce-update",methods=["POST"])
@login_required
@role_required("ce")
def ce_update(cid):
    new=request.form.get("status")
    note=request.form.get("note","").strip()
    if new not in CE_STATUSES: abort(400)
    with db() as con:
        row=con.execute("SELECT * FROM consignments WHERE id=?",(cid,)).fetchone()
        if not row: abort(404)
        if row["assigned_ce"] != session["user_id"]: abort(403)
        old=row["status"]
        if new not in CE_TRANSITIONS.get(old, []):
            flash("This status change is not available at the current delivery stage.","danger")
            return redirect(url_for("detail",cid=cid))
        if new=="Handed Over to Branch - Proof Pending":
            file=request.files.get("proof")
            if not file or not file.filename:
                flash("A signed/sealed delivery proof file is mandatory for branch handover.","danger")
                return redirect(url_for("detail",cid=cid))
            ext=file.filename.rsplit(".",1)[-1].lower() if "." in file.filename else ""
            if ext not in ALLOWED:
                flash("Allowed proof formats: JPG, JPEG, PNG, WEBP or PDF.","danger")
                return redirect(url_for("detail",cid=cid))
            safe=secure_filename(file.filename)
            stored=f"{secrets.token_hex(12)}_{safe}"
            proof_data=file.read()
            if len(proof_data)>3_500_000 or not valid_proof_content(proof_data,ext):
                flash("The proof file is empty, too large, or does not match its file type.","danger")
                return redirect(url_for("detail",cid=cid))
            con.execute("""UPDATE consignments SET status=?,proof_path=?,proof_filename=?,proof_data=?,proof_uploaded_at=?,
                           branch_handover_at=?,updated_at=? WHERE id=?""",
                        (new,stored,safe,proof_data,now(),now(),now(),cid))
            log_event(con,cid,"Branch handover proof uploaded",old,new,note)
        else:
            if new=="Received by CE":
                if old!="Courier Delivered - CE Acknowledgement Pending":
                    flash("CE receipt can only be acknowledged after courier delivery is recorded.","danger")
                    return redirect(url_for("detail",cid=cid))
                con.execute("UPDATE consignments SET ce_received_at=? WHERE id=?",(now(),cid))
            con.execute("UPDATE consignments SET status=?,updated_at=?,exception_reason=? WHERE id=?",
                        (new,now(),note if new in ("Delivery Exception","On Hold") else None,cid))
            log_event(con,cid,"CE status update",old,new,note)
    flash("Status updated.","success")
    return redirect(url_for("detail",cid=cid))


@app.route("/consignment/<int:cid>/acknowledge", methods=["POST"])
@login_required
@role_required("ce")
def acknowledge_receipt(cid):

    with db() as con:

        row = con.execute(
            "SELECT * FROM consignments WHERE id=?",
            (cid,)
        ).fetchone()

        if not row:
            abort(404)

        # Only the assigned CE can acknowledge
        if row["assigned_ce"] != session["user_id"]:
            abort(403)

        # Acknowledge only after courier delivery
        if row["status"] != "Courier Delivered - CE Acknowledgement Pending":
            flash(
                "This consignment is not awaiting CE acknowledgement.",
                "danger"
            )
            return redirect(url_for("detail", cid=cid))

        old_status = row["status"]
        new_status = "Received by CE"

        con.execute("""
            UPDATE consignments
            SET status=?,
                ce_received_at=?,
                updated_at=?
            WHERE id=?
        """, (new_status, now(), now(), cid))

        log_event(
            con,
            cid,
            "CE acknowledged receipt",
            old_status,
            new_status,
            "Consignment received and acknowledged by CE."
        )

    flash("Consignment receipt acknowledged successfully.", "success")

    return redirect(url_for("detail", cid=cid))


@app.route("/consignment/<int:cid>/reattempt", methods=["POST"])
@login_required
@role_required("manager")
def reattempt_delivery(cid):
    note = request.form.get("note", "").strip()

    if not note:
        flash("Please enter the reason for the reattempt.", "danger")
        return redirect(url_for("detail", cid=cid))

    with db() as con:
        row = con.execute(
            "SELECT * FROM consignments WHERE id=?",
            (cid,)
        ).fetchone()

        if not row:
            abort(404)

        if row["status"] != "Delivery Exception":
            flash("Only consignments with a Delivery Exception can be reopened.", "danger")
            return redirect(url_for("detail", cid=cid))

        old_status = row["status"]
        new_status = "CE Holding - Branch Handover Pending"

        con.execute("""
            UPDATE consignments
            SET status=?,
                exception_reason=NULL,
                updated_at=?
            WHERE id=?
        """, (new_status, now(), cid))

        log_event(
            con,
            cid,
            "Delivery reattempt scheduled",
            old_status,
            new_status,
            note
        )

    flash("Consignment reopened for another delivery attempt.", "success")
    return redirect(url_for("detail", cid=cid))

@app.route("/consignment/<int:cid>/verify",methods=["POST"])
@login_required
@role_required("manager")
def verify(cid):
    decision=request.form.get("decision")
    note=request.form.get("note","").strip()
    with db() as con:
        row=con.execute("SELECT * FROM consignments WHERE id=?",(cid,)).fetchone()
        if not row: abort(404)
        old=row["status"]
        if not row["proof_path"] or old!="Handed Over to Branch - Proof Pending":
            flash("No pending branch proof is available for verification.","danger")
            return redirect(url_for("detail",cid=cid))
        if decision=="approve":
            con.execute("""UPDATE consignments SET status='Verified and Closed',verified_at=?,verified_by=?,updated_at=? WHERE id=?""",
                        (now(),session["user_id"],now(),cid))
            log_event(con,cid,"Manager verified branch proof",old,"Verified and Closed",note)
        elif decision=="reject":
            con.execute("""UPDATE consignments SET status='CE Holding - Branch Handover Pending',proof_path=NULL,
                           proof_filename=NULL,proof_uploaded_at=NULL,updated_at=? WHERE id=?""",(now(),cid))
            log_event(con,cid,"Manager rejected branch proof",old,"CE Holding - Branch Handover Pending",note or "Proof rejected; re-upload required")
        else: abort(400)
    flash("Verification decision saved.","success")
    return redirect(url_for("detail",cid=cid))

@app.route("/proof/<int:cid>")
@login_required
def proof(cid):
    row=get_record(cid)
    if not row or not row["proof_path"]: abort(404)
    if session["role"]=="ce" and row["assigned_ce"]!=session["user_id"]: abort(403)
    if row["proof_data"]:
        suffix=(row["proof_filename"] or "").rsplit(".",1)[-1].lower()
        content_type={"pdf":"application/pdf","png":"image/png","jpg":"image/jpeg","jpeg":"image/jpeg","webp":"image/webp"}.get(suffix,"application/octet-stream")
        return send_file(io.BytesIO(row["proof_data"]),as_attachment=False,download_name=row["proof_filename"],mimetype=content_type)
    return send_file(os.path.join(UPLOAD_DIR,row["proof_path"]),as_attachment=False,download_name=row["proof_filename"])

@app.route("/consignment/<int:cid>/proof-capture", methods=["POST"])
@login_required
@role_required("manager")
def capture_proof(cid):
    row=get_record(cid)
    if not row: abort(404)
    if row["status"] not in ("CE Holding - Branch Handover Pending","Branch Delivery In Progress","Handed Over to Branch - Proof Pending"):
        flash("The delivery slip can only be captured during branch handover or proof review.","danger")
        return redirect(url_for("detail",cid=cid))
    if session["role"]=="ce" and row["assigned_ce"]!=session["user_id"]: abort(403)
    file=request.files.get("proof")
    ext=file.filename.rsplit(".",1)[-1].lower() if file and "." in file.filename else ""
    if not file or not file.filename or ext not in ALLOWED:
        flash("Capture or choose a JPG, PNG, WEBP, or PDF slip.","danger")
        return redirect(url_for("detail",cid=cid))
    data=file.read()
    if len(data)>3_500_000 or not valid_proof_content(data,ext):
        flash("The captured file is empty or larger than 3.5 MB.","danger")
        return redirect(url_for("detail",cid=cid))
    safe=secure_filename(file.filename) or f"slip.{ext}"
    old=row["status"]
    next_status="Handed Over to Branch - Proof Pending" if old!="Handed Over to Branch - Proof Pending" else old
    with db() as con:
        con.execute("""UPDATE consignments SET status=?,proof_path=?,proof_filename=?,proof_data=?,proof_uploaded_at=?,
            branch_handover_at=CASE WHEN ?='Handed Over to Branch - Proof Pending' THEN ? ELSE branch_handover_at END,updated_at=? WHERE id=?""",
            (next_status,secrets.token_hex(12)+"_"+safe,safe,data,now(),next_status,now(),now(),cid))
        log_event(con,cid,"Slip captured and uploaded",old,next_status,"Captured from device camera or selected from device")
    flash("Slip image saved to this consignment record.","success")
    return redirect(url_for("detail",cid=cid))

@app.route("/consignment/<int:cid>/remind",methods=["POST"])
@login_required
@role_required("manager")
def remind(cid):
    with db() as con:
        row=con.execute("""SELECT c.*,u.full_name AS ce_name FROM consignments c
                           LEFT JOIN users u ON c.assigned_ce=u.id WHERE c.id=?""",(cid,)).fetchone()
        if not row: abort(404)
        if not row["assigned_ce"]:
            flash("Assign a CE before generating a reminder.","warning")
        else:
            create_reminder(con,row)
            flash("In-app reminder created for the assigned CE.","success")
    return redirect(url_for("detail",cid=cid))

@app.route("/reminder/<int:rid>/ack",methods=["POST"])
@login_required
@role_required("ce")
def ack_reminder(rid):
    with db() as con:
        con.execute("UPDATE reminders SET acknowledged_at=? WHERE id=? AND recipient_id=?",
                    (now(),rid,session["user_id"]))
    flash("Reminder acknowledged.","success")
    return redirect(url_for("ce_dashboard"))

@app.route("/import", methods=["GET", "POST"])
@login_required
@role_required("manager")
def import_excel():

    if request.method == "POST":

        file = request.files.get("file")

        if not file or not file.filename.lower().endswith((".xlsx", ".xlsm")):
            flash("Please upload a valid .xlsx Excel file.", "danger")
            return redirect(url_for("import_excel"))

        try:
            wb = load_workbook(file, read_only=True, data_only=True)
            ws = wb.active

            header_row = next(
                ws.iter_rows(min_row=1, max_row=1, values_only=True),
                None
            )

            if not header_row:
                flash("The Excel file is empty.", "danger")
                return redirect(url_for("import_excel"))

            raw_headers = [
                str(c or "").strip().lower()
                for c in header_row
            ]

            aliases = {
                "ce_id": ["ce_id", "ce id"],
                "rvl_code": ["rvl_code", "rvl code", "/", "rvl no", "rvl number"],
                "prc_code": [
                    "prc_code", "prc code", "pod details",
                    "professional courier no", "professional courier number"
                ],
                "customer_name": [
                    "customer_name", "customer name",
                    "consignee name", "consignee"
                ],
                "destination_branch": [
                    "destination_branch", "destination branch",
                    "dispatch to", "branch"
                ],
                "destination_address": [
                    "destination_address", "destination address",
                    "consignee address", "delivery address"
                ]
            }

            idx = {}

            for target, names in aliases.items():
                for i, heading in enumerate(raw_headers):
                    if heading in names:
                        idx[target] = i
                        break

            required = [
                "ce_id",
                "rvl_code",
                "customer_name",
                "destination_branch"
            ]

            missing = [field for field in required if field not in idx]

            if missing:
                flash(
                    "Missing required Excel columns: " + ", ".join(missing),
                    "danger"
                )
                return redirect(url_for("import_excel"))

            count = 0
            errors = []

            with db() as con:

                # Get existing consignment codes from the database.
                existing = con.execute("""
                    SELECT ce_id, rvl_code, prc_code
                    FROM consignments
                """).fetchall()

                existing_ce = {r["ce_id"] for r in existing}
                existing_rvl = {r["rvl_code"] for r in existing}
                existing_prc = {
                    r["prc_code"] for r in existing if r["prc_code"]
                }

                # Track codes in this Excel file too.
                batch_ce = set()
                batch_rvl = set()
                batch_prc = set()

                for row_number, line in enumerate(
                    ws.iter_rows(min_row=2, values_only=True),
                    start=2
                ):

                    vals = [
                        str(v).strip() if v is not None else ""
                        for v in line
                    ]

                    def val(field):
                        position = idx.get(field)
                        if position is not None and position < len(vals):
                            return vals[position]
                        return ""

                    ce_id = val("ce_id")
                    rvl = val("rvl_code")
                    prc = val("prc_code")
                    customer = val("customer_name")
                    branch = val("destination_branch")
                    address = val("destination_address")

                    # Ignore completely empty rows.
                    if not any(vals):
                        continue

                    # Check required fields.
                    missing_values = []

                    if not ce_id:
                        missing_values.append("CE ID")
                    if not rvl:
                        missing_values.append("RVL code")
                    if not customer:
                        missing_values.append("Customer name")
                    if not branch:
                        missing_values.append("Destination branch")

                    if missing_values:
                        errors.append(
                            f"Row {row_number}: Missing " +
                            ", ".join(missing_values)
                        )
                        continue

                    # Check duplicates in the database.
                    duplicate_fields = []

                    if ce_id in existing_ce:
                        duplicate_fields.append("CE ID")
                    if rvl in existing_rvl:
                        duplicate_fields.append("RVL code")
                    if prc and prc in existing_prc:
                        duplicate_fields.append("PRC code")

                    # Check duplicates within this Excel upload.
                    if ce_id in batch_ce:
                        duplicate_fields.append("CE ID in Excel file")
                    if rvl in batch_rvl:
                        duplicate_fields.append("RVL code in Excel file")
                    if prc and prc in batch_prc:
                        duplicate_fields.append("PRC code in Excel file")

                    if duplicate_fields:
                        errors.append(
                            f"Row {row_number}: Duplicate " +
                            ", ".join(duplicate_fields)
                        )
                        continue

                    try:
                        cur = con.execute("""
                            INSERT INTO consignments
                            (
                                ce_id, rvl_code, prc_code,
                                customer_name, destination_branch,
                                destination_address, notes,
                                deadline_at, created_at, updated_at
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """, (
                            ce_id,
                            rvl,
                            prc or None,
                            customer,
                            branch,
                            address,
                            "Imported from Excel",
                            default_deadline().replace("T", " ")+":00",
                            now(),
                            now()
                        ))

                        log_event(
                            con,
                            cur.lastrowid,
                            "Excel import",
                            None,
                            "Registered",
                            "Imported by manager"
                        )

                        count += 1

                        batch_ce.add(ce_id)
                        batch_rvl.add(rvl)

                        if prc:
                            batch_prc.add(prc)

                    except DB_INTEGRITY_ERRORS:
                        errors.append(
                            f"Row {row_number}: Database rejected this record."
                        )

            wb.close()

            flash(
                f"Excel import completed. Successfully imported: {count}. "
                f"Rows with errors: {len(errors)}.",
                "success" if not errors else "warning"
            )

            for error in errors[:15]:
                flash(error, "danger")

            if len(errors) > 15:
                flash(
                    f"{len(errors) - 15} additional errors were not displayed.",
                    "warning"
                )

            return redirect(url_for("manager_dashboard"))

        except Exception as e:
            flash(
                f"Could not read the Excel file: {type(e).__name__}. "
                "Please check that it is a valid Excel workbook.",
                "danger"
            )
            return redirect(url_for("import_excel"))

    return render_template("import.html")


@app.route("/export")
@login_required
@role_required("manager")
def export_excel():
    with db() as con:
        rows=con.execute("""SELECT c.ce_id,c.rvl_code,c.prc_code,c.customer_name,c.destination_branch,
            c.destination_address,u.full_name AS assigned_ce,c.status,c.courier_booked_at,c.courier_delivered_at,
            c.ce_received_at,c.branch_handover_at,c.deadline_at,c.proof_uploaded_at,c.verified_at,c.exception_reason,c.created_at,c.updated_at
            FROM consignments c LEFT JOIN users u ON c.assigned_ce=u.id ORDER BY c.created_at DESC""").fetchall()
    wb=Workbook(); ws=wb.active; ws.title="Consignments"
    ws.append(list(rows[0].keys()) if rows else ["No records"])
    for r in rows: ws.append(list(r))
    for col in ws.columns:
        letter=col[0].column_letter
        ws.column_dimensions[letter].width=min(max(max(len(str(c.value or "")) for c in col)+2,14),34)
    out=io.BytesIO(); wb.save(out); out.seek(0)
    return send_file(out,as_attachment=True,download_name="muthoot_delivery_report.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

@app.route("/manager/reminders")
@login_required
@role_required("manager")
def reminder_queue():
    with db() as con:
        rows=con.execute("""SELECT r.*,c.ce_id,c.rvl_code,c.prc_code,c.status,u.full_name AS ce_name
            FROM reminders r JOIN consignments c ON c.id=r.consignment_id
            LEFT JOIN users u ON u.id=r.recipient_id ORDER BY r.created_at DESC""").fetchall()
    return render_template("reminders.html",rows=rows)

@app.errorhandler(403)
def forbidden(e): return render_template("error.html",message="You do not have permission to access this page."),403
@app.errorhandler(400)
def bad_request(e): return render_template("error.html",message=getattr(e,"description","The request could not be completed.")),400
@app.errorhandler(404)
def not_found(e): return render_template("error.html",message="The requested record or page was not found."),404
@app.errorhandler(413)
def file_too_large(e):
    flash("The upload is larger than the 4 MB limit. Please reduce the file size and retry.","danger")
    return redirect(request.referrer or url_for("home"))

if __name__=="__main__":
    init_db()
    app.run(host="127.0.0.1",port=int(os.environ.get("PORT","5000")),debug=False)
