"""End-to-end test on a throwaway database:  python test_smoke.py"""
import io
import os
import re
import shutil
import sqlite3
import tempfile
from datetime import date, timedelta

tmp = tempfile.mkdtemp()
os.environ["DUTY_DB"] = os.path.join(tmp, "t.db")
os.environ["DUTY_UPLOADS"] = os.path.join(tmp, "up")

import app as duty  # noqa: E402
import seed  # noqa: E402,F401  (loads demo data into the temp db)

from PIL import Image  # noqa: E402

duty.app.config["TESTING"] = True
TODAY = date.today().isoformat()
db = sqlite3.connect(os.environ["DUTY_DB"])
db.row_factory = sqlite3.Row
fails = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        fails.append(msg)


def at(hhmm, day=TODAY):
    duty.app.config["FAKE_NOW"] = f"{day} {hhmm}"


def login(user, pw):
    c = duty.app.test_client()
    tok = re.search(r'name="csrf_token" value="([^"]+)"', c.get("/login").get_data(as_text=True)).group(1)
    r = c.post("/login", data={"login_id": user, "password": pw, "csrf_token": tok})
    check(r.status_code == 302, f"login {user}")
    page = c.get("/change-password").get_data(as_text=True)
    c.tok = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    return c


def post(c, url, files=None, **data):
    data["csrf_token"] = c.tok
    if files:
        data.update(files)
        return c.post(url, data=data, content_type="multipart/form-data", follow_redirects=True)
    return c.post(url, data=data, follow_redirects=True)


def jpg(color=(200, 100, 50)):
    buf = io.BytesIO()
    Image.new("RGB", (800, 600), color).save(buf, "JPEG")
    return buf.getvalue()


def text(r):
    return r.get_data(as_text=True)


print("Hour rules")
cm = duty.compute_minutes
check(cm("08:00", "17:00") == 480, "8:00-5:00 = 8 h")
check(cm("07:30", "17:00") == 480, "early time in counts from 8:00")
check(cm("08:00", "12:00") == 240, "morning half day = 4 h")
check(cm("13:00", "17:00") == 240, "afternoon half day = 4 h")
check(cm("08:20", "17:00") == 460, "late 8:20 = 7 h 40 min")
check(cm("08:00", "12:30") == 240, "lunch not counted")
check(cm("08:00", "18:30") == 480, "capped at 8 h")
rs = duty.required_slots
check(rs("08:00", "17:00") == list(duty.SLOTS), "full day needs 4 photos")
check(rs("08:00", "12:00") == ["am_before", "am_after"], "morning needs 2")
check(rs("13:00", "17:00") == ["pm_before", "pm_after"], "afternoon needs 2")
check(duty.late_minutes("08:20") == 20 and duty.late_minutes("07:59") == 0, "late minutes")

print("Student full day (late)")
s = login("2026-0001", "student123")
at("06:30")
check("Time in opens at" in text(s.get("/today")), "time in locked before 7:00")
r = post(s, "/today", action="time_in")
check("Time in opens" in text(r), "time in refused before 7:00")
at("08:20")
r = post(s, "/today", action="time_in")
check("20 min late" in text(r), "time in at 8:20 marked late")
r = post(s, "/today", action="time_in")
check("already timed in" in text(r), "can't time in twice")
day_id = db.execute("SELECT d.id FROM days d JOIN users u ON u.id=d.student_id WHERE u.login_id='2026-0001'"
                    " AND d.day=?", (TODAY,)).fetchone()[0]
r = post(s, f"/days/{day_id}/photo/am_before", files={"photo": (io.BytesIO(jpg()), "a.jpg")})
check("Morning – Before photo saved" in text(r), "photo uploaded before time out (no photo needed at time in)")
r = post(s, f"/days/{day_id}/photo/am_after", files={"photo": (io.BytesIO(b"not an image"), "x.jpg")})
check("supported photo" in text(r), "non-image rejected")
at("10:00")
r = post(s, "/today", action="submit")
check("Time out first" in text(r), "can't submit before time out")
at("15:30")
r = post(s, "/today", action="time_out")
check("6 h 10 min" in text(r), "time out anytime (3:30 PM) -> 6 h 10 min (lunch deducted)")
r = post(s, "/today", action="submit")
check("Attach at least 2 photos" in text(r) and "you have 1" in text(r), "submit blocked with only 1 photo")
check("Add 1 more photo to submit" in text(s.get("/today")), "Today screen says 1 more photo needed")
post(s, f"/days/{day_id}/photo/pm_after", files={"photo": (io.BytesIO(jpg((7, 8, 9))), "p.jpg")})
r = post(s, "/today", action="submit")
check("Submitted!" in text(r), "full day submitted with just 2 photos (any slots)")
check(s.get(f"/photo/{day_id}/am_before").status_code == 200, "student sees own photo")

