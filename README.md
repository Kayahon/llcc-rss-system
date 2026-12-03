# Cleaning Duty Log

Students record their daily cleaning duty on their phone (time in, time out, before/after photos) and submit it.
An assistant checks it, and the teacher gives the final approval.

## Run it (Windows, easiest)

1. Install Python from https://www.python.org/downloads/ and **tick "Add python.exe to PATH"** during setup.
2. Unzip this folder, then **double-click `START.bat`**.
3. The browser opens at http://localhost:5001. Keep the black window open while using the system.

The first run installs the needed packages and loads demo data (accounts below).
To start with **no demo data** (real use), delete `duty.db` and run `python app.py` instead;
the only account is then `admin` / `admin123`, which must be changed on first login.

## Run it (manually)

```powershell
pip install flask openpyxl pillow
python seed.py --reset     # optional: demo data with sample photos
python app.py
```

Open **http://localhost:5001**. For phones on the same Wi-Fi, use the PC's IP instead,
e.g. `http://192.168.1.25:5001` (find it with `ipconfig`).

| Demo account | Password | Role |
|---|---|---|
| `2026-0001` … `2026-0008` | `student123` | Students (`2026-0008` is also an assistant of Ms. Reyes) |
| `jcruz` | `assist123` | Assistant of Ms. Reyes |
| `mreyes` | `teacher123` | Teacher (6 students) |
| `lgarcia` | `teacher123` | Teacher (2 students) |
| `admin` | `admin123` | Admin |

## How it works

**Student — Today screen**
1. **Time in** (works from 7:00 AM). Hours count from **8:00 AM**. After 8:00 AM, the day is marked **Late**.
2. Upload **before/after photos** anytime that day. A photo isn't needed to time in.
3. **Time out** anytime after time in, so half days are fine.
4. **Submit** (needs time out + the required photos) by **11:59 PM**, or the day becomes **Incomplete**.

**Hours**: from time in (no earlier than 8:00) to time out, minus the 12–1 PM lunch if the student was there through it, max 8 h.
Photos needed: morning pair if they worked in the morning, afternoon pair if they worked after 1 PM.

| In | Out | Time | Photos |
|---|---|---|---|
| 8:00 | 5:00 PM | 8 h | 4 |
| 8:00 | 12:00 | 4 h | 2 (morning) |
| 1:00 PM | 5:00 PM | 4 h, late | 2 (afternoon) |
| 8:20 | 5:00 PM | 7 h 40 min, late | 4 |

**Assistant** (*To check*): mark documents **Checked**, or **Return** them with a reason. They can't approve,
and a student assistant can't check their own document.

**Teacher** (*To approve*): approve Checked documents one tap each, or **Approve selected**.
**Late or incomplete documents** need the teacher to decide the credited time on the document page.
Teachers can also return documents, and add or remove assistants under *My assistants*.

**Admin**: import students by CSV (with a `teacher` username column), assign teachers, manage teacher accounts,
and download the **Excel report** (summary per student + every daily document).

**Built-in safeguards**: times come from the server (students can't edit them); photos are resized and stamped with
the student's name and upload time, and their location data is removed; the reviewer is warned when a photo was
reused from another day or the before and after photos are the same; passwords are hashed and must be changed on
first login.

## Files
| | |
|---|---|
| `app.py` | All logic; duty rules are constants at the top (7:00, 8:00, lunch, 8 h) |
| `schema.sql` | Tables |
| `templates/`, `static/` | Pages and styling |
| `seed.py`, `test_smoke.py` | Demo data; end-to-end test (`python test_smoke.py`) |
| `duty.db`, `uploads/` | Data and photos — **back up both** |

## Before real use
Run behind a production server (e.g. Waitress) with HTTPS, schedule backups of `duty.db` and `uploads/`,
and have the school's Data Protection Officer review the privacy notice.
