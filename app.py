import logging
import os
import re
import threading
import time
import uuid
from flask import (
    Flask,
    render_template,
    request,
    redirect,
    session,
    url_for,
    flash,
    g,
    jsonify,
)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import generate_password_hash, check_password_hash
import mysql.connector
from mysql.connector import errorcode
from dotenv import load_dotenv
from flask_wtf.csrf import CSRFProtect

from config import get_config_class
from matching import cosine_similarity_score, normalize_city, profile_completion, rank_matches

load_dotenv()

_config_cls = get_config_class()
app = Flask(__name__)
app.config.from_object(_config_cls)

if not app.config.get("SECRET_KEY"):
    if os.environ.get("NESTLINK_ENV", "").lower() == "production" or os.environ.get(
        "FLASK_ENV", ""
    ).lower() == "production":
        raise RuntimeError(
            "FLASK_SECRET_KEY must be set in production. See .env.example."
        )
    app.config["SECRET_KEY"] = os.urandom(32).hex()

csrf = CSRFProtect(app)

_LOGIN_TIMING_HASH = generate_password_hash("__nestlink_timing_pad__")

if os.environ.get("TRUST_PROXY", "").strip().lower() in ("1", "true", "yes"):
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

app.logger.setLevel(logging.INFO)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_RE = re.compile(r"^\+?[0-9][0-9\s-]{8,14}$")
DEMO_PASSWORD = "demo12345"

_schema_lock = threading.Lock()
_schema_initialized = False
_demo_token_lock = threading.Lock()
_demo_tokens = {}
_last_demo_launch = {"urls": [], "users": [], "run_key": ""}

def _read_demo_token(token: str):
    if not token:
        return None
    with _demo_token_lock:
        payload = _demo_tokens.get(token)
    if not payload:
        return None
    return {
        "token": token,
        "user_id": int(payload["user_id"]),
        "name": str(payload.get("name") or "User"),
        "cohort_ids": [int(user_id) for user_id in payload.get("cohort_ids", [])],
        "run_key": payload.get("run_key", ""),
    }


def db_config():
    return {
        "host": os.environ.get("MYSQL_HOST", "localhost"),
        "user": os.environ.get("MYSQL_USER", "root"),
        "password": os.environ.get("MYSQL_PASSWORD", ""),
        "database": os.environ.get("MYSQL_DATABASE", "nestlink"),
    }


def _ensure_schema_once():
    global _schema_initialized
    with _schema_lock:
        if _schema_initialized:
            return
        try:
            init_schema()
        except mysql.connector.Error as err:
            app.logger.warning("Database schema init failed (will retry next process): %s", err)
        _schema_initialized = True


def get_db():
    _ensure_schema_once()
    if "db_conn" not in g:
        g.db_conn = mysql.connector.connect(**db_config())
    return g.db_conn


@app.before_request
def load_active_user():
    # Demo tabs carry a token in the URL so one browser can show multiple demo users at once.
    requested_token = request.args.get("token", "").strip() or session.get("demo_token", "")
    demo_payload = _read_demo_token(requested_token)
    g.demo_token = requested_token if demo_payload else ""
    g.demo_user = demo_payload
    g.active_user_id = demo_payload["user_id"] if demo_payload else session.get("user_id")
    g.active_user_name = demo_payload["name"] if demo_payload else session.get("user", "User")
    g.is_demo_mode = bool(demo_payload)
    g.demo_cohort_ids = demo_payload.get("cohort_ids", []) if demo_payload else []
    g.demo_run_key = demo_payload.get("run_key", "") if demo_payload else ""


@app.context_processor
def inject_navigation_helpers():
    def token_aware_url_for(endpoint, **values):
        demo_token = getattr(g, "demo_token", "")
        if endpoint != "static" and demo_token and "token" not in values:
            values["token"] = demo_token
        return url_for(endpoint, **values)

    return {
        "url_for": token_aware_url_for,
        "active_user_name": getattr(g, "active_user_name", session.get("user", "User")),
        "demo_mode": getattr(g, "is_demo_mode", False),
    }


@app.teardown_appcontext
def close_db(_error):
    conn = g.pop("db_conn", None)
    if conn is not None and conn.is_connected():
        conn.close()


def init_schema():
    conn = mysql.connector.connect(**db_config())
    cur = conn.cursor()
    try:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS feedback (
                id INT AUTO_INCREMENT PRIMARY KEY,
                user_id INT NULL,
                message TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        try:
            cur.execute("ALTER TABLE users MODIFY COLUMN password VARCHAR(255)")
        except mysql.connector.Error:
            pass
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_messages (
                id INT AUTO_INCREMENT PRIMARY KEY,
                sender_id INT NOT NULL,
                recipient_id INT NOT NULL,
                body VARCHAR(2000) NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                INDEX idx_chat_sender (sender_id),
                INDEX idx_chat_recipient (recipient_id)
            )
            """
        )
        try:
            cur.execute("ALTER TABLE profiles ADD COLUMN profession VARCHAR(120) NULL")
        except mysql.connector.Error:
            pass
        for ddl in (
            "ALTER TABLE profiles ADD COLUMN work_mode VARCHAR(40) NULL",
            "ALTER TABLE profiles ADD COLUMN smoking VARCHAR(20) NULL",
            "ALTER TABLE profiles ADD COLUMN pets VARCHAR(20) NULL",
            "ALTER TABLE profiles ADD COLUMN food_preference VARCHAR(30) NULL",
            "ALTER TABLE profiles ADD COLUMN noise_tolerance VARCHAR(20) NULL",
            "ALTER TABLE profiles ADD COLUMN move_in_month VARCHAR(20) NULL",
            "ALTER TABLE profiles ADD COLUMN govt_id_type VARCHAR(30) NULL",
            "ALTER TABLE profiles ADD COLUMN govt_id_number VARCHAR(80) NULL",
            "ALTER TABLE profiles ADD COLUMN id_verified TINYINT(1) NOT NULL DEFAULT 0",
            "ALTER TABLE profiles ADD COLUMN parent_name VARCHAR(120) NULL",
            "ALTER TABLE profiles ADD COLUMN parent_phone VARCHAR(30) NULL",
            "CREATE INDEX idx_profiles_city_budget ON profiles (city, budget)",
            "CREATE INDEX idx_profiles_sleep_clean ON profiles (sleep_time, cleanliness)",
            "CREATE INDEX idx_profiles_verified ON profiles (id_verified)",
        ):
            try:
                cur.execute(ddl)
            except mysql.connector.Error:
                pass
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS connection_requests (
                id INT AUTO_INCREMENT PRIMARY KEY,
                requester_id INT NOT NULL,
                recipient_id INT NOT NULL,
                status VARCHAR(20) NOT NULL DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                responded_at TIMESTAMP NULL DEFAULT NULL,
                UNIQUE KEY uniq_connection_pair (requester_id, recipient_id),
                INDEX idx_connection_recipient (recipient_id),
                INDEX idx_connection_status (status)
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS parent_notifications (
                id INT AUTO_INCREMENT PRIMARY KEY,
                connection_id INT NOT NULL,
                sender_user_id INT NOT NULL,
                recipient_user_id INT NOT NULL,
                parent_name VARCHAR(120) NOT NULL,
                parent_phone VARCHAR(30) NOT NULL,
                message TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                INDEX idx_parent_notification_connection (connection_id),
                INDEX idx_parent_notification_recipient (recipient_user_id)
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS rooms (
                id INT AUTO_INCREMENT PRIMARY KEY,
                user1_id INT NOT NULL,
                user2_id INT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE KEY uniq_room_pair (user1_id, user2_id)
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS expenses (
                id INT AUTO_INCREMENT PRIMARY KEY,
                room_id INT NOT NULL,
                title VARCHAR(160) NOT NULL,
                amount DECIMAL(10,2) NOT NULL,
                paid_by INT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                INDEX idx_expenses_room_created (room_id, created_at)
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS room_messages (
                id INT AUTO_INCREMENT PRIMARY KEY,
                room_id INT NOT NULL,
                sender_id INT NOT NULL,
                message TEXT NOT NULL,
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                INDEX idx_room_messages_room_time (room_id, timestamp)
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id INT AUTO_INCREMENT PRIMARY KEY,
                room_id INT NOT NULL,
                task VARCHAR(255) NOT NULL,
                assigned_to INT NOT NULL,
                status VARCHAR(20) NOT NULL DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                INDEX idx_tasks_room_status (room_id, status)
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS user_status (
                user_id INT PRIMARY KEY,
                status VARCHAR(20) NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS private_notes (
                id INT AUTO_INCREMENT PRIMARY KEY,
                room_id INT NOT NULL,
                writer_id INT NOT NULL,
                target_user_id INT NOT NULL,
                note TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                INDEX idx_private_notes_writer_room (writer_id, room_id, created_at)
            )
            """
        )
        conn.commit()
    finally:
        cur.close()
        conn.close()


def _fmt_dt(value):
    if value is None:
        return ""
    if hasattr(value, "strftime"):
        return value.strftime("%d %b %Y, %H:%M")
    return str(value)


def _budget_rel_diff(a: float, b: float) -> float:
    a, b = float(a), float(b)
    m = max(abs(a), abs(b), 1.0)
    return abs(a - b) / m


def _budget_fit_label(rel_diff: float, max_diff: float) -> str:
    if rel_diff <= max_diff * 0.4:
        return "Strong budget fit"
    if rel_diff <= max_diff:
        return "Compatible budget"
    return "Budget differs — still listed"


def _can_message_pair(cur, user_a, user_b):
    if user_a == user_b:
        return False
    cur.execute(
        """
        SELECT 1 FROM profiles p1
        INNER JOIN profiles p2
          ON LOWER(TRIM(p1.city)) = LOWER(TRIM(p2.city))
        WHERE p1.user_id = %s AND p2.user_id = %s
        """,
        (user_a, user_b),
    )
    return cur.fetchone() is not None


@app.errorhandler(mysql.connector.Error)
def handle_db_error(err):
    app.logger.exception("Database error: %s", err)
    flash("Something went wrong with the database. Please try again shortly.", "error")
    if "user_id" in session:
        return redirect(url_for("dashboard"))
    return redirect(url_for("login"))


