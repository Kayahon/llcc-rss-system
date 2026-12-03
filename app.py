"""Cleaning Duty Log.

Students tap Time in / Time out and upload before/after photos during the day, then submit.
An assistant checks the document, and the teacher gives final approval.

Run:  python app.py   (then open http://localhost:5001)
"""
import csv
import hashlib
import io
import json
import os
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import (Flask, abort, flash, g, redirect, render_template, request,
                   send_file, send_from_directory, session, url_for)
from markupsafe import Markup
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from PIL import Image, ImageDraw, ImageFont, ImageOps, UnidentifiedImageError
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DUTY_DB", os.path.join(BASE_DIR, "duty.db"))
UPLOAD_DIR = os.environ.get("DUTY_UPLOADS", os.path.join(BASE_DIR, "uploads"))
SECRET_FILE = os.path.join(BASE_DIR, ".secret_key")
SCHOOL_NAME = os.environ.get("DUTY_SCHOOL", "Lapu-Lapu City College")

# ---- Duty rules -------------------------------------------------------------------------
EARLIEST_TIME_IN = "07:00"      # time-in button works from this time
LATEST_TIME_IN = "17:00"        # ...until this time
DAY_START = "08:00"             # hours count from here; time in after this = late
LUNCH = ("12:00", "13:00")      # deducted only if the student was present through it
MAX_MINUTES = 8 * 60            # 1 day = 8 hours
SLOTS = {"am_before": "Morning – Before", "am_after": "Morning – After",
         "pm_before": "Afternoon – Before", "pm_after": "Afternoon – After"}
MIN_PHOTOS = 2                  # photos needed before a student can submit (any slots)
MAX_PHOTO_BYTES = 15 * 1024 * 1024
PH_TZ = timezone(timedelta(hours=8))

os.makedirs(UPLOAD_DIR, exist_ok=True)


def _secret_key():
    if os.environ.get("DUTY_SECRET_KEY"):
        return os.environ["DUTY_SECRET_KEY"]
    if not os.path.exists(SECRET_FILE):
        with open(SECRET_FILE, "w") as f:
            f.write(secrets.token_hex(32))
    with open(SECRET_FILE) as f:
        return f.read().strip()


app = Flask(__name__)
app.config["SECRET_KEY"] = _secret_key()
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=12)
app.config["FAKE_NOW"] = None  # tests can set "YYYY-MM-DD HH:MM"


# --------------------------------------------------------------------------- time helpers

def now():
    if app.config.get("FAKE_NOW"):
        return datetime.strptime(app.config["FAKE_NOW"], "%Y-%m-%d %H:%M")
    return datetime.now(PH_TZ).replace(tzinfo=None, second=0, microsecond=0)


def now_str():
    return now().strftime("%Y-%m-%d %H:%M")


def today():
    return now().strftime("%Y-%m-%d")


