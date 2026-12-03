-- Cleaning Duty Log - SQLite schema

CREATE TABLE IF NOT EXISTS users (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    login_id             TEXT NOT NULL UNIQUE,          -- student ID, or staff username
    last_name            TEXT NOT NULL,
    first_name           TEXT NOT NULL,
    role                 TEXT NOT NULL CHECK (role IN ('student', 'teacher', 'assistant', 'admin')),
    password_hash        TEXT NOT NULL,
    must_change_password INTEGER NOT NULL DEFAULT 1,
    program              TEXT,
    section              TEXT,
    teacher_id           INTEGER REFERENCES users(id),  -- students: assigned teacher
    active               INTEGER NOT NULL DEFAULT 1,
    created_at           TEXT NOT NULL
);

-- Who helps which teacher check documents (a student, another teacher, or an assistant account)
CREATE TABLE IF NOT EXISTS assistants (
    teacher_id INTEGER NOT NULL REFERENCES users(id),
    user_id    INTEGER NOT NULL REFERENCES users(id),
    added_at   TEXT NOT NULL,
    PRIMARY KEY (teacher_id, user_id)
);

-- One document per student per day
CREATE TABLE IF NOT EXISTS days (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id       INTEGER NOT NULL REFERENCES users(id),
    day              TEXT NOT NULL,             -- YYYY-MM-DD
    time_in          TEXT NOT NULL,             -- HH:MM (server time)
    time_out         TEXT,                      -- HH:MM (server time)
    late_minutes     INTEGER NOT NULL DEFAULT 0,
    photos           TEXT NOT NULL DEFAULT '{}',-- JSON: slot -> {file, sha, uploaded}
    computed_minutes INTEGER,                   -- from time in/out
    credited_minutes INTEGER,                   -- final, set by teacher on approval
    status           TEXT NOT NULL DEFAULT 'in_progress'
                     CHECK (status IN ('in_progress', 'submitted', 'checked', 'approved', 'returned', 'incomplete')),
    remarks          TEXT,
    submitted_at     TEXT,
    checked_by       INTEGER REFERENCES users(id),
    checked_at       TEXT,
    approved_by      INTEGER REFERENCES users(id),
    approved_at      TEXT,
    returned_by      INTEGER REFERENCES users(id),
    returned_at      TEXT,
    UNIQUE (student_id, day)
);

CREATE INDEX IF NOT EXISTS idx_days_status ON days(status);
CREATE INDEX IF NOT EXISTS idx_users_teacher ON users(teacher_id);