@app.route("/health")
def health():
    """Load balancers / PaaS probes."""
    try:
        conn = mysql.connector.connect(**db_config())
        cur = conn.cursor()
        cur.execute("SELECT 1")
        cur.fetchone()
        cur.close()
        conn.close()
    except mysql.connector.Error:
        return jsonify(status="unhealthy", database="down"), 503
    return jsonify(status="ok", database="up")


@app.route("/")
def home():
    return render_template("index.html")


@app.route("/signup")
def signup():
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute("SELECT * FROM users WHERE email=%s", (email,))
            user = cur.fetchone()
        finally:
            cur.close()

        if not user:
            check_password_hash(_LOGIN_TIMING_HASH, password)
            flash("Invalid email or password.", "error")
            return redirect(url_for("login"))

        stored_pw = user[3]
        ok = False
        if check_password_hash(stored_pw, password):
            ok = True
        elif stored_pw == password:
            new_hash = generate_password_hash(password)
            cur2 = conn.cursor()
            try:
                cur2.execute(
                    "UPDATE users SET password=%s WHERE id=%s", (new_hash, user[0])
                )
                conn.commit()
            finally:
                cur2.close()
            ok = True

        if ok:
            session.clear()
            session["user"] = user[1]
            session["user_id"] = user[0]
            return redirect(url_for("dashboard"))

        flash("Invalid email or password.", "error")
        return redirect(url_for("login"))

    return render_template("login.html")


@app.route("/register", methods=["POST"])
def register():
    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")

    if not name or not email or not password:
        flash("Please fill in all fields.", "error")
        return redirect(url_for("login"))
    if len(name) > 120:
        flash("Name is too long.", "error")
        return redirect(url_for("login"))
    if not EMAIL_RE.match(email):
        flash("Please enter a valid email address.", "error")
        return redirect(url_for("login"))
    if len(password) < 8:
        flash("Password must be at least 8 characters.", "error")
        return redirect(url_for("login"))
    if len(password) > 256:
        flash("Password is too long.", "error")
        return redirect(url_for("login"))

    hashed = generate_password_hash(password)
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute(
            "INSERT INTO users (name, email, password) VALUES (%s, %s, %s)",
            (name, email, hashed),
        )
        conn.commit()
        flash("Account created. You can sign in now.", "success")
        return redirect(url_for("login"))
    except mysql.connector.Error as err:
        conn.rollback()
        if err.errno == errorcode.ER_DUP_ENTRY:
            flash("That email is already registered.", "error")
        else:
            flash("Could not create account. Please try again.", "error")
        return redirect(url_for("login"))
    finally:
        cur.close()


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("home"))


@csrf.exempt
@app.route("/demo/create-users", methods=["POST"])
def demo_create_users():
    run_key, created_users = _create_demo_users()

    return jsonify(
        status="ok",
        run_key=run_key,
        password=DEMO_PASSWORD,
        user_a_id=next(user["id"] for user in created_users if user["slot"] == "user_a"),
        user_b_id=next(user["id"] for user in created_users if user["slot"] == "user_b"),
        user_c_id=next(user["id"] for user in created_users if user["slot"] == "user_c"),
        users=created_users,
    )


@csrf.exempt
@app.route("/demo/run-matching", methods=["POST"])
def demo_run_matching():
    payload = request.get_json(silent=True) or request.form
    try:
        user_a_id = int(payload.get("user_a_id"))
        user_b_id = int(payload.get("user_b_id"))
        user_c_id = int(payload.get("user_c_id"))
    except (TypeError, ValueError, AttributeError):
        return jsonify(status="error", message="user_a_id, user_b_id, and user_c_id are required."), 400

    users = [
        {"slot": "user_a", "id": user_a_id, "name": "demo_user_a"},
        {"slot": "user_b", "id": user_b_id, "name": "demo_user_b"},
        {"slot": "user_c", "id": user_c_id, "name": "demo_user_c"},
    ]
    matching = _run_demo_matching_for_users(users)
    if not matching:
        return jsonify(status="error", message="Demo users are not ready yet."), 409

    return jsonify(
        status="ok",
        user_a_id=user_a_id,
        user_b_id=user_b_id,
        user_c_id=user_c_id,
        similarities=matching["similarities"],
        suggestions=matching["suggestions"],
    )


@app.route("/demo/login/<int:user_id>")
def demo_login(user_id):
    token = request.args.get("token", "").strip()
    demo_payload = _read_demo_token(token)
    if not demo_payload or int(demo_payload["user_id"]) != int(user_id):
        flash("Demo login token is invalid or expired. Start a fresh demo run.", "error")
        return redirect(url_for("login"))

    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("SELECT id, name FROM users WHERE id=%s", (user_id,))
        user = cur.fetchone()
    finally:
        cur.close()

    if not user:
        flash("Demo user not found. Start a fresh demo run.", "error")
        return redirect(url_for("login"))

    session["demo_token"] = token
    session["user_id"] = user[0]
    session["user"] = user[1]
    return redirect(url_for("dashboard", token=token))


@csrf.exempt
@app.route("/demo/start", methods=["GET", "POST"])
def demo_start():
    run_key, created_users = _create_demo_users()
    matching = _run_demo_matching_for_users(created_users)
    if not matching:
        return jsonify(status="error", message="Demo users were created but profiles are not ready."), 409

    cohort_ids = [user["id"] for user in created_users]
    urls = []
    for user in created_users:
        token = _issue_demo_token(user["id"], user["name"], cohort_ids, run_key)
        urls.append(url_for("demo_login", user_id=user["id"], token=token))

    launch_payload = {
        "run_key": run_key,
        "user_a_id": next(user["id"] for user in created_users if user["slot"] == "user_a"),
        "user_b_id": next(user["id"] for user in created_users if user["slot"] == "user_b"),
        "user_c_id": next(user["id"] for user in created_users if user["slot"] == "user_c"),
        "urls": urls,
        "matching": {
            "similarities": matching["similarities"],
            "suggestions": matching["suggestions"],
        },
        "users": created_users,
    }
    _last_demo_launch.update(launch_payload)
    return jsonify(launch_payload)


@app.route("/demo")
def demo_page():
    return render_template("demo.html", last_demo_launch=_last_demo_launch)


@app.route("/dashboard")
def dashboard():
    user_id, redirect_response = _require_active_user()
    if redirect_response:
        return redirect_response

    conn = get_db()
    cur = conn.cursor()
    try:
        profile = _fetch_profile(cur, user_id)
        cur.execute(
            """
            SELECT
                SUM(CASE WHEN recipient_id=%s AND status='pending' THEN 1 ELSE 0 END),
                SUM(CASE WHEN (requester_id=%s OR recipient_id=%s) AND status='accepted' THEN 1 ELSE 0 END)
            FROM connection_requests
            """,
            (user_id, user_id, user_id),
        )
        connection_counts = cur.fetchone() or (0, 0)
    finally:
        cur.close()

    has_profile = profile is not None
    _, _, matched_users = _ranked_matches_for_user(user_id, include_statuses=False, limit=3)
    return render_template(
        "dashboard.html",
        has_profile=has_profile,
        matched_users=matched_users,
        profile_completion=profile_completion(profile) if profile else 0,
        incoming_connection_count=int(connection_counts[0] or 0),
        accepted_connection_count=int(connection_counts[1] or 0),
        is_verified=_is_profile_verified(profile),
    )


@app.route("/profile")
def profile_page():
    user_id, redirect_response = _require_active_user()
    if redirect_response:
        return redirect_response

    conn = get_db()
    cur = conn.cursor()
    try:
        profile = _fetch_profile(cur, user_id)
    finally:
        cur.close()

    return render_template("profile.html", profile=profile)


PROFILE_COLUMNS = (
    "user_id",
    "age",
    "city",
    "budget",
    "sleep_time",
    "cleanliness",
    "profession",
    "work_mode",
    "smoking",
    "pets",
    "food_preference",
    "noise_tolerance",
    "move_in_month",
    "govt_id_type",
    "govt_id_number",
    "id_verified",
    "parent_name",
    "parent_phone",
)

PROFILE_SELECT = """
    SELECT user_id, age, city, budget, sleep_time, cleanliness,
           COALESCE(profession, ''), COALESCE(work_mode, ''), COALESCE(smoking, ''),
           COALESCE(pets, ''), COALESCE(food_preference, ''), COALESCE(noise_tolerance, ''),
           COALESCE(move_in_month, ''), COALESCE(govt_id_type, ''),
           COALESCE(govt_id_number, ''), COALESCE(id_verified, 0),
           COALESCE(parent_name, ''), COALESCE(parent_phone, '')
    FROM profiles
"""


def _row_to_profile(row):
    if not row:
        return None
    profile = dict(zip(PROFILE_COLUMNS, row))
    profile["city"] = normalize_city(profile.get("city", ""))
    return profile


def _fetch_profile(cur, user_id):
    cur.execute(f"{PROFILE_SELECT} WHERE user_id=%s", (user_id,))
    return _row_to_profile(cur.fetchone())


def _is_profile_verified(profile):
    if not profile:
        return False
    return bool(profile.get("id_verified")) and bool(profile.get("govt_id_number"))


def _shareable_profile(profile, user_name, user_email):
    return {
        "name": user_name,
        "email": user_email,
        "city": profile.get("city", ""),
        "budget": profile.get("budget", ""),
        "profession": profile.get("profession", ""),
        "sleep_time": profile.get("sleep_time", ""),
        "cleanliness": profile.get("cleanliness", ""),
        "work_mode": profile.get("work_mode", ""),
        "food_preference": profile.get("food_preference", ""),
        "noise_tolerance": profile.get("noise_tolerance", ""),
        "move_in_month": profile.get("move_in_month", ""),
        "parent_name": profile.get("parent_name", ""),
        "parent_phone": profile.get("parent_phone", ""),
        "govt_id_type": profile.get("govt_id_type", ""),
        "verified": _is_profile_verified(profile),
    }


