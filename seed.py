"""Load demo data (with generated sample photos).

    python seed.py --reset

Demo accounts (no password change needed):
    admin      / admin123    admin
    mreyes     / teacher123  teacher (has 6 students and 2 assistants)
    lgarcia    / teacher123  teacher
    jcruz      / assist123   assistant of mreyes
    2026-0001 … 2026-0008 / student123   students (2026-0008 is also an assistant of mreyes)
"""
import io
import json
import os
import random
import shutil
import sqlite3
import sys
from datetime import timedelta

from PIL import Image, ImageDraw, ImageFont
from werkzeug.security import generate_password_hash

import app as duty

if "--reset" in sys.argv:
    for p in (duty.DB_PATH,):
        if os.path.exists(p):
            os.remove(p)
    shutil.rmtree(duty.UPLOAD_DIR, ignore_errors=True)
    os.makedirs(duty.UPLOAD_DIR, exist_ok=True)
    duty.init_db()

db = sqlite3.connect(duty.DB_PATH)
db.row_factory = sqlite3.Row
if db.execute("SELECT 1 FROM users WHERE role = 'student'").fetchone():
    sys.exit("Database already has data. Use --reset to start over.")

random.seed(3)
stamp = duty.now_str()
db.execute("UPDATE users SET must_change_password = 0 WHERE login_id = 'admin'")


def add_user(login, ln, fn, role, pw, **extra):
    cols = ["login_id", "last_name", "first_name", "role", "password_hash", "must_change_password", "created_at"]
    vals = [login, ln, fn, role, generate_password_hash(pw), 0, stamp]
    for k, v in extra.items():
        cols.append(k)
        vals.append(v)
    return db.execute(f"INSERT INTO users ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals).lastrowid


mreyes = add_user("mreyes", "Reyes", "Marites", "teacher", "teacher123")
lgarcia = add_user("lgarcia", "Garcia", "Leonardo", "teacher", "teacher123")
jcruz = add_user("jcruz", "Cruz", "Jun", "assistant", "assist123")
names = [("Dela Cruz", "Juan"), ("Santos", "Maria"), ("Reyes", "Jose"), ("Bautista", "Ana"),
         ("Ocampo", "Mark"), ("Mendoza", "Kristine"), ("Villanueva", "Paolo"), ("Ramos", "Angelica")]
students = []
for i, (ln, fn) in enumerate(names, 1):
    students.append(add_user(f"2026-{i:04d}", ln, fn, "student", "student123", program=["BSIT", "BSEd"][i % 2],
                             section=f"{1 + i % 3}-A", teacher_id=mreyes if i <= 6 else lgarcia))
for uid in (jcruz, students[7]):
    db.execute("INSERT INTO assistants (teacher_id, user_id, added_at) VALUES (?,?,?)", (mreyes, uid, stamp))

AREAS = ["Hallway, 2nd floor", "Canteen", "Library", "Covered court", "Room 204", "Garden"]


class Upload:  # minimal stand-in for an uploaded file
    def __init__(self, data):
        self.data = data

    def read(self):
        return self.data


def fake_photo(label, area, dirty):
    w, h = 1200, 900
    img = Image.new("RGB", (w, h), (196, 186, 160) if dirty else (226, 232, 236))
    d = ImageDraw.Draw(img)
    rnd = random.Random(f"{area}{label}{random.random()}")
    for _ in range(140 if dirty else 6):  # litter vs clean floor
        x, y = rnd.randint(0, w), rnd.randint(200, h)
        r = rnd.randint(6, 26)
        d.ellipse([x, y, x + r, y + r // 2], fill=(rnd.randint(60, 160), rnd.randint(60, 120), rnd.randint(30, 90)))
    d.rectangle([0, 0, w, 180], fill=(150, 160, 170))
    try:
        f = ImageFont.load_default(size=64)
    except TypeError:
        f = ImageFont.load_default()
    d.text((40, 50), f"{label}  -  {area}", fill=(255, 255, 255), font=f)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def photos_for(student_row, slots, area):
    out = {}
    for s in slots:
        label = "BEFORE" if s.endswith("before") else "AFTER"
        out[s] = duty.save_photo(Upload(fake_photo(label, area, label == "BEFORE")), student_row)
    return out


today = duty.now().date()
plan = [
    # (student index, days ago, time in, time out, status, checked_by)
    (0, 3, "07:55", "17:02", "approved", jcruz), (0, 2, "08:00", "17:00", "approved", jcruz),
    (1, 2, "07:50", "17:05", "approved", None), (1, 1, "07:58", "17:01", "checked", jcruz),
    (2, 1, "08:00", "12:00", "checked", students[7]), (3, 1, "08:25", "17:00", "checked", jcruz),
    (4, 1, "07:45", "17:10", "submitted", None), (5, 1, "13:00", "17:00", "submitted", None),
    (2, 2, "07:59", "17:00", "returned", jcruz), (4, 2, "08:10", None, "incomplete", None),
    (6, 1, "07:55", "17:00", "submitted", None), (7, 1, "08:00", "17:00", "submitted", None),
]
for idx, ago, tin, tout, status, checker in plan:
    sid = students[idx]
    srow = db.execute("SELECT * FROM users WHERE id = ?", (sid,)).fetchone()
    day = (today - timedelta(days=ago)).isoformat()
    need = duty.required_slots(tin, tout) if tout else ["am_before", "am_after"]
    if status == "incomplete":
        need = ["am_before"]
    photos = photos_for(srow, need, random.choice(AREAS))
    computed = duty.compute_minutes(tin, tout) if tout else None
    row = {"student_id": sid, "day": day, "time_in": tin, "time_out": tout, "late_minutes": duty.late_minutes(tin),
           "photos": json.dumps(photos), "computed_minutes": computed, "status": status,
           "submitted_at": None if status == "incomplete" else f"{day} {tout or '17:00'}"}
    if checker:
        row.update(checked_by=checker, checked_at=f"{day} 19:30")
    if status == "approved":
        row.update(credited_minutes=computed, approved_by=mreyes, approved_at=f"{day} 20:00")
    if status == "returned":
        row.update(returned_by=checker, returned_at=f"{day} 19:00", remarks="The after photo is blurry. Please retake it.",
                   checked_by=None, checked_at=None)
    db.execute(f"INSERT INTO days ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))

db.commit()
db.close()
print("Demo data loaded. Open http://localhost:5001 — admin/admin123, mreyes/teacher123, jcruz/assist123, "
      "2026-0001/student123")