print("Student half day + incomplete")
s2 = login("2026-0002", "student123")
at("07:58")
post(s2, "/today", action="time_in")
at("12:00")
post(s2, "/today", action="time_out")
d2 = db.execute("SELECT d.id FROM days d JOIN users u ON u.id=d.student_id WHERE u.login_id='2026-0002'"
                " AND d.day=?", (TODAY,)).fetchone()[0]
for slot in ("am_before", "am_after"):
    post(s2, f"/days/{d2}/photo/{slot}", files={"photo": (io.BytesIO(jpg((9, 9, len(slot)))), "p.jpg")})
r = post(s2, "/today", action="submit")
check("Submitted!" in text(r), "half day submitted with only 2 photos")
s3 = login("2026-0003", "student123")
at("08:00")
post(s3, "/today", action="time_in")
tomorrow = (date.today() + timedelta(days=1)).isoformat()
at("08:00", tomorrow)
s3.get("/my")
st = db.execute("SELECT status FROM days d JOIN users u ON u.id=d.student_id WHERE u.login_id='2026-0003'"
                " AND d.day=?", (TODAY,)).fetchone()[0]
check(st == "incomplete", "unsubmitted document becomes Incomplete the next day")
at("17:30")

print("Assistant checks")
a = login("jcruz", "assist123")
r = a.get("/check")
check(r.status_code == 200 and "Dela Cruz" in text(r) and "Santos" in text(r), "assistant sees submitted docs")
check(a.get("/review").status_code == 403, "assistant can't open teacher approval page")
r = post(a, "/decide", action="return", day_id=str(d2), back="/check")
check("Write a reason" in text(r), "return needs a reason")
r = post(a, "/decide", action="check", day_id=str(day_id), back="/check")
check("1 document checked" in text(r), "assistant marks checked")
r = post(a, "/decide", action="approve", day_id=str(d2), back="/check")
check("0 documents approved" in text(r), "assistant can't approve")
other = db.execute("SELECT d.id FROM days d JOIN users u ON u.id=d.student_id WHERE u.teacher_id != "
                   "(SELECT id FROM users WHERE login_id='mreyes') LIMIT 1").fetchone()[0]
check(a.get(f"/days/{other}").status_code == 403, "assistant can't open other teacher's student docs")
sa = login("2026-0008", "student123")
check(sa.get("/check").status_code == 200, "student assistant has To check page")
own = db.execute("SELECT d.id FROM days d JOIN users u ON u.id=d.student_id WHERE u.login_id='2026-0008'").fetchone()[0]
r = post(sa, "/decide", action="check", day_id=str(own), back="/check")
check("0 documents checked" in text(r), "student assistant can't check own document")

print("Teacher approves")
t = login("mreyes", "teacher123")
r = t.get("/review?tab=checked")
check(r.status_code == 200 and "Decide hours" in text(r), "checked tab shows late doc needing a decision")
late_ids = [str(r_[0]) for r_ in db.execute("SELECT id FROM days WHERE status='checked'")]
r = post(t, "/decide", action="approve", day_id=late_ids, back="/review")
body = text(r)
check("skipped" in body, "bulk approve skips late documents")
r = post(t, "/decide", action="approve", day_id=str(day_id), hours="9", minutes="0", back="/review")
check("at most 8 hours" in text(r), "credited time capped at 8 h")
r = post(t, "/decide", action="approve", day_id=str(day_id), hours="7", minutes="0", remarks="Late 20 min", back="/review")
row = db.execute("SELECT status, credited_minutes, checked_by FROM days WHERE id=?", (day_id,)).fetchone()
check(row["status"] == "approved" and row["credited_minutes"] == 420, "teacher credits 7 h for late doc")
r = t.get(f"/days/{day_id}")
check("Jun Cruz" in text(r) and "Marites Reyes" in text(r), "document shows checker and approver")
r = post(t, "/decide", action="return", day_id=str(d2), remarks="Wrong area in photo", back="/review")
check("1 document returned" in text(r), "teacher returns a document")
check(t.get(f"/days/{other}").status_code == 403, "teacher can't see other teacher's students")