def _canonical_room_pair(user_a, user_b):
    first, second = sorted((int(user_a), int(user_b)))
    return first, second


def _ensure_room(cur, user_a, user_b):
    user1_id, user2_id = _canonical_room_pair(user_a, user_b)
    cur.execute(
        "SELECT id FROM rooms WHERE user1_id=%s AND user2_id=%s",
        (user1_id, user2_id),
    )
    row = cur.fetchone()
    if row:
        return row[0]

    cur.execute(
        "INSERT INTO rooms (user1_id, user2_id) VALUES (%s, %s)",
        (user1_id, user2_id),
    )
    return cur.lastrowid


def _load_room(cur, room_id):
    cur.execute(
        """
        SELECT r.id, r.user1_id, r.user2_id, r.created_at,
               u1.name, u1.email, u2.name, u2.email
        FROM rooms r
        JOIN users u1 ON u1.id = r.user1_id
        JOIN users u2 ON u2.id = r.user2_id
        WHERE r.id=%s
        """,
        (room_id,),
    )
    row = cur.fetchone()
    if not row:
        return None
    return {
        "id": row[0],
        "user1_id": row[1],
        "user2_id": row[2],
        "created_at": _fmt_dt(row[3]),
        "user1_name": row[4],
        "user1_email": row[5],
        "user2_name": row[6],
        "user2_email": row[7],
    }


def _room_partner_id(room, current_user_id):
    if room["user1_id"] == current_user_id:
        return room["user2_id"]
    return room["user1_id"]


def _require_room_access(cur, room_id, current_user_id):
    room = _load_room(cur, room_id)
    if not room:
        return None
    if current_user_id not in (room["user1_id"], room["user2_id"]):
        return None
    return room


def _roommate_status_map(cur, user_ids):
    if not user_ids:
        return {}
    placeholders = ", ".join(["%s"] * len(user_ids))
    cur.execute(
        f"SELECT user_id, status, updated_at FROM user_status WHERE user_id IN ({placeholders})",
        tuple(user_ids),
    )
    status_map = {
        row[0]: {"status": row[1], "updated_at": _fmt_dt(row[2])}
        for row in cur.fetchall()
    }
    for user_id in user_ids:
        status_map.setdefault(user_id, {"status": "Available", "updated_at": ""})
    return status_map


def _room_expenses(cur, room_id):
    cur.execute(
        """
        SELECT e.id, e.title, e.amount, e.paid_by, e.created_at, u.name
        FROM expenses e
        JOIN users u ON u.id = e.paid_by
        WHERE e.room_id=%s
        ORDER BY e.created_at DESC, e.id DESC
        """,
        (room_id,),
    )
    return [
        {
            "id": row[0],
            "title": row[1],
            "amount": float(row[2]),
            "paid_by": row[3],
            "created_at": _fmt_dt(row[4]),
            "paid_by_name": row[5],
        }
        for row in cur.fetchall()
    ]


def _room_messages(cur, room_id):
    cur.execute(
        """
        SELECT m.id, m.sender_id, m.message, m.timestamp, u.name
        FROM room_messages m
        JOIN users u ON u.id = m.sender_id
        WHERE m.room_id=%s
        ORDER BY m.timestamp ASC, m.id ASC
        """,
        (room_id,),
    )
    return [
        {
            "id": row[0],
            "sender_id": row[1],
            "message": row[2],
            "timestamp": _fmt_dt(row[3]),
            "sender_name": row[4],
        }
        for row in cur.fetchall()
    ]


def _room_tasks(cur, room_id):
    cur.execute(
        """
        SELECT t.id, t.task, t.assigned_to, t.status, t.created_at, u.name
        FROM tasks t
        JOIN users u ON u.id = t.assigned_to
        WHERE t.room_id=%s
        ORDER BY FIELD(t.status, 'pending', 'completed'), t.created_at DESC, t.id DESC
        """,
        (room_id,),
    )
    return [
        {
            "id": row[0],
            "task": row[1],
            "assigned_to": row[2],
            "status": row[3],
            "created_at": _fmt_dt(row[4]),
            "assigned_to_name": row[5],
        }
        for row in cur.fetchall()
    ]


def _private_notes_for_writer(cur, room_id, writer_id):
    cur.execute(
        """
        SELECT pn.id, pn.target_user_id, pn.note, pn.created_at, u.name
        FROM private_notes pn
        JOIN users u ON u.id = pn.target_user_id
        WHERE pn.room_id=%s AND pn.writer_id=%s
        ORDER BY pn.created_at DESC, pn.id DESC
        """,
        (room_id, writer_id),
    )
    return [
        {
            "id": row[0],
            "target_user_id": row[1],
            "note": row[2],
            "created_at": _fmt_dt(row[3]),
            "target_user_name": row[4],
        }
        for row in cur.fetchall()
    ]


def _expense_balance_summary(room, expenses):
    participants = {
        room["user1_id"]: room["user1_name"],
        room["user2_id"]: room["user2_name"],
    }
    contributions = {user_id: 0.0 for user_id in participants}
    total = 0.0

    for expense in expenses:
        total += float(expense["amount"])
        contributions[expense["paid_by"]] = contributions.get(expense["paid_by"], 0.0) + float(expense["amount"])

    share = total / 2 if participants else 0.0
    net = {user_id: round(contributions.get(user_id, 0.0) - share, 2) for user_id in participants}
    user1_net = net.get(room["user1_id"], 0.0)
    user2_net = net.get(room["user2_id"], 0.0)

    settlement_text = "All expenses are settled up."
    if user1_net < 0 and user2_net > 0:
        settlement_text = f"{room['user1_name']} owes Rs {abs(user1_net):.2f} to {room['user2_name']}"
    elif user2_net < 0 and user1_net > 0:
        settlement_text = f"{room['user2_name']} owes Rs {abs(user2_net):.2f} to {room['user1_name']}"

    return {
        "total": round(total, 2),
        "share_per_person": round(share, 2),
        "contributions": [
            {
                "user_id": user_id,
                "name": participants[user_id],
                "paid": round(contributions.get(user_id, 0.0), 2),
                "net": net[user_id],
            }
            for user_id in participants
        ],
        "settlement_text": settlement_text,
        "is_settled": abs(user1_net) < 0.01 and abs(user2_net) < 0.01,
        "settle_up_amount": round(max(abs(user1_net), abs(user2_net)), 2),
    }


def _roommate_summary(cur, room, current_user_id):
    partner_id = _room_partner_id(room, current_user_id)
    cur.execute("SELECT name, email FROM users WHERE id=%s", (partner_id,))
    user_row = cur.fetchone()
    partner_profile = _fetch_profile(cur, partner_id)
    if not user_row or not partner_profile:
        return None
    summary = _shareable_profile(partner_profile, user_row[0], user_row[1])
    summary["user_id"] = partner_id
    return summary


def _room_view_model(cur, room, current_user_id):
    expenses = _room_expenses(cur, room["id"])
    messages = _room_messages(cur, room["id"])
    tasks = _room_tasks(cur, room["id"])
    private_notes = _private_notes_for_writer(cur, room["id"], current_user_id)
    statuses = _roommate_status_map(cur, [room["user1_id"], room["user2_id"]])
    partner = _roommate_summary(cur, room, current_user_id)
    return {
        "room": room,
        "expenses": expenses,
        "balance": _expense_balance_summary(room, expenses),
        "messages": messages,
        "tasks": tasks,
        "private_notes": private_notes,
        "statuses": statuses,
        "partner": partner,
    }


def _active_user_id():
    return getattr(g, "active_user_id", None) or session.get("user_id")


def _require_active_user():
    user_id = _active_user_id()
    if not user_id:
        return None, redirect(url_for("login"))
    return user_id, None


def _fetch_candidate_profiles(cur, user_id, current_city):
    cur.execute(
        """
        SELECT users.id, users.name, profiles.age, profiles.city, profiles.budget,
               profiles.sleep_time, profiles.cleanliness, COALESCE(profiles.profession, ''),
               COALESCE(profiles.work_mode, ''), COALESCE(profiles.smoking, ''),
               COALESCE(profiles.pets, ''), COALESCE(profiles.food_preference, ''),
               COALESCE(profiles.noise_tolerance, ''), COALESCE(profiles.move_in_month, ''),
               COALESCE(profiles.id_verified, 0)
        FROM users
        JOIN profiles ON users.id = profiles.user_id
        WHERE users.id != %s
          AND LOWER(TRIM(profiles.city)) = LOWER(TRIM(%s))
        """,
        (user_id, current_city),
    )
    return [
        {
            "partner_id": row[0],
            "name": row[1],
            "age": row[2],
            "city": normalize_city(row[3]),
            "budget": row[4],
            "sleep": row[5],
            "sleep_time": row[5],
            "cleanliness": row[6],
            "profession": row[7],
            "work_mode": row[8],
            "smoking": row[9],
            "pets": row[10],
            "food_preference": row[11],
            "noise_tolerance": row[12],
            "move_in_month": row[13],
            "verified": bool(row[14]),
        }
        for row in cur.fetchall()
    ]


def _ranked_matches_for_user(user_id, include_statuses=False, limit=None):
    conn = get_db()
    cur = conn.cursor()
    try:
        current_user = _fetch_profile(cur, user_id)
        if not current_user:
            return None, "", []
        cohort_ids = [int(value) for value in getattr(g, "demo_cohort_ids", []) if int(value) != int(user_id)]
        if cohort_ids:
            current_city = normalize_city(current_user["city"])
            candidates = _fetch_profiles_for_user_ids(cur, cohort_ids)
        else:
            current_city = normalize_city(current_user["city"])
            candidates = _fetch_candidate_profiles(cur, user_id, current_city)
        max_budget_diff = app.config.get("MATCH_MAX_BUDGET_REL_DIFF", 0.55)
        top_n = limit if limit is not None else app.config.get("MATCH_TOP_N", 50)
        match_rows = rank_matches(current_user, candidates, max_budget_diff, top_n)
        if include_statuses and match_rows:
            statuses = _connection_status_map(cur, user_id, [row["partner_id"] for row in match_rows])
            for row in match_rows:
                row["connection_status"] = statuses.get(row["partner_id"], "")
        return current_user, current_city, match_rows
    finally:
        cur.close()


