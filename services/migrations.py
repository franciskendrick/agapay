# Database bootstrap and versioned, idempotent migrations.
#
# The schema version is stored in SQLite's PRAGMA user_version.
# Version 0 = the original schema.sql tables; each migration below
# only ADDS structure, so existing students, tutors, subjects and
# schedules are never touched.

import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "database" / "tugma.db"
SCHEMA_PATH = ROOT / "database" / "schema.sql"
SEED_PATH = ROOT / "database" / "seed.sql"

MIGRATION_1_USERS = """
BEGIN;
CREATE TABLE IF NOT EXISTS users (
    user_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    email         TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL
                  CHECK (role IN ('student', 'tutor', 'admin')),
    student_id    INTEGER UNIQUE
                  REFERENCES students(student_id)
                  ON DELETE CASCADE ON UPDATE CASCADE,
    tutor_id      INTEGER UNIQUE
                  REFERENCES tutors(tutor_id)
                  ON DELETE CASCADE ON UPDATE CASCADE,
    display_name  TEXT,
    is_active     INTEGER NOT NULL DEFAULT 1
                  CHECK (is_active IN (0, 1)),
    created_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,

    -- An account must point at exactly the profile its role needs.
    CHECK (
        (role = 'student' AND student_id IS NOT NULL AND tutor_id IS NULL)
        OR (role = 'tutor' AND tutor_id IS NOT NULL AND student_id IS NULL)
        OR (role = 'admin' AND student_id IS NULL AND tutor_id IS NULL
            AND display_name IS NOT NULL)
    )
);
PRAGMA user_version = 1;
COMMIT;
"""

# Migration 2: one account may hold a student profile, a tutor profile, or
# both. SQLite cannot alter a CHECK, so the table is rebuilt (nothing else
# references users). Old 'student'/'tutor' accounts become 'member'.
MIGRATION_2_DUAL_ROLE = """
BEGIN;
CREATE TABLE users_new (
    user_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    email         TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL CHECK (role IN ('member', 'admin')),
    student_id    INTEGER UNIQUE
                  REFERENCES students(student_id)
                  ON DELETE CASCADE ON UPDATE CASCADE,
    tutor_id      INTEGER UNIQUE
                  REFERENCES tutors(tutor_id)
                  ON DELETE CASCADE ON UPDATE CASCADE,
    display_name  TEXT,
    is_active     INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (
        (role = 'member' AND (student_id IS NOT NULL OR tutor_id IS NOT NULL))
        OR (role = 'admin' AND student_id IS NULL AND tutor_id IS NULL
            AND display_name IS NOT NULL)
    )
);
INSERT INTO users_new
    (user_id, email, password_hash, role, student_id, tutor_id,
     display_name, is_active, created_at)
SELECT user_id, email, password_hash,
       CASE WHEN role = 'admin' THEN 'admin' ELSE 'member' END,
       student_id, tutor_id, display_name, is_active, created_at
FROM users;
DROP TABLE users;
ALTER TABLE users_new RENAME TO users;
PRAGMA user_version = 2;
COMMIT;
"""

# Migration 3: tutoring sessions (request -> confirm) and a "stuck on" note.
MIGRATION_3_SESSIONS = """
BEGIN;
ALTER TABLE student_subjects ADD COLUMN note TEXT;
CREATE TABLE sessions (
    session_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id   INTEGER NOT NULL
                 REFERENCES students(student_id)
                 ON DELETE CASCADE ON UPDATE CASCADE,
    tutor_id     INTEGER NOT NULL
                 REFERENCES tutors(tutor_id)
                 ON DELETE CASCADE ON UPDATE CASCADE,
    subject_id   INTEGER NOT NULL
                 REFERENCES subjects(subject_id)
                 ON DELETE RESTRICT ON UPDATE CASCADE,
    session_date TEXT NOT NULL
                 CHECK (session_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    start_time   TEXT NOT NULL
                 CHECK (start_time GLOB '[0-2][0-9]:[0-5][0-9]'),
    end_time     TEXT NOT NULL
                 CHECK (end_time GLOB '[0-2][0-9]:[0-5][0-9]'),
    note         TEXT,
    status       TEXT NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'confirmed', 'declined', 'cancelled')),
    created_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (start_time < end_time)
);
PRAGMA user_version = 3;
COMMIT;
"""