print("Student fixes returned doc")
r = s2.get(f"/days/{d2}")
check("Wrong area in photo" in text(r) and "Resubmit document" in text(r), "student sees reason and resubmit")
post(s2, f"/days/{d2}/photo/am_after", files={"photo": (io.BytesIO(jpg((50, 60, 70))), "n.jpg")})
r = post(s2, f"/days/{d2}/resubmit")
check("Submitted!" in text(r), "resubmitted")
check(s2.get(f"/days/{day_id}").status_code == 403, "student can't open another student's doc")

print("Teacher sees total hours")
r = t.get("/students")
body = text(r)
check(r.status_code == 200 and "Dela Cruz" in body and "Ramos" not in body, "My students lists only own students")
s1 = db.execute("SELECT id FROM users WHERE login_id='2026-0001'").fetchone()[0]
expected = db.execute("SELECT SUM(credited_minutes) FROM days WHERE student_id=? AND status='approved'", (s1,)).fetchone()[0]
h, m = divmod(expected, 60)
label = f"{h} h {m} min" if m else f"{h} h"
r = t.get(f"/students/{s1}")
check(r.status_code == 200 and label in text(r), f"student page shows total approved ({label})")
check(f"Total: {label}" in text(t.get("/review?tab=approved")), "review card shows running total")
check("Most hours" in text(t.get("/students?sort=most&q=Dela")), "sort and search work")
ramos = db.execute("SELECT id FROM users WHERE login_id='2026-0008'").fetchone()[0]
check(t.get(f"/students/{ramos}").status_code == 403, "teacher can't see other teacher's student totals")
check(a.get("/students").status_code == 403, "assistant can't open My students")
check(s.get("/students").status_code == 403, "student can't open My students")

print("Assistants page")
r = post(t, "/assistants", action="add", login_id="2026-0004")
check("can now check" in text(r), "add student as assistant")
r = post(t, "/assistants", action="create", login_id="newhelper", last_name="Lim", first_name="Ana")
check("Temporary password" in text(r), "create assistant account")
uid = db.execute("SELECT id FROM users WHERE login_id='2026-0004'").fetchone()[0]
r = post(t, "/assistants", action="remove", user_id=str(uid))
check("Assistant removed" in text(r), "remove assistant")

print("Admin")
ad = login("admin", "admin123")
for url in ["/review", "/review?tab=approved", "/review?tab=incomplete", "/admin/students", "/admin/import",
            "/admin/teachers", f"/days/{day_id}"]:
    check(ad.get(url).status_code == 200, f"GET {url}")
r = ad.get("/admin/export.xlsx")
check(r.status_code == 200 and r.data[:2] == b"PK", "Excel export")
csv_data = "student_id,last_name,first_name,program,section,teacher\n2026-0100,Lim,Grace,BSIT,1-A,lgarcia\n2026-0101,Tan,Rico,BSEd,1-B,nobody\n"
r = post(ad, "/admin/import", files={"file": (io.BytesIO(csv_data.encode()), "s.csv")})
check("<b>2</b> added" in text(r) and "nobody" in text(r), "CSV import with teacher column")
check(db.execute("SELECT teacher_id FROM users WHERE login_id='2026-0100'").fetchone()[0] is not None, "teacher assigned")
r = post(ad, "/admin/students/" + str(uid), action="assign", teacher_id="")
check("Teacher updated" in text(r), "admin changes teacher")
check(s.get("/admin/students").status_code == 403, "student blocked from admin")
check(s.post("/today", data={"action": "time_in"}).status_code == 400, "POST without CSRF rejected")

print()
print("ALL PASSED" if not fails else f"{len(fails)} FAILED: {fails}")
db.close()
shutil.rmtree(tmp, ignore_errors=True)
raise SystemExit(1 if fails else 0)