def _fetch_profiles_for_user_ids(cur, user_ids):
    if not user_ids:
        return []
    placeholders = ", ".join(["%s"] * len(user_ids))
    cur.execute(
        f"""
        SELECT users.id, users.name, profiles.age, profiles.city, profiles.budget,
               profiles.sleep_time, profiles.cleanliness, COALESCE(profiles.profession, ''),
               COALESCE(profiles.work_mode, ''), COALESCE(profiles.smoking, ''),
               COALESCE(profiles.pets, ''), COALESCE(profiles.food_preference, ''),
               COALESCE(profiles.noise_tolerance, ''), COALESCE(profiles.move_in_month, ''),
               COALESCE(profiles.id_verified, 0)
        FROM users
        JOIN profiles ON users.id = profiles.user_id
        WHERE users.id IN ({placeholders})
        ORDER BY users.id ASC
        """,
        tuple(user_ids),
    )
    return [
        {
            "partner_id": row[0],
            "name": row[1],
            "age": row[2],
            "city": normalize_city(row[3]),
            "budget": row[4],
            "sleep": row[5],
            "sleep_time": row[5],
            "cleanliness": row[6],
            "profession": row[7],
            "work_mode": row[8],
            "smoking": row[9],
            "pets": row[10],
            "food_preference": row[11],
            "noise_tolerance": row[12],
            "move_in_month": row[13],
            "verified": bool(row[14]),
        }
        for row in cur.fetchall()
    ]


def _demo_run_key():
    return f"{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"


def _build_demo_user_specs(run_key):
    return (
        {
            "slot": "user_a",
            "key": "A",
            "name": "demo_user_a",
            "email": f"demo_a_{run_key}@test.com",
            "password": DEMO_PASSWORD,
            "profile": {
                "age": 25,
                "city": "Bengaluru",
                "budget": 18000,
                "sleep_time": "Night owl",
                "cleanliness": "Very Clean",
                "profession": "Software Engineer",
                "work_mode": "Remote",
                "smoking": "No",
                "pets": "Sometimes",
                "food_preference": "Vegetarian",
                "noise_tolerance": "Quiet",
                "move_in_month": "Next month",
                "govt_id_type": "Passport",
                "govt_id_number": f"DEMOA{run_key[-8:].upper()}",
                "id_verified": 1,
                "parent_name": "Anita Demo",
                "parent_phone": "+919900000101",
            },
        },
        {
            "slot": "user_b",
            "key": "B",
            "name": "demo_user_b",
            "email": f"demo_b_{run_key}@test.com",
            "password": DEMO_PASSWORD,
            "profile": {
                "age": 26,
                "city": "Bengaluru",
                "budget": 18500,
                "sleep_time": "Night owl",
                "cleanliness": "Very Clean",
                "profession": "Product Designer",
                "work_mode": "Hybrid",
                "smoking": "No",
                "pets": "Sometimes",
                "food_preference": "Vegetarian",
                "noise_tolerance": "Balanced",
                "move_in_month": "Next month",
                "govt_id_type": "Passport",
                "govt_id_number": f"DEMOB{run_key[-8:].upper()}",
                "id_verified": 1,
                "parent_name": "Bhavna Demo",
                "parent_phone": "+919900000102",
            },
        },
        {
            "slot": "user_c",
            "key": "C",
            "name": "demo_user_c",
            "email": f"demo_c_{run_key}@test.com",
            "password": DEMO_PASSWORD,
            "profile": {
                "age": 39,
                "city": "Mumbai",
                "budget": 42000,
                "sleep_time": "Early sleeper",
                "cleanliness": "Messy",
                "profession": "Restaurant Manager",
                "work_mode": "On-site",
                "smoking": "Yes",
                "pets": "No",
                "food_preference": "Non-vegetarian",
                "noise_tolerance": "Social",
                "move_in_month": "Immediately",
                "govt_id_type": "Passport",
                "govt_id_number": f"DEMOC{run_key[-8:].upper()}",
                "id_verified": 1,
                "parent_name": "Chitra Demo",
                "parent_phone": "+919900000103",
            },
        },
    )


def _insert_demo_user(cur, spec):
    password_hash = generate_password_hash(spec["password"])
    cur.execute(
        "INSERT INTO users (name, email, password) VALUES (%s, %s, %s)",
        (spec["name"], spec["email"], password_hash),
    )
    user_id = cur.lastrowid

    profile = spec["profile"]
    cur.execute(
        """
        INSERT INTO profiles (
            user_id, age, city, budget, sleep_time, cleanliness, profession,
            work_mode, smoking, pets, food_preference, noise_tolerance,
            move_in_month, govt_id_type, govt_id_number, id_verified,
            parent_name, parent_phone
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            user_id,
            profile["age"],
            profile["city"],
            profile["budget"],
            profile["sleep_time"],
            profile["cleanliness"],
            profile["profession"],
            profile["work_mode"],
            profile["smoking"],
            profile["pets"],
            profile["food_preference"],
            profile["noise_tolerance"],
            profile["move_in_month"],
            profile["govt_id_type"],
            profile["govt_id_number"],
            profile["id_verified"],
            profile["parent_name"],
            profile["parent_phone"],
        ),
    )
    return user_id


def _wait_for_demo_profiles(user_ids, timeout_seconds=5.0, poll_interval=0.2):
    if not user_ids:
        return False
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        conn = get_db()
        cur = conn.cursor()
        try:
            placeholders = ", ".join(["%s"] * len(user_ids))
            cur.execute(
                f"""
                SELECT COUNT(*)
                FROM users
                JOIN profiles ON profiles.user_id = users.id
                WHERE users.id IN ({placeholders})
                """,
                tuple(user_ids),
            )
            if (cur.fetchone() or [0])[0] == len(user_ids):
                return True
        finally:
            cur.close()
        time.sleep(poll_interval)
    return False


def _issue_demo_token(user_id, name, cohort_ids, run_key):
    token = uuid.uuid4().hex
    with _demo_token_lock:
        _demo_tokens[token] = {
            "user_id": int(user_id),
            "name": name,
            "cohort_ids": [int(value) for value in cohort_ids],
            "run_key": run_key,
            "issued_at": time.time(),
        }
    return token


def _create_demo_users():
    run_key = _demo_run_key()
    specs = _build_demo_user_specs(run_key)
    conn = get_db()
    cur = conn.cursor()
    try:
        created = []
        for spec in specs:
            user_id = _insert_demo_user(cur, spec)
            created.append(
                {
                    "slot": spec["slot"],
                    "key": spec["key"],
                    "id": user_id,
                    "name": spec["name"],
                    "email": spec["email"],
                }
            )
        conn.commit()
    except mysql.connector.Error:
        conn.rollback()
        raise
    finally:
        cur.close()
    return run_key, created


def _run_demo_matching_for_users(user_records):
    user_ids = [user["id"] for user in user_records]
    if not _wait_for_demo_profiles(user_ids):
        return None

    conn = get_db()
    cur = conn.cursor()
    try:
        profiles = {user["id"]: _fetch_profile(cur, user["id"]) for user in user_records}
        user_lookup = {user["id"]: user for user in user_records}
    finally:
        cur.close()

    similarities = []
    for idx, left in enumerate(user_records):
        for right in user_records[idx + 1:]:
            left_profile = profiles.get(left["id"])
            right_profile = profiles.get(right["id"])
            if not left_profile or not right_profile:
                continue
            similarities.append(
                {
                    "pair": f"{left['name']} <-> {right['name']}",
                    "user_ids": [left["id"], right["id"]],
                    "cosine_similarity": round(cosine_similarity_score(left_profile, right_profile), 4),
                }
            )

    suggestions = {}
    for user in user_records:
        current_profile = profiles.get(user["id"])
        if not current_profile:
            suggestions[str(user["id"])] = []
            continue
        candidate_ids = [record["id"] for record in user_records if record["id"] != user["id"]]
        conn = get_db()
        cur = conn.cursor()
        try:
            candidates = _fetch_profiles_for_user_ids(cur, candidate_ids)
        finally:
            cur.close()
        ranked = rank_matches(
            current_profile,
            candidates,
            app.config.get("MATCH_MAX_BUDGET_REL_DIFF", 0.55),
            len(candidate_ids),
        )
        suggestions[str(user["id"])] = [
            {"partner_id": row["partner_id"], "name": row["name"], "score": row["score"]}
            for row in ranked
        ]

    return {
        "users": user_records,
        "similarities": similarities,
        "suggestions": suggestions,
        "user_lookup": user_lookup,
    }


def _build_parent_message(sender_name, recipient_name, sender_profile, recipient_profile):
    return (
        f"{sender_name} has connected with {recipient_name} on NestLink. "
        f"{recipient_name} lives in {recipient_profile.get('city', 'their city')}, "
        f"has a monthly budget around Rs {recipient_profile.get('budget', 'N/A')}, "
        f"works as {recipient_profile.get('profession') or 'not specified'}, "
        f"and is marked as {'verified' if _is_profile_verified(recipient_profile) else 'not yet verified'}."
    )


def _notify_connection_parents(cur, connection_id, requester, recipient):
    notifications = (
        (
            requester,
            recipient,
            requester["profile"].get("parent_name", ""),
            requester["profile"].get("parent_phone", ""),
            _build_parent_message(
                requester["name"],
                recipient["name"],
                requester["profile"],
                recipient["profile"],
            ),
        ),
        (
            recipient,
            requester,
            recipient["profile"].get("parent_name", ""),
            recipient["profile"].get("parent_phone", ""),
            _build_parent_message(
                recipient["name"],
                requester["name"],
                recipient["profile"],
                requester["profile"],
            ),
        ),
    )

    cur.execute("DELETE FROM parent_notifications WHERE connection_id=%s", (connection_id,))
    for sender, receiver, parent_name, parent_phone, message in notifications:
        if not parent_phone:
            continue
        cur.execute(
            """
            INSERT INTO parent_notifications (
                connection_id, sender_user_id, recipient_user_id,
                parent_name, parent_phone, message
            ) VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (
                connection_id,
                sender["user_id"],
                receiver["user_id"],
                parent_name or "Parent/Guardian",
                parent_phone,
                message,
            ),
        )