# Migration 4: data behind the profile pages (views/profile.py).
#   * students.bio / study_notes / interests
#   * tutor reviews with per-criterion scores, and tutor certificates
# Written as a function so it is safe whether or not these columns or tables
# already exist (for example if schema.sql was edited to include them).
def _migration_4_profiles(connection):
    existing = {row[1] for row in connection.execute("PRAGMA table_info(students)")}

    connection.execute("BEGIN")
    try:
        for column in ("bio", "study_notes", "interests"):
            if column not in existing:
                connection.execute(f"ALTER TABLE students ADD COLUMN {column} TEXT")

        connection.execute("""
            CREATE TABLE IF NOT EXISTS tutor_reviews (
                review_id  INTEGER PRIMARY KEY AUTOINCREMENT,
                tutor_id   INTEGER NOT NULL
                           REFERENCES tutors(tutor_id)
                           ON DELETE CASCADE ON UPDATE CASCADE,
                student_id INTEGER NOT NULL
                           REFERENCES students(student_id)
                           ON DELETE CASCADE ON UPDATE CASCADE,
                is_demo    INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )""")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS tutor_review_scores (
                review_id INTEGER NOT NULL
                          REFERENCES tutor_reviews(review_id)
                          ON DELETE CASCADE ON UPDATE CASCADE,
                criterion TEXT NOT NULL,
                score     INTEGER NOT NULL CHECK (score BETWEEN 1 AND 5),
                PRIMARY KEY (review_id, criterion)
            )""")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS certificates (
                certificate_id    INTEGER PRIMARY KEY AUTOINCREMENT,
                certificate_code  TEXT NOT NULL UNIQUE,
                title             TEXT NOT NULL,
                category          TEXT NOT NULL,
                tier              TEXT CHECK (tier IN ('Gold', 'Silver', 'Bronze')),
                description       TEXT NOT NULL,
                requirement_label TEXT NOT NULL,
                target_value      INTEGER NOT NULL CHECK (target_value > 0)
            )""")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS tutor_certificates (
                tutor_id       INTEGER NOT NULL
                               REFERENCES tutors(tutor_id)
                               ON DELETE CASCADE ON UPDATE CASCADE,
                certificate_id INTEGER NOT NULL
                               REFERENCES certificates(certificate_id)
                               ON DELETE CASCADE ON UPDATE CASCADE,
                status         TEXT NOT NULL DEFAULT 'in_progress'
                               CHECK (status IN ('earned', 'in_progress')),
                progress_value INTEGER NOT NULL DEFAULT 0 CHECK (progress_value >= 0),
                earned_date    TEXT,
                PRIMARY KEY (tutor_id, certificate_id)
            )""")
        connection.execute("PRAGMA user_version = 4")
        connection.commit()
    except Exception:
        connection.rollback()
        raise

def _add_column_if_missing(connection, table, column, definition):
    existing = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
    if column not in existing:
        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _migration_5_agapay(connection):
    """Agapay platform tables and columns (multi-campus, payments, chat,
    study repository, peer rooms, multi-tiered verification, BIR, plans, orgs)."""
    connection.execute("BEGIN")
    try:
        # 1. Students & Tutors & Users extensions
        _add_column_if_missing(connection, "students", "university", "TEXT NOT NULL DEFAULT 'DLSU-D'")

        for col, defn in [
            ("university", "TEXT NOT NULL DEFAULT 'DLSU-D'"),
            ("hourly_rate", "INTEGER NOT NULL DEFAULT 200"),
            ("relief_pool", "INTEGER NOT NULL DEFAULT 0"),
            ("exam_pledge", "INTEGER NOT NULL DEFAULT 0"),
            ("badge_verified_student", "INTEGER NOT NULL DEFAULT 0"),
            ("badge_course_verified", "INTEGER NOT NULL DEFAULT 0"),
            ("badge_top_performer", "INTEGER NOT NULL DEFAULT 0"),
            ("badge_trusted_tutor", "INTEGER NOT NULL DEFAULT 0"),
            ("badge_exam_ready", "INTEGER NOT NULL DEFAULT 0"),
            ("bir_status", "TEXT NOT NULL DEFAULT 'unregistered'"),
            ("bir_cor_submitted", "INTEGER NOT NULL DEFAULT 0"),
            ("bir_sworn_submitted", "INTEGER NOT NULL DEFAULT 0"),
            ("bir_cumulative_remittance", "REAL NOT NULL DEFAULT 0"),
        ]:
            _add_column_if_missing(connection, "tutors", col, defn)

        _add_column_if_missing(connection, "users", "plan", "TEXT NOT NULL DEFAULT 'free'")
        _add_column_if_missing(connection, "users", "plan_expires_at", "TEXT")

        # 2. Sessions extensions (payments, purpose, integrity, recording)
        for col, defn in [
            ("purpose", "TEXT NOT NULL DEFAULT 'Concept Review'"),
            ("flagged_integrity", "INTEGER NOT NULL DEFAULT 0"),
            ("hourly_rate", "INTEGER NOT NULL DEFAULT 200"),
            ("platform_fee", "INTEGER NOT NULL DEFAULT 20"),
            ("payment_status", "TEXT NOT NULL DEFAULT 'unpaid'"),
            ("payment_method", "TEXT"),
            ("has_recording", "INTEGER NOT NULL DEFAULT 0"),
        ]:
            _add_column_if_missing(connection, "sessions", col, defn)

        # 3. In-app messaging with contact masking & integrity flags
        connection.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                message_id         INTEGER PRIMARY KEY AUTOINCREMENT,
                sender_user_id     INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                receiver_user_id   INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                session_id         INTEGER REFERENCES sessions(session_id) ON DELETE SET NULL,
                body               TEXT NOT NULL,
                masked_body        TEXT NOT NULL,
                has_masked_contact INTEGER NOT NULL DEFAULT 0,
                flagged_integrity  INTEGER NOT NULL DEFAULT 0,
                is_read            INTEGER NOT NULL DEFAULT 0,
                created_at         TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # 4. 48-hour protection window disputes
        connection.execute("""
            CREATE TABLE IF NOT EXISTS disputes (
                dispute_id       INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id       INTEGER NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
                reporter_user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                reason           TEXT NOT NULL,
                details          TEXT,
                status           TEXT NOT NULL DEFAULT 'open'
                                 CHECK (status IN ('open', 'resolved_refund', 'resolved_partial', 'resolved_tutor')),
                resolution_note  TEXT,
                created_at       TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                resolved_at      TEXT
            )
        """)

        # 5. Multi-tiered tutor verification desk
        connection.execute("""
            CREATE TABLE IF NOT EXISTS verification_requests (
                request_id    INTEGER PRIMARY KEY AUTOINCREMENT,
                tutor_id      INTEGER NOT NULL REFERENCES tutors(tutor_id) ON DELETE CASCADE,
                school_email  TEXT NOT NULL,
                id_type       TEXT NOT NULL,
                cor_ref       TEXT NOT NULL,
                course_code   TEXT NOT NULL,
                grade_value   TEXT NOT NULL,
                rubric_score  INTEGER DEFAULT 3,
                honors_claim  INTEGER NOT NULL DEFAULT 0,
                status        TEXT NOT NULL DEFAULT 'pending'
                              CHECK (status IN ('pending', 'approved', 'rejected')),
                reviewer_note TEXT,
                created_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                reviewed_at   TEXT
            )
        """)

        # 6. Course-code study repository & quota views
        connection.execute("""
            CREATE TABLE IF NOT EXISTS study_resources (
                resource_id       INTEGER PRIMARY KEY AUTOINCREMENT,
                author_user_id    INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
                course_code       TEXT NOT NULL,
                university        TEXT NOT NULL DEFAULT 'DLSU-D',
                title             TEXT NOT NULL,
                resource_type     TEXT NOT NULL CHECK (resource_type IN ('Reviewer', 'Practice Set', 'Notes')),
                content           TEXT NOT NULL,
                original_attested INTEGER NOT NULL DEFAULT 1,
                reported          INTEGER NOT NULL DEFAULT 0,
                created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS resource_views (
                view_id     INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                resource_id INTEGER NOT NULL REFERENCES study_resources(resource_id) ON DELETE CASCADE,
                viewed_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # 7. Peer study rooms without a tutor
        connection.execute("""
            CREATE TABLE IF NOT EXISTS peer_rooms (
                room_id         INTEGER PRIMARY KEY AUTOINCREMENT,
                creator_user_id INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
                course_code     TEXT NOT NULL,
                university      TEXT NOT NULL DEFAULT 'DLSU-D',
                title           TEXT NOT NULL,
                is_active       INTEGER NOT NULL DEFAULT 1,
                created_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS peer_room_logs (
                log_id       INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id      INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                room_id      INTEGER NOT NULL REFERENCES peer_rooms(room_id) ON DELETE CASCADE,
                minutes_used INTEGER NOT NULL DEFAULT 30,
                logged_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # 8. AGAPAY for Orgs (group review sessions up to 40 participants)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS org_events (
                event_id          INTEGER PRIMARY KEY AUTOINCREMENT,
                org_name          TEXT NOT NULL,
                organizer_user_id INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
                course_code       TEXT NOT NULL,
                title             TEXT NOT NULL,
                event_date        TEXT NOT NULL,
                start_time        TEXT NOT NULL,
                end_time          TEXT NOT NULL,
                max_participants  INTEGER NOT NULL DEFAULT 40,
                created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS org_registrations (
                event_id      INTEGER NOT NULL REFERENCES org_events(event_id) ON DELETE CASCADE,
                user_id       INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                attended      INTEGER NOT NULL DEFAULT 0,
                registered_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (event_id, user_id)
            )
        """)

        # 9. Tutor bi-weekly payout ledger
        connection.execute("""
            CREATE TABLE IF NOT EXISTS tutor_payouts (
                payout_id       INTEGER PRIMARY KEY AUTOINCREMENT,
                tutor_id        INTEGER NOT NULL REFERENCES tutors(tutor_id) ON DELETE CASCADE,
                amount          REAL NOT NULL,
                withholding_tax REAL NOT NULL DEFAULT 0,
                net_amount      REAL NOT NULL,
                period_label    TEXT NOT NULL,
                status          TEXT NOT NULL DEFAULT 'scheduled'
                                CHECK (status IN ('scheduled', 'paid')),
                created_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Make pre-seeded verified tutors demo-ready with badges & BIR clearance
        connection.execute("""
            UPDATE tutors
            SET badge_verified_student = 1,
                badge_course_verified = 1,
                bir_status = 'sworn_below_500k',
                bir_cor_submitted = 1,
                bir_sworn_submitted = 1
            WHERE verified = 1 AND badge_verified_student = 0
        """)

        # Seed sample study repository items if empty
        if connection.execute("SELECT COUNT(*) FROM study_resources").fetchone()[0] == 0:
            connection.executemany(
                """INSERT INTO study_resources
                   (course_code, university, title, resource_type, content, original_attested)
                   VALUES (?, ?, ?, ?, ?, 1)""",
                [
                    ("S-ITCS112", "DLSU-D", "Bipartite Graphs & Matching Cheat Sheet", "Reviewer",
                     "Key definitions: A bipartite graph G = (V1 U V2, E) has no odd-length cycles. Hall's Marriage Theorem states a matching covering V1 exists iff |N(S)| >= |S| for every subset S of V1. Practice: Check degree sequences and alternating paths before exam week.",),
                    ("S-ITCS112", "DLSU-D", "Set Theory & Predicate Logic Drill (10 Items)", "Practice Set",
                     "1. Prove (A - B) U (B - A) = (A U B) - (A n B).\n2. Negate: For all x in Z, there exists y in Z such that x + y = 0.\n3. Determine truth value of P(x) -> Q(x) on finite domain {1,2,3,4}.",),
                    ("CS201", "UST", "Big-O, Recurrence Relations & Trees Summary", "Notes",
                     "Master Theorem quick guide: T(n) = aT(n/b) + f(n). Compare f(n) against n^(log_b a). Includes worked examples for MergeSort, Binary Search, and AVL rotations.",),
                    ("MATH104", "Mapúa", "Calculus II Integration Techniques Drills", "Practice Set",
                     "Original practice set covering integration by parts, partial fractions, and trigonometric substitution with step-by-step hints.",),
                ],
            )

        # Seed sample peer study rooms if empty
        if connection.execute("SELECT COUNT(*) FROM peer_rooms").fetchone()[0] == 0:
            connection.executemany(
                "INSERT INTO peer_rooms (course_code, university, title) VALUES (?, ?, ?)",
                [
                    ("S-ITCS112", "DLSU-D", "Discrete Structures Midterm Cram Room"),
                    ("S-ITCS123", "DLSU-D", "Data Structures & Algorithms — Trees & Graphs"),
                    ("CS201", "UST", "Algorithms Peer Problem Solving"),
                ],
            )

        # Seed sample AGAPAY for Orgs review events if empty
        if connection.execute("SELECT COUNT(*) FROM org_events").fetchone()[0] == 0:
            connection.executemany(
                """INSERT INTO org_events
                   (org_name, course_code, title, event_date, start_time, end_time, max_participants)
                   VALUES (?, ?, ?, ?, ?, ?, 40)""",
                [
                    ("DLSU-D CICS Student Government", "S-ITCS112", "Repasuri: Discrete Structures 1 Final Review", "2026-12-10", "18:00", "20:00"),
                    ("DLSU-D COED Student Government", "EDUC101", "Pre-Finals Facilitating Learner-Centered Teaching", "2026-12-12", "14:00", "16:00"),
                    ("UST Computer Science Society", "CS201", "Data Structures & Graph Theory Mock Exam", "2026-12-14", "19:00", "21:00"),
                ],
            )

        connection.execute("PRAGMA user_version = 5")
        connection.commit()
    except Exception:
        connection.rollback()
        raise


# (target_version, script or function). Append new migrations here.
MIGRATIONS = [
    (1, MIGRATION_1_USERS),
    (2, MIGRATION_2_DUAL_ROLE),
    (3, MIGRATION_3_SESSIONS),
    (4, _migration_4_profiles),
    (5, _migration_5_agapay),
]


def migrate(db):
    """Apply every pending migration to `db` (a src.database.Database)."""
    connection = db.connect()
    version = connection.execute("PRAGMA user_version").fetchone()[0]

    for target, script in MIGRATIONS:
        if target > version:
            if callable(script):
                script(connection)
            else:
                connection.executescript(script)
            version = target

    return version


def _has_schema(db_path):
    """False for a missing or empty file (for example one a stray connection
    created), so such a file is built from schema + seed instead of crashing."""
    db_path = Path(db_path)
    if not db_path.exists():
        return False
    connection = sqlite3.connect(db_path)
    try:
        return connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='students'"
        ).fetchone() is not None
    finally:
        connection.close()


def ensure_database(db_path=DB_PATH, schema=SCHEMA_PATH, seed=SEED_PATH):
    """Create the database from schema + seed if missing, then migrate."""
    from src.database import Database

    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    if not _has_schema(db_path):
        connection = sqlite3.connect(db_path)
        try:
            connection.executescript(Path(schema).read_text(encoding="utf-8"))
            connection.executescript(Path(seed).read_text(encoding="utf-8"))
            connection.commit()
        except Exception:
            connection.close()
            db_path.unlink(missing_ok=True)
            raise
        connection.close()

    db = Database(db_path)
    try:
        return migrate(db)
    finally:
        db.close()