def tmin(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def late_minutes(time_in):
    return max(0, tmin(time_in) - tmin(DAY_START))


def compute_minutes(time_in, time_out):
    start, end = max(tmin(time_in), tmin(DAY_START)), tmin(time_out)
    if end <= start:
        return 0
    lunch = max(0, min(end, tmin(LUNCH[1])) - max(start, tmin(LUNCH[0])))
    return min(end - start - lunch, MAX_MINUTES)


def required_slots(time_in, time_out):
    """Which photos are needed: morning pair if they worked in the morning, afternoon pair if in the afternoon."""
    start, end = max(tmin(time_in), tmin(DAY_START)), tmin(time_out)
    need = []
    if start < tmin(LUNCH[0]):
        need += ["am_before", "am_after"]
    if end > tmin(LUNCH[1]):
        need += ["pm_before", "pm_after"]
    return need or ["am_before", "am_after"]


# --------------------------------------------------------------------------- db

def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    db = sqlite3.connect(DB_PATH)
    with open(os.path.join(BASE_DIR, "schema.sql")) as f:
        db.executescript(f.read())
    if not db.execute("SELECT 1 FROM users WHERE role = 'admin'").fetchone():
        db.execute("INSERT INTO users (login_id, last_name, first_name, role, password_hash, created_at)"
                   " VALUES ('admin', 'Administrator', 'System', 'admin', ?, ?)",
                   (generate_password_hash("admin123"), now_str()))
        print("Created default admin account: admin / admin123 (must be changed on first login)")
    db.commit()
    db.close()


DAY_SQL = """
SELECT d.*, s.login_id, s.last_name, s.first_name, s.program, s.section, s.teacher_id,
       t.first_name || ' ' || t.last_name AS teacher_name,
       c.first_name || ' ' || c.last_name AS checked_by_name,
       a.first_name || ' ' || a.last_name AS approved_by_name,
       r.first_name || ' ' || r.last_name AS returned_by_name
  FROM days d
  JOIN users s ON s.id = d.student_id
  LEFT JOIN users t ON t.id = s.teacher_id
  LEFT JOIN users c ON c.id = d.checked_by
  LEFT JOIN users a ON a.id = d.approved_by
  LEFT JOIN users r ON r.id = d.returned_by
"""


def get_day(day_id):
    row = get_db().execute(DAY_SQL + " WHERE d.id = ?", (day_id,)).fetchone()
    if row is None:
        abort(404)
    return row


# --------------------------------------------------------------------------- permissions

def assisted_teacher_ids(user):
    return [r[0] for r in get_db().execute("SELECT teacher_id FROM assistants WHERE user_id = ?", (user["id"],))]


def access_to(student_id):
    """'approve' (teacher/admin), 'check' (assistant), 'own' (the student) or None."""
    u = g.user
    if u["id"] == student_id:
        return "own"
    if u["role"] == "admin":
        return "approve"
    row = get_db().execute("SELECT teacher_id FROM users WHERE id = ?", (student_id,)).fetchone()
    if row is None or row["teacher_id"] is None:
        return None
    if u["role"] == "teacher" and row["teacher_id"] == u["id"]:
        return "approve"
    if row["teacher_id"] in assisted_teacher_ids(u):
        return "check"
    return None


# --------------------------------------------------------------------------- photos

def save_photo(file_storage, student):
    raw = file_storage.read()
    if not raw:
        raise ValueError("the file is empty")
    if len(raw) > MAX_PHOTO_BYTES:
        raise ValueError("the photo is larger than 15 MB")
    try:
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("RGB")
    except (UnidentifiedImageError, OSError):
        raise ValueError("this file isn't a supported photo (use JPG or PNG)")
    img.thumbnail((1600, 1600))
    stamp = f"{student['last_name']}, {student['first_name']}  |  {now().strftime('%b %d, %Y %I:%M %p')}"
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.load_default(size=max(14, img.width // 45))
    except TypeError:
        font = ImageFont.load_default()
    box = draw.textbbox((0, 0), stamp, font=font)
    h = box[3] - box[1] + 14
    draw.rectangle([0, img.height - h, img.width, img.height], fill=(0, 0, 0))
    draw.text((8, img.height - h + 4), stamp, fill=(255, 255, 255), font=font)
    name = secrets.token_hex(16) + ".jpg"
    img.save(os.path.join(UPLOAD_DIR, name), "JPEG", quality=80, optimize=True)  # re-encode drops EXIF/GPS
    return {"file": name, "sha": hashlib.sha256(raw).hexdigest(), "uploaded": now_str()}


def photo_flags(day):
    flags = []
    photos = json.loads(day["photos"] or "{}")
    seen = {}
    for slot, p in photos.items():
        if p["sha"] in seen:
            flags.append(f"{SLOTS[slot]} is the same photo as {SLOTS[seen[p['sha']]]}.")
        seen[p["sha"]] = slot
        other = get_db().execute("SELECT day FROM days WHERE id != ? AND photos LIKE ?",
                                 (day["id"], f'%"{p["sha"]}"%')).fetchone()
        if other:
            flags.append(f"{SLOTS[slot]} was already used on {other['day']}.")
    return flags


# --------------------------------------------------------------------------- request hooks

@app.before_request
def before():
    g.user = None
    uid = session.get("user_id")
    if uid:
        g.user = get_db().execute("SELECT * FROM users WHERE id = ? AND active = 1", (uid,)).fetchone()
        if g.user is None:
            session.clear()
    if request.method == "POST":
        token = session.get("csrf_token")
        if not token or token != request.form.get("csrf_token"):
            abort(400, "Your session expired. Go back, refresh the page and try again.")
    # documents not submitted by the end of their day become Incomplete
    db = get_db()
    if db.execute("UPDATE days SET status = 'incomplete' WHERE status = 'in_progress' AND day < ?",
                  (today(),)).rowcount:
        db.commit()


@app.context_processor
def inject():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_hex(16)
    u = g.get("user")
    tids = assisted_teacher_ids(u) if u else []
    counts = {"approve": 0, "check": 0}
    if u and not u["must_change_password"]:
        db = get_db()
        if u["role"] in ("teacher", "admin"):
            where, params = ("1=1", []) if u["role"] == "admin" else ("s.teacher_id = ?", [u["id"]])
            counts["approve"] = db.execute(
                f"SELECT COUNT(*) FROM days d JOIN users s ON s.id = d.student_id"
                f" WHERE {where} AND d.status IN ('checked', 'submitted')", params).fetchone()[0]
        if tids:
            counts["check"] = db.execute(
                f"SELECT COUNT(*) FROM days d JOIN users s ON s.id = d.student_id WHERE d.status = 'submitted'"
                f" AND s.teacher_id IN ({','.join('?' * len(tids))}) AND d.student_id != ?",
                tids + [u["id"]]).fetchone()[0]
    return {"csrf_token": session["csrf_token"], "current_user": u, "school_name": SCHOOL_NAME,
            "SLOTS": SLOTS, "is_assistant": bool(tids), "nav_counts": counts}


def icon(name, cls=""):
    return Markup(f'<svg class="icon {cls}" aria-hidden="true" focusable="false"><use href="#i-{name}"/></svg>')


app.jinja_env.globals["icon"] = icon


@app.template_filter("hm")
def fmt_hm(minutes):
    if minutes is None:
        return "—"
    h, m = divmod(int(minutes), 60)
    if h == 0:
        return f"{m} min" if m else "0 h"
    return f"{h} h {m} min" if m else f"{h} h"


@app.template_filter("t12")
def fmt_t12(v):
    return datetime.strptime(v, "%H:%M").strftime("%I:%M %p").lstrip("0") if v else "—"


@app.template_filter("longdate")
def fmt_longdate(v):
    return datetime.strptime(v, "%Y-%m-%d").strftime("%a, %b %d, %Y").replace(" 0", " ") if v else ""


@app.template_filter("dt")
def fmt_dt(v):
    return datetime.strptime(v, "%Y-%m-%d %H:%M").strftime("%b %d, %I:%M %p").replace(" 0", " ") if v else ""


@app.template_filter("fromjson")
def fromjson(v):
    return json.loads(v or "{}")


STATUS_LABELS = {"in_progress": "In progress", "submitted": "Submitted", "checked": "Checked",
                 "approved": "Approved", "returned": "Returned", "incomplete": "Incomplete"}
app.jinja_env.globals["STATUS_LABELS"] = STATUS_LABELS
app.jinja_env.globals["MIN_PHOTOS"] = MIN_PHOTOS


def login_required(*roles):
    def deco(view):
        @wraps(view)
        def wrapped(*a, **kw):
            if g.user is None:
                return redirect(url_for("login", next=request.full_path))
            if g.user["must_change_password"] and request.endpoint != "change_password":
                return redirect(url_for("change_password"))
            if roles and g.user["role"] not in roles:
                abort(403)
            return view(*a, **kw)
        return wrapped
    return deco


def safe_back(default):
    b = request.form.get("back") or request.args.get("back") or ""
    return b if b.startswith("/") and not b.startswith("//") else default


# --------------------------------------------------------------------------- auth

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        user = get_db().execute("SELECT * FROM users WHERE login_id = ? AND active = 1",
                                (request.form.get("login_id", "").strip(),)).fetchone()
        if user and check_password_hash(user["password_hash"], request.form.get("password", "")):
            session.clear()
            session.permanent = True
            session["user_id"] = user["id"]
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("home"))
        flash("Incorrect ID or password.", "error")
    return render_template("login.html")


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/change-password", methods=["GET", "POST"])
@login_required()
def change_password():
    if request.method == "POST":
        cur, new, conf = (request.form.get(k, "") for k in ("current", "new", "confirm"))
        if not check_password_hash(g.user["password_hash"], cur):
            flash("Current password is incorrect.", "error")
        elif len(new) < 8:
            flash("New password must be at least 8 characters.", "error")
        elif new != conf:
            flash("New passwords do not match.", "error")
        elif new in (cur, g.user["login_id"]):
            flash("Choose a password different from your ID and current password.", "error")
        else:
            db = get_db()
            db.execute("UPDATE users SET password_hash = ?, must_change_password = 0 WHERE id = ?",
                       (generate_password_hash(new), g.user["id"]))
            db.commit()
            flash("Password updated.", "success")
            return redirect(url_for("home"))
    return render_template("change_password.html")


@app.route("/")
@login_required()
def home():
    role = g.user["role"]
    if role == "student":
        return redirect(url_for("today_view"))
    if role in ("teacher", "admin"):
        return redirect(url_for("review"))
    return redirect(url_for("check"))


# --------------------------------------------------------------------------- student

@app.route("/today", methods=["GET", "POST"])
@login_required("student")
def today_view():
    db = get_db()
    day = db.execute("SELECT * FROM days WHERE student_id = ? AND day = ?", (g.user["id"], today())).fetchone()
    if request.method == "POST":
        action = request.form.get("action")
        t = now().strftime("%H:%M")
        if action == "time_in":
            if day:
                flash("You already timed in today.", "info")
            elif tmin(t) < tmin(EARLIEST_TIME_IN):
                flash(f"Time in opens at {fmt_t12(EARLIEST_TIME_IN)}.", "error")
            elif tmin(t) > tmin(LATEST_TIME_IN):
                flash(f"Time in closed at {fmt_t12(LATEST_TIME_IN)}.", "error")
            else:
                late = late_minutes(t)
                db.execute("INSERT INTO days (student_id, day, time_in, late_minutes) VALUES (?,?,?,?)",
                           (g.user["id"], today(), t, late))
                db.commit()
                flash(f"Timed in at {fmt_t12(t)}." + (f" You are {fmt_hm(late)} late." if late else ""),
                      "warning" if late else "success")
        elif action == "time_out":
            if not day or day["status"] != "in_progress":
                abort(400)
            if day["time_out"]:
                flash("You already timed out today.", "info")
            elif tmin(t) <= tmin(day["time_in"]):
                flash("Time out must be later than your time in.", "error")
            else:
                mins = compute_minutes(day["time_in"], t)
                db.execute("UPDATE days SET time_out = ?, computed_minutes = ? WHERE id = ?", (t, mins, day["id"]))
                db.commit()
                flash(f"Timed out at {fmt_t12(t)}. Time rendered: {fmt_hm(mins)}. "
                      f"Attach at least {MIN_PHOTOS} photos, then submit.", "success")
        elif action == "submit":
            return submit_day(day)
        return redirect(url_for("today_view"))
    return render_day_for_student(day)


def render_day_for_student(day):
    return render_template("today.html", day=day, need=[], now_t=now().strftime("%H:%M"), today_date=today(),
                           earliest=EARLIEST_TIME_IN, latest=LATEST_TIME_IN, start=DAY_START)


def editable_by_student(day):
    """Today's open document, or a returned one being fixed."""
    return day and day["student_id"] == g.user["id"] and (
        (day["status"] == "in_progress" and day["day"] == today()) or day["status"] == "returned")


def submit_day(day):
    if not editable_by_student(day):
        abort(400)
    if not day["time_out"]:
        flash("Time out first.", "error")
        return redirect(request.referrer or url_for("today_view"))
    have = len(json.loads(day["photos"]))
    if have < MIN_PHOTOS:
        flash(f"Attach at least {MIN_PHOTOS} photos before submitting (you have {have}).", "error")
        return redirect(request.referrer or url_for("today_view"))
    db = get_db()
    db.execute("UPDATE days SET status = 'submitted', submitted_at = ?, checked_by = NULL, checked_at = NULL"
               " WHERE id = ?", (now_str(), day["id"]))
    db.commit()
    flash("Submitted! Your document was sent for checking.", "success")
    return redirect(url_for("my_days"))


@app.route("/days/<int:day_id>/photo/<slot>", methods=["POST"])
@login_required("student")
def upload_photo(day_id, slot):
    db = get_db()
    day = db.execute("SELECT * FROM days WHERE id = ?", (day_id,)).fetchone()
    if slot not in SLOTS or not editable_by_student(day):
        abort(400 if day else 404)
    file = request.files.get("photo")
    back = url_for("today_view") if day["status"] == "in_progress" else url_for("view_day", day_id=day_id)
    if not file or not file.filename:
        flash("Choose a photo first.", "error")
        return redirect(back)
    try:
        meta = save_photo(file, g.user)
    except ValueError as e:
        flash(f"{SLOTS[slot]}: {e}.", "error")
        return redirect(back)
    photos = json.loads(day["photos"])
    photos[slot] = meta
    db.execute("UPDATE days SET photos = ? WHERE id = ?", (json.dumps(photos), day_id))
    db.commit()
    flash(f"{SLOTS[slot]} photo saved.", "success")
    return redirect(back)


@app.route("/days/<int:day_id>/resubmit", methods=["POST"])
@login_required("student")
def resubmit(day_id):
    day = get_db().execute("SELECT * FROM days WHERE id = ?", (day_id,)).fetchone()
    if not day or day["status"] != "returned":
        abort(400)
    return submit_day(day)


@app.route("/my")
@login_required("student")
def my_days():
    db = get_db()
    days = db.execute("SELECT * FROM days WHERE student_id = ? ORDER BY day DESC", (g.user["id"],)).fetchall()
    totals = db.execute(
        "SELECT COALESCE(SUM(CASE WHEN status='approved' THEN credited_minutes END), 0) AS approved,"
        "       COUNT(CASE WHEN status='approved' THEN 1 END) AS days,"
        "       COUNT(CASE WHEN status IN ('submitted','checked') THEN 1 END) AS waiting,"
        "       COUNT(CASE WHEN late_minutes > 0 THEN 1 END) AS lates"
        "  FROM days WHERE student_id = ?", (g.user["id"],)).fetchone()
    teacher = db.execute("SELECT first_name, last_name FROM users WHERE id = ?",
                         (g.user["teacher_id"],)).fetchone() if g.user["teacher_id"] else None
    return render_template("my_days.html", days=days, totals=totals, teacher=teacher)


# --------------------------------------------------------------------------- document view

@app.route("/days/<int:day_id>")
@login_required()
def view_day(day_id):
    day = get_day(day_id)
    access = access_to(day["student_id"])
    if access is None:
        abort(403)
    return render_template("document.html", day=day, access=access, need=[],
                           flags=photo_flags(day) if access != "own" else [],
                           student_can_fix=access == "own" and day["status"] == "returned",
                           back=safe_back(""))


@app.route("/photo/<int:day_id>/<slot>")
@login_required()
def photo(day_id, slot):
    day = get_db().execute("SELECT student_id, photos FROM days WHERE id = ?", (day_id,)).fetchone()
    if day is None or slot not in SLOTS:
        abort(404)
    if access_to(day["student_id"]) is None:
        abort(403)
    p = json.loads(day["photos"]).get(slot)
    if not p:
        abort(404)
    resp = send_from_directory(UPLOAD_DIR, p["file"], mimetype="image/jpeg")
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp


# --------------------------------------------------------------------------- assistant: check

@app.route("/check")
@login_required()
def check():
    tids = assisted_teacher_ids(g.user)
    if not tids:
        abort(403)
    marks = ",".join("?" * len(tids))
    days = get_db().execute(
        DAY_SQL + f" WHERE s.teacher_id IN ({marks}) AND d.status = 'submitted' AND d.student_id != ?"
        " ORDER BY d.day, s.last_name", tids + [g.user["id"]]).fetchall()
    return render_template("review.html", mode="check", days=days, tab="submitted", counts={},
                           flags={d["id"]: photo_flags(d) for d in days}, totals={})


# --------------------------------------------------------------------------- teacher: approve

def teacher_scope():
    if g.user["role"] == "admin":
        return "1=1", []
    return "s.teacher_id = ?", [g.user["id"]]


@app.route("/review")
@login_required("teacher", "admin")
def review():
    tab = request.args.get("tab", "checked")
    if tab not in ("checked", "submitted", "incomplete", "approved", "returned"):
        tab = "checked"
    where, params = teacher_scope()
    db = get_db()
    order = "d.day ASC" if tab in ("checked", "submitted", "incomplete") else "d.day DESC"
    days = db.execute(DAY_SQL + f" WHERE {where} AND d.status = ? ORDER BY {order}, s.last_name LIMIT 300",
                      params + [tab]).fetchall()
    counts = dict(db.execute(f"SELECT d.status, COUNT(*) FROM days d JOIN users s ON s.id = d.student_id"
                             f" WHERE {where} GROUP BY d.status", params).fetchall())
    flags = {d["id"]: photo_flags(d) for d in days} if tab in ("checked", "submitted") else {}
    return render_template("review.html", mode="approve", days=days, tab=tab, counts=counts, flags=flags,
                           totals=approved_totals(d["student_id"] for d in days))


@app.route("/decide", methods=["POST"])
@login_required()
def decide():
    db = get_db()
    action = request.form.get("action")
    remarks = request.form.get("remarks", "").strip()
    ids = [int(i) for i in request.form.getlist("day_id") if i.isdigit()]
    back = safe_back(url_for("home"))
    if not ids:
        flash("Select at least one document.", "error")
        return redirect(back)
    if action == "return" and not remarks:
        flash("Write a reason so the student knows what to fix.", "error")
        return redirect(back)
    done, skipped_late = 0, 0
    for day_id in ids:
        day = db.execute("SELECT * FROM days WHERE id = ?", (day_id,)).fetchone()
        if day is None:
            continue
        access = access_to(day["student_id"])
        stamp = now_str()
        if action == "check" and access in ("check", "approve") and day["status"] == "submitted":
            db.execute("UPDATE days SET status='checked', checked_by=?, checked_at=?, remarks=? WHERE id=?",
                       (g.user["id"], stamp, remarks or None, day_id))
            done += 1
        elif action == "return" and access in ("check", "approve") and \
                day["status"] in (("submitted",) if access == "check" else ("submitted", "checked", "incomplete")):
            db.execute("UPDATE days SET status='returned', returned_by=?, returned_at=?, remarks=? WHERE id=?",
                       (g.user["id"], stamp, remarks, day_id))
            done += 1
        elif action == "approve" and access == "approve" and day["status"] in ("submitted", "checked", "incomplete"):
            if len(ids) == 1 and request.form.get("hours") is not None:
                try:
                    mins = int(request.form.get("hours") or 0) * 60 + int(request.form.get("minutes") or 0)
                    if not 0 < mins <= MAX_MINUTES:
                        raise ValueError
                except ValueError:
                    flash("Credited time must be more than 0 and at most 8 hours.", "error")
                    return redirect(back)
            elif day["late_minutes"] or not day["time_out"]:
                skipped_late += 1  # teacher must decide hours individually
                continue
            else:
                mins = day["computed_minutes"]
            db.execute("UPDATE days SET status='approved', credited_minutes=?, approved_by=?, approved_at=?,"
                       " remarks=COALESCE(?, remarks) WHERE id=?", (mins, g.user["id"], stamp, remarks or None, day_id))
            done += 1
    db.commit()
    verb = {"check": "checked", "return": "returned to the student", "approve": "approved"}.get(action, "updated")
    flash(f"{done} document{'s' if done != 1 else ''} {verb}.", "success" if done else "error")
    if skipped_late:
        flash(f"{skipped_late} late or incomplete document{'s were' if skipped_late != 1 else ' was'} skipped — "
              "open each one to decide the hours.", "info")
    return redirect(back)


# --------------------------------------------------------------------------- teacher: assistants

@app.route("/assistants", methods=["GET", "POST"])
@login_required("teacher", "admin")
def assistants():
    db = get_db()
    if request.method == "POST":
        action = request.form.get("action")
        if action == "add":
            login_id = request.form.get("login_id", "").strip()
            u = db.execute("SELECT * FROM users WHERE login_id = ? AND active = 1", (login_id,)).fetchone()
            if u is None:
                flash(f"No active account with ID '{login_id}'. Use 'Create assistant account' below.", "error")
            elif u["id"] == g.user["id"] or u["role"] == "admin":
                flash("You can't add that account as an assistant.", "error")
            else:
                db.execute("INSERT OR IGNORE INTO assistants (teacher_id, user_id, added_at) VALUES (?,?,?)",
                           (g.user["id"], u["id"], now_str()))
                flash(f"{u['first_name']} {u['last_name']} can now check your students' documents.", "success")
        elif action == "create":
            f = request.form
            login_id = f.get("login_id", "").strip()
            if not login_id or not f.get("last_name", "").strip() or not f.get("first_name", "").strip():
                flash("Username and name are required.", "error")
            elif db.execute("SELECT 1 FROM users WHERE login_id = ?", (login_id,)).fetchone():
                flash("That username is already taken. If it's the right person, use 'Add' instead.", "error")
            else:
                temp = secrets.token_urlsafe(6)
                uid = db.execute("INSERT INTO users (login_id, last_name, first_name, role, password_hash, created_at)"
                                 " VALUES (?,?,?,'assistant',?,?)",
                                 (login_id, f["last_name"].strip(), f["first_name"].strip(),
                                  generate_password_hash(temp), now_str())).lastrowid
                db.execute("INSERT INTO assistants (teacher_id, user_id, added_at) VALUES (?,?,?)",
                           (g.user["id"], uid, now_str()))
                flash(f"Assistant account created. Username: {login_id} · Temporary password: {temp} "
                      "(shown once — give it to your assistant).", "success")
        elif action == "remove":
            db.execute("DELETE FROM assistants WHERE teacher_id = ? AND user_id = ?",
                       (g.user["id"], int(request.form.get("user_id", 0))))
            flash("Assistant removed.", "success")
        db.commit()
        return redirect(url_for("assistants"))
    rows = db.execute(
        "SELECT u.*, a.added_at, (SELECT COUNT(*) FROM days d WHERE d.checked_by = u.id) AS checked_count"
        "  FROM assistants a JOIN users u ON u.id = a.user_id WHERE a.teacher_id = ? ORDER BY u.last_name",
        (g.user["id"],)).fetchall()
    return render_template("assistants.html", rows=rows)


# --------------------------------------------------------------------------- teacher: student totals

TOTALS_SQL = """
SELECT s.id, s.login_id, s.last_name, s.first_name, s.program, s.section, s.active,
       t.first_name || ' ' || t.last_name AS teacher_name,
       COALESCE(SUM(CASE WHEN d.status='approved' THEN d.credited_minutes END), 0) AS approved,
       COUNT(CASE WHEN d.status='approved' THEN 1 END) AS days,
       COALESCE(SUM(CASE WHEN d.status IN ('submitted','checked') THEN d.computed_minutes END), 0) AS waiting,
       COUNT(CASE WHEN d.status IN ('submitted','checked') THEN 1 END) AS waiting_days,
       COUNT(CASE WHEN d.late_minutes > 0 THEN 1 END) AS lates,
       COUNT(CASE WHEN d.status='returned' THEN 1 END) AS returned,
       COUNT(CASE WHEN d.status='incomplete' THEN 1 END) AS incomplete,
       MAX(d.day) AS last_day
  FROM users s
  LEFT JOIN users t ON t.id = s.teacher_id
  LEFT JOIN days d ON d.student_id = s.id
 WHERE s.role = 'student' {where}
 GROUP BY s.id
"""


def approved_totals(student_ids):
    """{student_id: approved minutes} for showing running totals on review cards."""
    ids = list(set(student_ids))
    if not ids:
        return {}
    rows = get_db().execute(
        f"SELECT student_id, COALESCE(SUM(credited_minutes), 0) FROM days WHERE status = 'approved'"
        f" AND student_id IN ({','.join('?' * len(ids))}) GROUP BY student_id", ids).fetchall()
    return {r[0]: r[1] for r in rows}


@app.route("/students")
@login_required("teacher", "admin")
def my_students():
    where, params = ("", []) if g.user["role"] == "admin" else (" AND s.teacher_id = ?", [g.user["id"]])
    q = request.args.get("q", "").strip()
    if q:
        where += " AND (s.login_id LIKE ? OR s.last_name LIKE ? OR s.first_name LIKE ?)"
        params += [f"%{q}%"] * 3
    sort = request.args.get("sort", "name")
    order = {"name": "s.last_name, s.first_name", "most": "approved DESC, s.last_name",
             "least": "approved ASC, s.last_name"}.get(sort, "s.last_name, s.first_name")
    rows = get_db().execute(TOTALS_SQL.format(where=where + " AND s.active = 1") + f" ORDER BY {order}",
                            params).fetchall()
    total = {k: sum(r[k] for r in rows) for k in ("approved", "days", "waiting", "lates")}
    return render_template("students.html", rows=rows, total=total, q=q, sort=sort)


@app.route("/students/<int:sid>")
@login_required("teacher", "admin")
def student_detail(sid):
    if access_to(sid) != "approve":
        abort(403)
    db = get_db()
    s = db.execute(TOTALS_SQL.format(where=" AND s.id = ?"), (sid,)).fetchone()
    if s is None:
        abort(404)
    days = db.execute("SELECT * FROM days WHERE student_id = ? ORDER BY day DESC", (sid,)).fetchall()
    return render_template("student_detail.html", s=s, days=days)


# --------------------------------------------------------------------------- admin

def teachers_list():
    return get_db().execute("SELECT * FROM users WHERE role = 'teacher' ORDER BY last_name").fetchall()


@app.route("/admin/students")
@login_required("admin")
def admin_students():
    q = request.args.get("q", "").strip()
    teacher = request.args.get("teacher", "")
    where, params = "s.role = 'student'", []
    if q:
        where += " AND (s.login_id LIKE ? OR s.last_name LIKE ? OR s.first_name LIKE ?)"
        params += [f"%{q}%"] * 3
    if teacher == "none":
        where += " AND s.teacher_id IS NULL"
    elif teacher.isdigit():
        where += " AND s.teacher_id = ?"
        params.append(int(teacher))
    rows = get_db().execute(
        "SELECT s.*, t.first_name || ' ' || t.last_name AS teacher_name,"
        "       COALESCE(SUM(CASE WHEN d.status='approved' THEN d.credited_minutes END),0) AS approved,"
        "       COUNT(CASE WHEN d.status='approved' THEN 1 END) AS days,"
        "       COUNT(CASE WHEN d.late_minutes > 0 THEN 1 END) AS lates"
        "  FROM users s LEFT JOIN users t ON t.id = s.teacher_id LEFT JOIN days d ON d.student_id = s.id"
        f" WHERE {where} GROUP BY s.id ORDER BY s.last_name, s.first_name", params).fetchall()
    return render_template("admin_students.html", rows=rows, teachers=teachers_list(), args=request.args)


@app.route("/admin/students/<int:sid>", methods=["POST"])
@login_required("admin")
def admin_student_update(sid):
    db = get_db()
    s = db.execute("SELECT * FROM users WHERE id = ? AND role = 'student'", (sid,)).fetchone()
    if s is None:
        abort(404)
    action = request.form.get("action")
    if action == "assign":
        tid = request.form.get("teacher_id", "")
        db.execute("UPDATE users SET teacher_id = ? WHERE id = ?", (int(tid) if tid.isdigit() else None, sid))
        flash(f"Teacher updated for {s['first_name']} {s['last_name']}.", "success")
    elif action == "reset":
        db.execute("UPDATE users SET password_hash = ?, must_change_password = 1 WHERE id = ?",
                   (generate_password_hash(s["login_id"]), sid))
        flash(f"Password for {s['login_id']} reset to their student ID.", "success")
    elif action == "toggle":
        db.execute("UPDATE users SET active = 1 - active WHERE id = ?", (sid,))
        flash("Student " + ("deactivated." if s["active"] else "reactivated."), "success")
    db.commit()
    return redirect(safe_back(url_for("admin_students")))


@app.route("/admin/import", methods=["GET", "POST"])
@login_required("admin")
def admin_import():
    result = None
    if request.method == "POST":
        file = request.files.get("file")
        if not file or not file.filename.lower().endswith(".csv"):
            flash("Upload a .csv file.", "error")
            return redirect(url_for("admin_import"))
        reader = csv.DictReader(io.StringIO(file.read().decode("utf-8-sig", errors="replace")))
        headers = {(h or "").strip().lower() for h in (reader.fieldnames or [])}
        if not {"student_id", "last_name", "first_name"} <= headers:
            flash("CSV needs columns: student_id, last_name, first_name (optional: program, section, teacher).", "error")
            return redirect(url_for("admin_import"))
        db = get_db()
        teachers = {r["login_id"].lower(): r["id"] for r in teachers_list()}
        added = updated = 0
        problems = []
        for i, raw in enumerate(reader, start=2):
            row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items()}
            sid, ln, fn = row.get("student_id"), row.get("last_name"), row.get("first_name")
            if not (sid and ln and fn):
                problems.append(f"Row {i}: missing student_id, last_name or first_name.")
                continue
            tid = None
            if row.get("teacher"):
                tid = teachers.get(row["teacher"].lower())
                if tid is None:
                    problems.append(f"Row {i}: teacher '{row['teacher']}' not found; left unassigned.")
            existing = db.execute("SELECT id, role FROM users WHERE login_id = ?", (sid,)).fetchone()
            if existing and existing["role"] != "student":
                problems.append(f"Row {i}: {sid} is a staff username; skipped.")
                continue
            if existing:
                db.execute("UPDATE users SET last_name=?, first_name=?, program=COALESCE(?,program),"
                           " section=COALESCE(?,section), teacher_id=COALESCE(?,teacher_id), active=1 WHERE id=?",
                           (ln, fn, row.get("program") or None, row.get("section") or None, tid, existing["id"]))
                updated += 1
            else:
                db.execute("INSERT INTO users (login_id, last_name, first_name, role, password_hash, program,"
                           " section, teacher_id, created_at) VALUES (?,?,?,'student',?,?,?,?,?)",
                           (sid, ln, fn, generate_password_hash(sid), row.get("program") or None,
                            row.get("section") or None, tid, now_str()))
                added += 1
        db.commit()
        result = {"added": added, "updated": updated, "problems": problems}
    return render_template("admin_import.html", result=result)


@app.route("/admin/import/template.csv")
@login_required("admin")
def admin_import_template():
    data = ("student_id,last_name,first_name,program,section,teacher\n"
            "2026-00123,Dela Cruz,Juan,BSIT,1-A,mreyes\n2026-00124,Santos,Maria,BSEd,1-B,mreyes\n")
    return send_file(io.BytesIO(data.encode()), mimetype="text/csv", as_attachment=True,
                     download_name="student_import_template.csv")


@app.route("/admin/teachers", methods=["GET", "POST"])
@login_required("admin")
def admin_teachers():
    db = get_db()
    if request.method == "POST":
        f = request.form
        action = f.get("action")
        if action == "create":
            login_id = f.get("login_id", "").strip()
            role = f.get("role") if f.get("role") in ("teacher", "admin") else "teacher"
            if not login_id or not f.get("last_name", "").strip() or not f.get("first_name", "").strip():
                flash("Username and name are required.", "error")
            elif db.execute("SELECT 1 FROM users WHERE login_id = ?", (login_id,)).fetchone():
                flash("That username is already taken.", "error")
            else:
                temp = secrets.token_urlsafe(6)
                db.execute("INSERT INTO users (login_id, last_name, first_name, role, password_hash, created_at)"
                           " VALUES (?,?,?,?,?,?)", (login_id, f["last_name"].strip(), f["first_name"].strip(),
                                                    role, generate_password_hash(temp), now_str()))
                flash(f"Account created. Temporary password for {login_id}: {temp} (shown once).", "success")
        elif action in ("reset", "toggle"):
            uid = int(f.get("user_id", 0))
            u = db.execute("SELECT * FROM users WHERE id = ? AND role != 'student'", (uid,)).fetchone()
            if u is None:
                abort(404)
            if action == "reset":
                temp = secrets.token_urlsafe(6)
                db.execute("UPDATE users SET password_hash = ?, must_change_password = 1 WHERE id = ?",
                           (generate_password_hash(temp), uid))
                flash(f"New temporary password for {u['login_id']}: {temp} (shown once).", "success")
            elif uid != g.user["id"]:
                db.execute("UPDATE users SET active = 1 - active WHERE id = ?", (uid,))
        db.commit()
        return redirect(url_for("admin_teachers"))
    staff = db.execute(
        "SELECT u.*,"
        " (SELECT COUNT(*) FROM users s WHERE s.teacher_id = u.id AND s.active = 1) AS students,"
        " (SELECT COUNT(*) FROM assistants a WHERE a.teacher_id = u.id) AS assistants,"
        " (SELECT COUNT(*) FROM days d JOIN users s ON s.id = d.student_id"
        "   WHERE s.teacher_id = u.id AND d.status IN ('submitted','checked')) AS waiting"
        " FROM users u WHERE u.role IN ('teacher','admin') ORDER BY u.role DESC, u.last_name").fetchall()
    return render_template("admin_teachers.html", staff=staff)


@app.route("/admin/export.xlsx")
@login_required("admin")
def export_xlsx():
    db = get_db()
    wb = Workbook()
    hf, hfill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F4E79")

    def sheet(ws, headers, rows, widths):
        ws.append(headers)
        for c in ws[1]:
            c.font, c.fill = hf, hfill
        for r in rows:
            ws.append(list(r))
        for i, w in enumerate(widths, 1):
            ws.column_dimensions[ws.cell(1, i).column_letter].width = w
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions

    ws = wb.active
    ws.title = "Summary"
    sheet(ws, ["Student ID", "Last name", "First name", "Program", "Section", "Teacher",
               "Approved days", "Approved hours", "Times late", "Waiting", "Returned", "Incomplete"],
          db.execute("SELECT s.login_id, s.last_name, s.first_name, s.program, s.section,"
                     " t.last_name || ', ' || t.first_name,"
                     " COUNT(CASE WHEN d.status='approved' THEN 1 END),"
                     " ROUND(COALESCE(SUM(CASE WHEN d.status='approved' THEN d.credited_minutes END),0)/60.0, 2),"
                     " COUNT(CASE WHEN d.late_minutes > 0 THEN 1 END),"
                     " COUNT(CASE WHEN d.status IN ('submitted','checked') THEN 1 END),"
                     " COUNT(CASE WHEN d.status='returned' THEN 1 END),"
                     " COUNT(CASE WHEN d.status='incomplete' THEN 1 END)"
                     " FROM users s LEFT JOIN users t ON t.id = s.teacher_id LEFT JOIN days d ON d.student_id = s.id"
                     " WHERE s.role='student' AND s.active=1 GROUP BY s.id ORDER BY s.last_name").fetchall(),
          [14, 16, 16, 10, 10, 20, 13, 14, 10, 9, 10, 11])
    sheet(wb.create_sheet("Daily documents"),
          ["Date", "Student ID", "Last name", "First name", "Time in", "Time out", "Minutes late",
           "Computed hours", "Credited hours", "Status", "Checked by", "Approved by", "Remarks"],
          db.execute("SELECT d.day, s.login_id, s.last_name, s.first_name, d.time_in, d.time_out, d.late_minutes,"
                     " ROUND(d.computed_minutes/60.0, 2), ROUND(d.credited_minutes/60.0, 2), d.status,"
                     " c.login_id, a.login_id, d.remarks"
                     " FROM days d JOIN users s ON s.id = d.student_id"
                     " LEFT JOIN users c ON c.id = d.checked_by LEFT JOIN users a ON a.id = d.approved_by"
                     " ORDER BY d.day, s.last_name").fetchall(),
          [11, 14, 16, 16, 8, 8, 12, 14, 14, 11, 12, 12, 30])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f"cleaning_duty_{now().strftime('%Y%m%d')}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# --------------------------------------------------------------------------- errors

@app.errorhandler(403)
def forbidden(_e):
    return render_template("error.html", message="You don't have access to this page."), 403


@app.errorhandler(404)
def not_found(_e):
    return render_template("error.html", message="Page not found."), 404


@app.errorhandler(400)
def bad_request(e):
    return render_template("error.html", message=e.description or "That action isn't allowed right now."), 400


@app.errorhandler(413)
def too_large(_e):
    return render_template("error.html", message="That photo is too large. Try a smaller one."), 413


init_db()

if __name__ == "__main__":
    app.run(host=os.environ.get("DUTY_HOST", "0.0.0.0"), port=int(os.environ.get("DUTY_PORT", 5001)),
            debug=os.environ.get("DUTY_DEBUG") == "1")