def _load_connection_detail(cur, connection_id, current_user_id):
    cur.execute(
        """
        SELECT cr.id, cr.requester_id, cr.recipient_id, cr.status, cr.created_at, cr.responded_at,
               u1.name, u1.email, u2.name, u2.email
        FROM connection_requests cr
        JOIN users u1 ON u1.id = cr.requester_id
        JOIN users u2 ON u2.id = cr.recipient_id
        WHERE cr.id=%s AND (cr.requester_id=%s OR cr.recipient_id=%s)
        """,
        (connection_id, current_user_id, current_user_id),
    )
    row = cur.fetchone()
    if not row:
        return None

    requester_profile = _fetch_profile(cur, row[1])
    recipient_profile = _fetch_profile(cur, row[2])
    if not requester_profile or not recipient_profile:
        return None

    cur.execute(
        """
        SELECT sender_user_id, parent_name, parent_phone, message, created_at
        FROM parent_notifications
        WHERE connection_id=%s
        ORDER BY id ASC
        """,
        (connection_id,),
    )
    notifications = [
        {
            "sender_user_id": n[0],
            "parent_name": n[1],
            "parent_phone": n[2],
            "message": n[3],
            "created_at": _fmt_dt(n[4]),
        }
        for n in cur.fetchall()
    ]

    room_id = None
    if row[3] == "accepted":
        room_id = _ensure_room(cur, row[1], row[2])

    return {
        "id": row[0],
        "requester_id": row[1],
        "recipient_id": row[2],
        "status": row[3],
        "created_at": _fmt_dt(row[4]),
        "responded_at": _fmt_dt(row[5]) if row[5] else "",
        "requester": _shareable_profile(requester_profile, row[6], row[7]),
        "recipient": _shareable_profile(recipient_profile, row[8], row[9]),
        "notifications": notifications,
        "room_id": room_id,
    }


def _parse_profile_form():
    age = request.form.get("age", "").strip()
    city = normalize_city(request.form.get("city", ""))
    budget = request.form.get("budget", "").strip()
    sleep_time = request.form.get("sleep_time", "").strip()
    cleanliness = request.form.get("cleanliness", "").strip()
    profession = request.form.get("profession", "").strip()
    work_mode = request.form.get("work_mode", "").strip()
    smoking = request.form.get("smoking", "").strip()
    pets = request.form.get("pets", "").strip()
    food_preference = request.form.get("food_preference", "").strip()
    noise_tolerance = request.form.get("noise_tolerance", "").strip()
    move_in_month = request.form.get("move_in_month", "").strip()
    govt_id_type = request.form.get("govt_id_type", "").strip()
    govt_id_number = request.form.get("govt_id_number", "").strip().upper()
    parent_name = request.form.get("parent_name", "").strip()
    parent_phone = request.form.get("parent_phone", "").strip()

    allowed_sleep = {"Early sleeper", "Night owl"}
    allowed_clean = {"Messy", "Average", "Very Clean"}
    allowed_work = {"Student", "Remote", "Hybrid", "On-site"}
    allowed_binary = {"No", "Sometimes", "Yes"}
    allowed_food = {"Vegetarian", "Eggetarian", "Non-vegetarian"}
    allowed_noise = {"Quiet", "Balanced", "Social"}
    allowed_months = {"Immediately", "Within 2 weeks", "Next month", "Flexible"}
    allowed_id_types = {"Aadhaar", "PAN", "Passport", "Driving Licence", "Voter ID"}

    if not all([age, city, budget, sleep_time, cleanliness]):
        return None, "Please complete all fields."
    if sleep_time not in allowed_sleep:
        return None, "Invalid sleep schedule choice."
    if cleanliness not in allowed_clean:
        return None, "Invalid cleanliness choice."
    if work_mode and work_mode not in allowed_work:
        return None, "Invalid work mode."
    if smoking and smoking not in allowed_binary:
        return None, "Invalid smoking preference."
    if pets and pets not in allowed_binary:
        return None, "Invalid pets preference."
    if food_preference and food_preference not in allowed_food:
        return None, "Invalid food preference."
    if noise_tolerance and noise_tolerance not in allowed_noise:
        return None, "Invalid noise tolerance."
    if move_in_month and move_in_month not in allowed_months:
        return None, "Invalid move-in preference."
    if govt_id_type and govt_id_type not in allowed_id_types:
        return None, "Invalid government ID type."
    if bool(govt_id_type) != bool(govt_id_number):
        return None, "Please provide both government ID type and number."

    try:
        age_i = int(age)
        budget_i = int(budget)
    except ValueError:
        return None, "Age and budget must be numbers."

    if age_i < 13 or age_i > 120:
        return None, "Please enter a valid age."
    if budget_i < 0 or budget_i > 500000:
        return None, "Please enter a realistic monthly budget."
    if len(city) > 100:
        return None, "City name is too long."
    if len(profession) > 120:
        return None, "Profession is too long."
    if govt_id_number and (len(govt_id_number) < 6 or len(govt_id_number) > 40):
        return None, "Government ID number looks invalid."
    if len(parent_name) > 120:
        return None, "Parent name is too long."
    if not parent_name or not parent_phone:
        return None, "Parent name and parent phone are required."
    if not PHONE_RE.match(parent_phone):
        return None, "Please enter a valid parent phone number."

    return (
        age_i,
        city,
        budget_i,
        sleep_time,
        cleanliness,
        profession,
        work_mode,
        smoking,
        pets,
        food_preference,
        noise_tolerance,
        move_in_month,
        govt_id_type,
        govt_id_number,
        1 if govt_id_number else 0,
        parent_name,
        parent_phone,
    ), None


@app.route("/save_profile", methods=["POST"])
def save_profile():
    user_id, redirect_response = _require_active_user()
    if redirect_response:
        return redirect_response

    parsed, err = _parse_profile_form()
    if err:
        flash(err, "error")
        return redirect(url_for("profile_page"))

    (
        age,
        city,
        budget,
        sleep_time,
        cleanliness,
        profession,
        work_mode,
        smoking,
        pets,
        food_preference,
        noise_tolerance,
        move_in_month,
        govt_id_type,
        govt_id_number,
        id_verified,
        parent_name,
        parent_phone,
    ) = parsed

    conn = get_db()
    cur = conn.cursor()
    try:
        existing = _fetch_profile(cur, user_id)

        if existing:
            cur.execute(
                """
                UPDATE profiles
                SET age=%s, city=%s, budget=%s, sleep_time=%s, cleanliness=%s, profession=%s,
                    work_mode=%s, smoking=%s, pets=%s, food_preference=%s,
                    noise_tolerance=%s, move_in_month=%s, govt_id_type=%s,
                    govt_id_number=%s, id_verified=%s, parent_name=%s, parent_phone=%s
                WHERE user_id=%s
                """,
                (
                    age,
                    city,
                    budget,
                    sleep_time,
                    cleanliness,
                    profession,
                    work_mode,
                    smoking,
                    pets,
                    food_preference,
                    noise_tolerance,
                    move_in_month,
                    govt_id_type,
                    govt_id_number,
                    id_verified,
                    parent_name,
                    parent_phone,
                    user_id,
                ),
            )
        else:
            cur.execute(
                """
                INSERT INTO profiles (
                    user_id, age, city, budget, sleep_time, cleanliness, profession,
                    work_mode, smoking, pets, food_preference, noise_tolerance, move_in_month,
                    govt_id_type, govt_id_number, id_verified, parent_name, parent_phone
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    user_id,
                    age,
                    city,
                    budget,
                    sleep_time,
                    cleanliness,
                    profession,
                    work_mode,
                    smoking,
                    pets,
                    food_preference,
                    noise_tolerance,
                    move_in_month,
                    govt_id_type,
                    govt_id_number,
                    id_verified,
                    parent_name,
                    parent_phone,
                ),
            )
        conn.commit()
        flash("Profile saved.", "success")
    except mysql.connector.Error:
        conn.rollback()
        flash("Could not save profile. Please try again.", "error")
    finally:
        cur.close()

    return redirect(url_for("dashboard"))


@app.route("/feedback", methods=["GET", "POST"])
def feedback():
    user_id, redirect_response = _require_active_user()
    if redirect_response:
        return redirect_response

    if request.method == "POST":
        message = request.form.get("message", "").strip()
        if not message:
            flash("Please enter your feedback.", "error")
            return redirect(url_for("feedback"))
        if len(message) > 5000:
            flash("Feedback is too long.", "error")
            return redirect(url_for("feedback"))

        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute(
                "INSERT INTO feedback (user_id, message) VALUES (%s, %s)",
                (user_id, message),
            )
            conn.commit()
            flash("Thanks — your feedback was submitted.", "success")
        except mysql.connector.Error:
            conn.rollback()
            flash("Could not submit feedback. Please try again.", "error")
        finally:
            cur.close()

        return redirect(url_for("feedback"))

    return render_template("feedback.html")


@app.route("/account", methods=["GET", "POST"])
def account():
    uid, redirect_response = _require_active_user()
    if redirect_response:
        return redirect_response
    conn = get_db()

    if request.method == "POST":
        action = request.form.get("action", "")
        cur = conn.cursor()
        try:
            if action == "update_name":
                name = request.form.get("display_name", "").strip()
                if not name or len(name) > 120:
                    flash("Please enter a valid display name.", "error")
                else:
                    cur.execute(
                        "UPDATE users SET name=%s WHERE id=%s", (name, uid)
                    )
                    conn.commit()
                    session["user"] = name
                    flash("Display name updated.", "success")
            elif action == "change_password":
                current_pw = request.form.get("current_password", "")
                new_pw = request.form.get("new_password", "")
                confirm = request.form.get("confirm_password", "")
                cur.execute("SELECT password FROM users WHERE id=%s", (uid,))
                row = cur.fetchone()
                if not row:
                    flash("Could not verify account.", "error")
                    return redirect(url_for("account"))
                stored = row[0]
                if not (
                    check_password_hash(stored, current_pw) or stored == current_pw
                ):
                    flash("Current password is incorrect.", "error")
                    return redirect(url_for("account"))
                if len(new_pw) < 8:
                    flash("New password must be at least 8 characters.", "error")
                    return redirect(url_for("account"))
                if new_pw != confirm:
                    flash("New passwords do not match.", "error")
                    return redirect(url_for("account"))
                cur.execute(
                    "UPDATE users SET password=%s WHERE id=%s",
                    (generate_password_hash(new_pw), uid),
                )
                conn.commit()
                flash("Password updated.", "success")
            else:
                flash("Unknown action.", "error")
        except mysql.connector.Error:
            conn.rollback()
            flash("Could not save changes.", "error")
        finally:
            cur.close()
        return redirect(url_for("account"))

    cur = conn.cursor()
    try:
        cur.execute("SELECT name, email FROM users WHERE id=%s", (uid,))
        row = cur.fetchone()
    finally:
        cur.close()

    if not row:
        session.clear()
        return redirect(url_for("login"))

    return render_template(
        "account.html",
        user_name=row[0],
        user_email=row[1],
    )


def _connection_status_map(cur, user_id, partner_ids):
    if not partner_ids:
        return {}
    placeholders = ", ".join(["%s"] * len(partner_ids))
    params = [user_id, *partner_ids, user_id, *partner_ids]
    cur.execute(
        f"""
        SELECT requester_id, recipient_id, status
        FROM connection_requests
        WHERE (requester_id=%s AND recipient_id IN ({placeholders}))
           OR (recipient_id=%s AND requester_id IN ({placeholders}))
        """,
        tuple(params),
    )
    statuses = {}
    for requester_id, recipient_id, status in cur.fetchall():
        partner_id = recipient_id if requester_id == user_id else requester_id
        if status == "accepted":
            statuses[partner_id] = "connected"
        elif requester_id == user_id:
            statuses[partner_id] = "outgoing"
        else:
            statuses[partner_id] = "incoming"
    return statuses


@app.route("/connect/<int:partner_id>", methods=["POST"])
def send_connection_request(partner_id):
    user_id, redirect_response = _require_active_user()
    if redirect_response:
        return redirect_response
    if user_id == partner_id:
        flash("You cannot connect with yourself.", "error")
        return redirect(url_for("matches"))

    conn = get_db()
    cur = conn.cursor()
    try:
        my_profile = _fetch_profile(cur, user_id)
        their_profile = _fetch_profile(cur, partner_id)
        if not my_profile or not their_profile:
            flash("Both users need complete profiles before connecting.", "error")
            return redirect(url_for("matches"))
        if not my_profile.get("parent_phone"):
            flash("Add your parent contact details before sending a connection request.", "error")
            return redirect(url_for("profile_page"))
        if not _can_message_pair(cur, user_id, partner_id):
            flash("You can only connect with roommates in your city.", "error")
            return redirect(url_for("matches"))

        cur.execute(
            """
            SELECT id, requester_id, recipient_id, status
            FROM connection_requests
            WHERE (requester_id=%s AND recipient_id=%s)
               OR (requester_id=%s AND recipient_id=%s)
            LIMIT 1
            """,
            (user_id, partner_id, partner_id, user_id),
        )
        existing = cur.fetchone()
        if existing:
            status = existing[3]
            if status == "accepted":
                room_id = _ensure_room(cur, user_id, partner_id)
                conn.commit()
                flash("You are already connected. Opening your shared room dashboard.", "success")
                return redirect(url_for("room_dashboard", room_id=room_id))
            if existing[1] == user_id:
                flash("Connection request already sent.", "success")
                return redirect(url_for("connections"))
            cur.execute(
                """
                UPDATE connection_requests
                SET status='accepted', responded_at=NOW()
                WHERE id=%s
                """,
                (existing[0],),
            )
            cur.execute("SELECT name, email FROM users WHERE id=%s", (user_id,))
            me = cur.fetchone()
            cur.execute("SELECT name, email FROM users WHERE id=%s", (partner_id,))
            them = cur.fetchone()
            _notify_connection_parents(
                cur,
                existing[0],
                {"user_id": user_id, "name": me[0], "email": me[1], "profile": my_profile},
                {"user_id": partner_id, "name": them[0], "email": them[1], "profile": their_profile},
            )
            room_id = _ensure_room(cur, user_id, partner_id)
            conn.commit()
            flash("Connection accepted. Your shared room dashboard is ready.", "success")
            return redirect(url_for("room_dashboard", room_id=room_id))

        cur.execute(
            """
            INSERT INTO connection_requests (requester_id, recipient_id, status)
            VALUES (%s, %s, 'pending')
            """,
            (user_id, partner_id),
        )
        conn.commit()
        flash("Connection request sent.", "success")
    except mysql.connector.Error:
        conn.rollback()
        flash("Could not send connection request right now.", "error")
    finally:
        cur.close()

    return redirect(request.referrer or url_for("matches"))


@app.route("/connections")
def connections():
    user_id, redirect_response = _require_active_user()
    if redirect_response:
        return redirect_response
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT cr.id, cr.requester_id, cr.recipient_id, cr.status, cr.created_at, cr.responded_at,
                   u1.name, u2.name
            FROM connection_requests cr
            JOIN users u1 ON u1.id = cr.requester_id
            JOIN users u2 ON u2.id = cr.recipient_id
            WHERE cr.requester_id=%s OR cr.recipient_id=%s
            ORDER BY COALESCE(cr.responded_at, cr.created_at) DESC
            """,
            (user_id, user_id),
        )
        rows = cur.fetchall()
    finally:
        cur.close()

    pending_incoming = []
    pending_outgoing = []
    accepted = []
    for row in rows:
        item = {
            "id": row[0],
            "requester_id": row[1],
            "recipient_id": row[2],
            "status": row[3],
            "created_at": _fmt_dt(row[4]),
            "responded_at": _fmt_dt(row[5]) if row[5] else "",
            "requester_name": row[6],
            "recipient_name": row[7],
            "partner_name": row[7] if row[1] == user_id else row[6],
            "incoming": row[2] == user_id and row[3] == "pending",
        }
        if row[3] == "accepted":
            accepted.append(item)
        elif row[2] == user_id:
            pending_incoming.append(item)
        else:
            pending_outgoing.append(item)

    if accepted:
        conn = get_db()
        cur = conn.cursor()
        try:
            for item in accepted:
                item["room_id"] = _ensure_room(cur, item["requester_id"], item["recipient_id"])
            conn.commit()
        finally:
            cur.close()

    return render_template(
        "connections.html",
        pending_incoming=pending_incoming,
        pending_outgoing=pending_outgoing,
        accepted_connections=accepted,
    )


@app.route("/connections/<int:connection_id>/accept", methods=["POST"])
def accept_connection(connection_id):
    user_id, redirect_response = _require_active_user()
    if redirect_response:
        return redirect_response
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT requester_id, recipient_id, status
            FROM connection_requests
            WHERE id=%s
            """,
            (connection_id,),
        )
        row = cur.fetchone()
        if not row or row[1] != user_id:
            flash("Connection request not found.", "error")
            return redirect(url_for("connections"))
        if row[2] == "accepted":
            return redirect(url_for("connection_detail", connection_id=connection_id))

        requester_profile = _fetch_profile(cur, row[0])
        recipient_profile = _fetch_profile(cur, row[1])
        if not requester_profile or not recipient_profile:
            flash("Both users need complete profiles before connecting.", "error")
            return redirect(url_for("connections"))
        cur.execute("SELECT name, email FROM users WHERE id=%s", (row[0],))
        requester_user = cur.fetchone()
        cur.execute("SELECT name, email FROM users WHERE id=%s", (row[1],))
        recipient_user = cur.fetchone()
        cur.execute(
            """
            UPDATE connection_requests
            SET status='accepted', responded_at=NOW()
            WHERE id=%s
            """,
            (connection_id,),
        )
        _notify_connection_parents(
            cur,
            connection_id,
            {"user_id": row[0], "name": requester_user[0], "email": requester_user[1], "profile": requester_profile},
            {"user_id": row[1], "name": recipient_user[0], "email": recipient_user[1], "profile": recipient_profile},
        )
        room_id = _ensure_room(cur, row[0], row[1])
        conn.commit()
        flash("Connection accepted. Your shared room dashboard is ready.", "success")
    except mysql.connector.Error:
        conn.rollback()
        flash("Could not accept the connection right now.", "error")
        return redirect(url_for("connections"))
    finally:
        cur.close()

    return redirect(url_for("room_dashboard", room_id=room_id))


@app.route("/connections/<int:connection_id>")
def connection_detail(connection_id):
    user_id, redirect_response = _require_active_user()
    if redirect_response:
        return redirect_response
    conn = get_db()
    cur = conn.cursor()
    try:
        detail = _load_connection_detail(cur, connection_id, user_id)
        conn.commit()
    finally:
        cur.close()

    if not detail:
        flash("Connection not found.", "error")
        return redirect(url_for("connections"))
    return render_template("connection_detail.html", connection=detail, current_user_id=user_id)


@app.route("/messages")
def messages_inbox():
    uid, redirect_response = _require_active_user()
    if redirect_response:
        return redirect_response
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT DISTINCT
                CASE WHEN sender_id = %s THEN recipient_id ELSE sender_id END AS partner_id
            FROM chat_messages
            WHERE sender_id = %s OR recipient_id = %s
            """,
            (uid, uid, uid),
        )
        partner_ids = [r[0] for r in cur.fetchall()]
        conversations = []
        for pid in partner_ids:
            if not _can_message_pair(cur, uid, pid):
                continue
            cur.execute("SELECT name FROM users WHERE id=%s", (pid,))
            pr = cur.fetchone()
            if not pr:
                continue
            cur.execute(
                """
                SELECT body, created_at, sender_id
                FROM chat_messages
                WHERE (sender_id=%s AND recipient_id=%s)
                   OR (sender_id=%s AND recipient_id=%s)
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (uid, pid, pid, uid),
            )
            last = cur.fetchone()
            conversations.append(
                {
                    "partner_id": pid,
                    "partner_name": pr[0],
                    "last_body": last[0] if last else None,
                    "last_at": _fmt_dt(last[1]) if last else None,
                    "last_at_sort": last[1] if last else None,
                }
            )
        conversations.sort(
            key=lambda x: x["last_at_sort"] or "", reverse=True
        )
        for c in conversations:
            c.pop("last_at_sort", None)
    finally:
        cur.close()

    return render_template("messages_inbox.html", conversations=conversations)


@app.route("/messages/<int:partner_id>", methods=["GET", "POST"])
def chat_thread(partner_id):
    uid, redirect_response = _require_active_user()
    if redirect_response:
        return redirect_response
    conn = get_db()
    cur = conn.cursor()
    try:
        if not _can_message_pair(cur, uid, partner_id):
            flash("You can only message roommates in your city.", "error")
            return redirect(url_for("matches"))

        cur.execute("SELECT name FROM users WHERE id=%s", (partner_id,))
        pr = cur.fetchone()
        if not pr:
            flash("User not found.", "error")
            return redirect(url_for("messages_inbox"))

        partner_name = pr[0]

        if request.method == "POST":
            body = request.form.get("body", "").strip()
            if not body:
                flash("Message cannot be empty.", "error")
            elif len(body) > 2000:
                flash("Message is too long.", "error")
            else:
                cur.execute(
                    """
                    INSERT INTO chat_messages (sender_id, recipient_id, body)
                    VALUES (%s, %s, %s)
                    """,
                    (uid, partner_id, body),
                )
                conn.commit()
            return redirect(url_for("chat_thread", partner_id=partner_id))

        cur.execute(
            """
            SELECT body, created_at, sender_id
            FROM chat_messages
            WHERE (sender_id=%s AND recipient_id=%s)
               OR (sender_id=%s AND recipient_id=%s)
            ORDER BY created_at ASC
            """,
            (uid, partner_id, partner_id, uid),
        )
        rows = cur.fetchall()
    finally:
        cur.close()

    messages_out = [
        {
            "body": r[0],
            "created_at": _fmt_dt(r[1]),
            "mine": r[2] == uid,
        }
        for r in rows
    ]

    return render_template(
        "chat_thread.html",
        partner_id=partner_id,
        partner_name=partner_name,
        messages=messages_out,
    )


@app.route("/room/<int:room_id>")
def room_dashboard(room_id):
    user_id, redirect_response = _require_active_user()
    if redirect_response:
        return redirect_response

    conn = get_db()
    cur = conn.cursor()
    try:
        room = _require_room_access(cur, room_id, user_id)
        if not room:
            flash("You do not have access to that room.", "error")
            return redirect(url_for("connections"))
        view_model = _room_view_model(cur, room, user_id)
    finally:
        cur.close()

    return render_template(
        "room.html",
        room=view_model["room"],
        partner=view_model["partner"],
        expenses=view_model["expenses"],
        balance=view_model["balance"],
        room_messages=view_model["messages"],
        room_tasks=view_model["tasks"],
        private_notes=view_model["private_notes"],
        statuses=view_model["statuses"],
        current_user_id=user_id,
    )


@app.route("/room/<int:room_id>/add-expense", methods=["POST"])
def add_room_expense(room_id):
    user_id, redirect_response = _require_active_user()
    if redirect_response:
        return redirect_response

    title = request.form.get("title", "").strip()
    amount_raw = request.form.get("amount", "").strip()
    paid_by_raw = request.form.get("paid_by", "").strip()
    if not title or len(title) > 160:
        flash("Please enter a short expense title.", "error")
        return redirect(url_for("room_dashboard", room_id=room_id))

    try:
        amount = round(float(amount_raw), 2)
        paid_by = int(paid_by_raw)
    except ValueError:
        flash("Expense amount and payer must be valid.", "error")
        return redirect(url_for("room_dashboard", room_id=room_id))

    if amount <= 0:
        flash("Expense amount must be greater than zero.", "error")
        return redirect(url_for("room_dashboard", room_id=room_id))

    conn = get_db()
    cur = conn.cursor()
    try:
        room = _require_room_access(cur, room_id, user_id)
        if not room or paid_by not in (room["user1_id"], room["user2_id"]):
            flash("Invalid room expense request.", "error")
            return redirect(url_for("connections"))
        cur.execute(
            """
            INSERT INTO expenses (room_id, title, amount, paid_by)
            VALUES (%s, %s, %s, %s)
            """,
            (room_id, title, amount, paid_by),
        )
        conn.commit()
        flash("Expense added and split equally between both roommates.", "success")
    except mysql.connector.Error:
        conn.rollback()
        flash("Could not add the expense right now.", "error")
    finally:
        cur.close()

    return redirect(url_for("room_dashboard", room_id=room_id))


@app.route("/room/<int:room_id>/expenses")
def room_expenses(room_id):
    user_id, redirect_response = _require_active_user()
    if redirect_response:
        return redirect_response

    conn = get_db()
    cur = conn.cursor()
    try:
        room = _require_room_access(cur, room_id, user_id)
        if not room:
            return jsonify(error="forbidden"), 403
        expenses = _room_expenses(cur, room_id)
        balance = _expense_balance_summary(room, expenses)
    finally:
        cur.close()

    return jsonify(expenses=expenses, balance=balance)


@app.route("/room/<int:room_id>/send-message", methods=["POST"])
def send_room_message(room_id):
    user_id, redirect_response = _require_active_user()
    if redirect_response:
        return redirect_response

    message = request.form.get("message", "").strip()
    if not message or len(message) > 4000:
        flash("Message must be between 1 and 4000 characters.", "error")
        return redirect(url_for("room_dashboard", room_id=room_id))

    conn = get_db()
    cur = conn.cursor()
    try:
        room = _require_room_access(cur, room_id, user_id)
        if not room:
            flash("You do not have access to that room.", "error")
            return redirect(url_for("connections"))
        cur.execute(
            """
            INSERT INTO room_messages (room_id, sender_id, message)
            VALUES (%s, %s, %s)
            """,
            (room_id, user_id, message),
        )
        conn.commit()
    except mysql.connector.Error:
        conn.rollback()
        flash("Could not send the room message right now.", "error")
    finally:
        cur.close()

    return redirect(url_for("room_dashboard", room_id=room_id) + "#room-chat")


@app.route("/room/<int:room_id>/messages")
def room_messages(room_id):
    user_id, redirect_response = _require_active_user()
    if redirect_response:
        return redirect_response

    conn = get_db()
    cur = conn.cursor()
    try:
        room = _require_room_access(cur, room_id, user_id)
        if not room:
            return jsonify(error="forbidden"), 403
        messages = _room_messages(cur, room_id)
    finally:
        cur.close()

    return jsonify(messages=messages)


@app.route("/room/<int:room_id>/add-task", methods=["POST"])
def add_room_task(room_id):
    user_id, redirect_response = _require_active_user()
    if redirect_response:
        return redirect_response

    task = request.form.get("task", "").strip()
    assigned_to_raw = request.form.get("assigned_to", "").strip()
    if not task or len(task) > 255:
        flash("Task text is required and should stay short.", "error")
        return redirect(url_for("room_dashboard", room_id=room_id))

    try:
        assigned_to = int(assigned_to_raw)
    except ValueError:
        flash("Task assignee is invalid.", "error")
        return redirect(url_for("room_dashboard", room_id=room_id))

    conn = get_db()
    cur = conn.cursor()
    try:
        room = _require_room_access(cur, room_id, user_id)
        if not room or assigned_to not in (room["user1_id"], room["user2_id"]):
            flash("Invalid task assignment.", "error")
            return redirect(url_for("connections"))
        cur.execute(
            """
            INSERT INTO tasks (room_id, task, assigned_to, status)
            VALUES (%s, %s, %s, 'pending')
            """,
            (room_id, task, assigned_to),
        )
        conn.commit()
        flash("Task added.", "success")
    except mysql.connector.Error:
        conn.rollback()
        flash("Could not add the task right now.", "error")
    finally:
        cur.close()

    return redirect(url_for("room_dashboard", room_id=room_id) + "#room-tasks")


@app.route("/room/<int:room_id>/tasks/<int:task_id>/complete", methods=["POST"])
def complete_room_task(room_id, task_id):
    user_id, redirect_response = _require_active_user()
    if redirect_response:
        return redirect_response

    conn = get_db()
    cur = conn.cursor()
    try:
        room = _require_room_access(cur, room_id, user_id)
        if not room:
            flash("You do not have access to that room.", "error")
            return redirect(url_for("connections"))
        cur.execute(
            """
            UPDATE tasks
            SET status='completed'
            WHERE id=%s AND room_id=%s
            """,
            (task_id, room_id),
        )
        conn.commit()
        flash("Task marked as completed.", "success")
    except mysql.connector.Error:
        conn.rollback()
        flash("Could not update the task right now.", "error")
    finally:
        cur.close()

    return redirect(url_for("room_dashboard", room_id=room_id) + "#room-tasks")


@app.route("/room/<int:room_id>/status", methods=["POST"])
def update_room_status(room_id):
    user_id, redirect_response = _require_active_user()
    if redirect_response:
        return redirect_response

    status = request.form.get("status", "").strip()
    if status not in {"Available", "Sleeping", "Busy"}:
        flash("Choose a valid status.", "error")
        return redirect(url_for("room_dashboard", room_id=room_id))

    conn = get_db()
    cur = conn.cursor()
    try:
        room = _require_room_access(cur, room_id, user_id)
        if not room:
            flash("You do not have access to that room.", "error")
            return redirect(url_for("connections"))
        cur.execute(
            """
            INSERT INTO user_status (user_id, status)
            VALUES (%s, %s)
            ON DUPLICATE KEY UPDATE status=VALUES(status)
            """,
            (user_id, status),
        )
        conn.commit()
        flash("Status updated.", "success")
    except mysql.connector.Error:
        conn.rollback()
        flash("Could not update your status right now.", "error")
    finally:
        cur.close()

    return redirect(url_for("room_dashboard", room_id=room_id))


@app.route("/room/<int:room_id>/private-note", methods=["POST"])
def add_private_note(room_id):
    user_id, redirect_response = _require_active_user()
    if redirect_response:
        return redirect_response

    note = request.form.get("note", "").strip()
    target_user_raw = request.form.get("target_user_id", "").strip()
    if not note:
        flash("Private note cannot be empty.", "error")
        return redirect(url_for("room_dashboard", room_id=room_id))
    if len(note) > 10000:
        flash("Private note is too long.", "error")
        return redirect(url_for("room_dashboard", room_id=room_id))

    try:
        target_user_id = int(target_user_raw)
    except ValueError:
        flash("Private note target is invalid.", "error")
        return redirect(url_for("room_dashboard", room_id=room_id))

    conn = get_db()
    cur = conn.cursor()
    try:
        room = _require_room_access(cur, room_id, user_id)
        if not room:
            flash("You do not have access to that room.", "error")
            return redirect(url_for("connections"))
        if target_user_id not in (room["user1_id"], room["user2_id"]) or target_user_id == user_id:
            flash("Private note target must be your roommate.", "error")
            return redirect(url_for("room_dashboard", room_id=room_id))
        # These notes are intentionally write-only for the other roommate: only the writer can ever see them.
        cur.execute(
            """
            INSERT INTO private_notes (room_id, writer_id, target_user_id, note)
            VALUES (%s, %s, %s, %s)
            """,
            (room_id, user_id, target_user_id, note),
        )
        conn.commit()
        flash("Private note saved. Only you can see it.", "success")
    except mysql.connector.Error:
        conn.rollback()
        flash("Could not save your private note right now.", "error")
    finally:
        cur.close()

    return redirect(url_for("room_dashboard", room_id=room_id) + "#private-notes")


def _norm_budget(value):
    return min(max(float(value), 0.0), 50000.0) / 50000.0


def _norm_age(value):
    return min(max(float(value), 18.0), 80.0) / 80.0


def _parse_manual_text_query(text: str):
    out = {
        "keyword": "",
        "city": "",
        "cleanliness": "",
        "sleep_time": "",
        "work_mode": "",
        "smoking": "",
        "pets": "",
        "min_budget": None,
        "max_budget": None,
    }
    if not text:
        return out

    q = text.strip().lower()
    if any(w in q for w in ("very clean", "clean", "neat", "hygiene")):
        out["cleanliness"] = "Very Clean"
    elif "average" in q:
        out["cleanliness"] = "Average"
    elif "messy" in q:
        out["cleanliness"] = "Messy"

    if any(w in q for w in ("night owl", "late night")):
        out["sleep_time"] = "Night owl"
    elif any(w in q for w in ("early sleeper", "early sleep", "early")):
        out["sleep_time"] = "Early sleeper"
    if any(w in q for w in ("remote", "work from home", "wfh")):
        out["work_mode"] = "Remote"
    elif "hybrid" in q:
        out["work_mode"] = "Hybrid"
    elif any(w in q for w in ("office", "onsite", "on-site")):
        out["work_mode"] = "On-site"
    elif "student" in q:
        out["work_mode"] = "Student"
    if any(w in q for w in ("non smoker", "non-smoker", "no smoking")):
        out["smoking"] = "No"
    elif "smoker" in q or "smoking" in q:
        out["smoking"] = "Yes"
    if any(w in q for w in ("pet friendly", "pet", "pets")):
        out["pets"] = "Yes"

    budget_nums = re.findall(r"\b\d{4,6}\b", q)
    if budget_nums:
        n = int(budget_nums[0])
        if any(w in q for w in ("under", "max", "upto", "up to", "below", "less than", "rent")):
            out["max_budget"] = n
        elif any(w in q for w in ("above", "min", "at least", "more than")):
            out["min_budget"] = n
        else:
            out["max_budget"] = n

    # drop noisy tokens, keep potential profession/keyword text
    clean_text = re.sub(r"\b\d{4,6}\b", " ", q)
    stop_words = {
        "doctor", "clean", "very", "average", "messy", "rent", "budget", "under",
        "max", "upto", "up", "to", "below", "less", "than", "above", "min", "at",
        "least", "more", "night", "owl", "early", "sleeper", "should", "be", "and",
        "remote", "hybrid", "office", "onsite", "student", "smoker", "smoking",
        "pet", "pets", "friendly",
    }
    tokens = [t for t in re.split(r"[^a-z]+", clean_text) if t]
    keep = [t for t in tokens if t not in stop_words]
    if keep:
        out["keyword"] = " ".join(keep[:4])
    elif "doctor" in q:
        out["keyword"] = "doctor"
    return out


@app.route("/manual-search", methods=["GET"])
def manual_search():
    user_id, redirect_response = _require_active_user()
    if redirect_response:
        return redirect_response
    smart_query = request.args.get("q", "").strip()
    keyword = request.args.get("keyword", "").strip()
    city = normalize_city(request.args.get("city", ""))
    sleep_time = request.args.get("sleep_time", "").strip()
    cleanliness = request.args.get("cleanliness", "").strip()
    work_mode = request.args.get("work_mode", "").strip()
    smoking = request.args.get("smoking", "").strip()
    pets = request.args.get("pets", "").strip()
    min_budget_raw = request.args.get("min_budget", "").strip()
    max_budget_raw = request.args.get("max_budget", "").strip()
    same_city_only = request.args.get("same_city_only", "1").strip() == "1"

    parsed = _parse_manual_text_query(smart_query)
    if not keyword and parsed["keyword"]:
        keyword = parsed["keyword"]
    if not city and parsed["city"]:
        city = parsed["city"]
    if not sleep_time and parsed["sleep_time"]:
        sleep_time = parsed["sleep_time"]
    if not cleanliness and parsed["cleanliness"]:
        cleanliness = parsed["cleanliness"]
    if not work_mode and parsed["work_mode"]:
        work_mode = parsed["work_mode"]
    if not smoking and parsed["smoking"]:
        smoking = parsed["smoking"]
    if not pets and parsed["pets"]:
        pets = parsed["pets"]
    if not min_budget_raw and parsed["min_budget"] is not None:
        min_budget_raw = str(parsed["min_budget"])
    if not max_budget_raw and parsed["max_budget"] is not None:
        max_budget_raw = str(parsed["max_budget"])

    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("SELECT city FROM profiles WHERE user_id=%s", (user_id,))
        me = cur.fetchone()
        my_city = normalize_city(me[0]) if me and me[0] else ""
    finally:
        cur.close()

    if same_city_only and not city:
        city = my_city

    min_budget = None
    max_budget = None
    try:
        if min_budget_raw:
            min_budget = int(min_budget_raw)
        if max_budget_raw:
            max_budget = int(max_budget_raw)
    except ValueError:
        flash("Budget filters must be valid numbers.", "error")
        return redirect(url_for("manual_search"))

    where = ["users.id != %s"]
    params = [user_id]
    if city:
        where.append("LOWER(TRIM(profiles.city)) = LOWER(TRIM(%s))")
        params.append(city)
    if sleep_time:
        where.append("profiles.sleep_time = %s")
        params.append(sleep_time)
    if cleanliness:
        where.append("profiles.cleanliness = %s")
        params.append(cleanliness)
    if work_mode:
        where.append("profiles.work_mode = %s")
        params.append(work_mode)
    if smoking:
        where.append("profiles.smoking = %s")
        params.append(smoking)
    if pets:
        where.append("profiles.pets = %s")
        params.append(pets)
    if min_budget is not None:
        where.append("profiles.budget >= %s")
        params.append(min_budget)
    if max_budget is not None:
        where.append("profiles.budget <= %s")
        params.append(max_budget)
    if keyword:
        where.append(
            "(LOWER(users.name) LIKE %s OR LOWER(COALESCE(profiles.profession, '')) LIKE %s)"
        )
        like = f"%{keyword.lower()}%"
        params.extend([like, like])

    query = f"""
        SELECT users.id, users.name, profiles.age, profiles.city, profiles.budget,
               profiles.sleep_time, profiles.cleanliness, COALESCE(profiles.profession, ''),
               COALESCE(profiles.work_mode, ''), COALESCE(profiles.smoking, ''),
               COALESCE(profiles.pets, ''), COALESCE(profiles.id_verified, 0)
        FROM users
        JOIN profiles ON users.id = profiles.user_id
        WHERE {' AND '.join(where)}
        ORDER BY profiles.budget ASC, users.name ASC
        LIMIT 100
    """
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute(query, tuple(params))
        rows = cur.fetchall()
        statuses = _connection_status_map(cur, user_id, [r[0] for r in rows])
    finally:
        cur.close()

    results = [
        {
            "partner_id": r[0],
            "name": r[1],
            "age": r[2],
            "city": normalize_city(r[3]),
            "budget": r[4],
            "sleep": r[5],
            "cleanliness": r[6],
            "profession": r[7],
            "work_mode": r[8],
            "smoking": r[9],
            "pets": r[10],
            "verified": bool(r[11]),
            "connection_status": statuses.get(r[0], ""),
        }
        for r in rows
    ]

    return render_template(
        "manual_search.html",
        results=results,
        form_values={
            "q": smart_query,
            "keyword": keyword,
            "city": city,
            "sleep_time": sleep_time,
            "cleanliness": cleanliness,
            "work_mode": work_mode,
            "smoking": smoking,
            "pets": pets,
            "min_budget": min_budget_raw,
            "max_budget": max_budget_raw,
            "same_city_only": same_city_only,
        },
    )


@app.route("/matches")
def matches():
    user_id, redirect_response = _require_active_user()
    if redirect_response:
        return redirect_response

    current_user, current_city, match_rows = _ranked_matches_for_user(
        user_id,
        include_statuses=True,
    )

    if not current_user:
        flash("Complete your profile before viewing matches.", "error")
        return redirect(url_for("profile_page"))

    return render_template(
        "matches.html",
        matches=match_rows,
        match_city=current_city,
        budget_filter_note=f"Showing people in your city with budget within about {int(app.config.get('MATCH_MAX_BUDGET_REL_DIFF', 0.55) * 100)}% of yours (configurable).",
    )


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1")
