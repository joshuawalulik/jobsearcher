"""SQLite schema and connection helpers. Plain SQL, no ORM."""

import json
import re
import sqlite3
import uuid
from pathlib import Path

DB_PATH = Path(__file__).parent / "data" / "jobs.db"
# Saved message history, git-ignored with the rest of data/.
CONVERSATIONS_DIR = DB_PATH.parent / "conversations"

SCHEMA = """
CREATE TABLE IF NOT EXISTS app_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS companies (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    -- 'manual' = jobs added by hand, never swept, gated, or scored.
    ats_type    TEXT NOT NULL CHECK (ats_type IN ('greenhouse', 'lever', 'ashby', 'eightfold', 'manual')),
    slug        TEXT NOT NULL,
    active      INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (ats_type, slug)
);

CREATE TABLE IF NOT EXISTS jobs (
    id              INTEGER PRIMARY KEY,
    company_id      INTEGER NOT NULL REFERENCES companies(id),
    external_id     TEXT NOT NULL,
    title           TEXT NOT NULL,
    location        TEXT,
    department      TEXT,
    url             TEXT,
    description     TEXT,
    posted_at       TEXT,
    first_seen      TEXT NOT NULL DEFAULT (datetime('now')),
    last_seen       TEXT NOT NULL DEFAULT (datetime('now')),
    -- Scoring columns stay NULL until Phase 2.
    score           REAL,
    score_breakdown TEXT,
    gate_failed     INTEGER,
    gate_reason     TEXT,
    dismissed       INTEGER NOT NULL DEFAULT 0,
    dismissed_at    TEXT,
    -- Second opinion on fit: shown beside the score, never read by ranking.
    fit_verdict     TEXT,
    fit_note        TEXT,
    fit_at          TEXT,
    UNIQUE (company_id, external_id)
);

CREATE TABLE IF NOT EXISTS applications (
    id              INTEGER PRIMARY KEY,
    job_id          INTEGER NOT NULL REFERENCES jobs(id),
    lane            TEXT NOT NULL DEFAULT 'considering' CHECK (lane IN
                    ('considering', 'ready', 'applied', 'interviewing',
                     'offer', 'rejected', 'skipped')),
    resume_version  TEXT,
    notes           TEXT,
    next_action     TEXT,
    next_action_due TEXT,
    applied_at      TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS events (
    id              INTEGER PRIMARY KEY,
    application_id  INTEGER NOT NULL REFERENCES applications(id),
    type            TEXT NOT NULL,
    detail          TEXT,
    occurred_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Inbox → tracker lane suggestions from email sync. One row per
-- (application, mail UID); dismissed rows keep the UID so a re-sync
-- never re-suggests the same message.
CREATE TABLE IF NOT EXISTS email_suggestions (
    id              INTEGER PRIMARY KEY,
    application_id  INTEGER NOT NULL REFERENCES applications(id),
    msg_uid         TEXT NOT NULL,
    from_addr       TEXT,
    subject         TEXT,
    received_at     TEXT,
    -- Full plain-text body and RFC 822 Message-ID, kept so the mail can
    -- be reread and deep-linked (Gmail rfc822msgid search) later.
    body            TEXT,
    message_id      TEXT,
    -- Display name of the sender, what the mail is (rejected, offer,
    -- interviewing, receipt, person, reply) and the sentence that decided
    -- it. NULL on rows from before these columns existed.
    from_name       TEXT,
    kind            TEXT,
    evidence        TEXT,
    -- NULL = "reply received", no lane change suggested.
    suggested_lane  TEXT CHECK (suggested_lane IS NULL OR suggested_lane IN
                    ('considering', 'ready', 'applied', 'interviewing',
                     'offer', 'rejected')),
    reason          TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN
                    ('pending', 'accepted', 'dismissed')),
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (application_id, msg_uid)
);

-- Mail the sync filtered out on purpose (verification codes, account
-- mail, newsletters), kept so a bad filter can be noticed. No body: the
-- subject, sender and reason are enough, and codes shouldn't be stored.
CREATE TABLE IF NOT EXISTS email_ignored (
    id              INTEGER PRIMARY KEY,
    msg_uid         TEXT NOT NULL UNIQUE,
    company         TEXT,
    from_name       TEXT,
    from_addr       TEXT,
    subject         TEXT,
    received_at     TEXT,
    message_id      TEXT,
    reason          TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Every message contact_sync has handled, so none is logged twice.
CREATE TABLE IF NOT EXISTS contact_mail (
    message_id  TEXT PRIMARY KEY,
    contact_id  INTEGER,
    outcome     TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- One row per sweep+rescore run (launchd or the UI button), so the feed
-- can show what the most recent sweep actually did.
CREATE TABLE IF NOT EXISTS sweep_runs (
    id               INTEGER PRIMARY KEY,
    started_at       TEXT NOT NULL,
    finished_at      TEXT NOT NULL DEFAULT (datetime('now')),
    companies        INTEGER NOT NULL,
    jobs_seen        INTEGER NOT NULL,
    jobs_new         INTEGER NOT NULL,
    errors           TEXT,  -- JSON list of per-company error strings
    rescore_total    INTEGER,
    rescore_passed   INTEGER,
    rescore_rejected INTEGER
);

-- What each sweep run put forward to apply to, and what it held back,
-- each with its reason (rules in recommend.py). Whether a listed job was
-- since staged or dismissed is read live from applications and jobs.
CREATE TABLE IF NOT EXISTS recommendations (
    id           INTEGER PRIMARY KEY,
    sweep_run_id INTEGER NOT NULL REFERENCES sweep_runs(id),
    job_id       INTEGER NOT NULL REFERENCES jobs(id),
    decision     TEXT NOT NULL CHECK (decision IN ('recommend', 'hold')),
    rank         INTEGER,           -- 1..N for recommended rows, else NULL
    score        REAL,              -- the job's score when the list was built
    reason       TEXT NOT NULL,
    caveats      TEXT,              -- JSON list of things to know first
    is_new       INTEGER NOT NULL DEFAULT 0,  -- first seen since the run before
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (sweep_run_id, job_id)
);

-- Leads from the daily search of job sites the sweep can't read (LinkedIn,
-- Built In, ZipRecruiter), saved by `python -m external_leads save`. key is
-- the site plus its posting id, so a posting is stored once. A lead is only
-- a pointer until the user tracks it, which makes a hand-added job.
CREATE TABLE IF NOT EXISTS external_leads (
    id           INTEGER PRIMARY KEY,
    key          TEXT NOT NULL UNIQUE,
    site         TEXT NOT NULL,
    company      TEXT NOT NULL,
    title        TEXT NOT NULL,
    location     TEXT,
    pay          TEXT,
    years        TEXT,
    url          TEXT,              -- the posting on the job site
    employer_url TEXT,              -- the employer's own posting, when found
    board        TEXT,              -- ats/slug, when the employer has a board
    why          TEXT,
    gap          TEXT,
    description  TEXT,
    status       TEXT NOT NULL DEFAULT 'new'
                 CHECK (status IN ('new', 'tracked', 'dismissed')),
    job_id       INTEGER REFERENCES jobs(id),  -- the hand-added job, once tracked
    found_on     TEXT NOT NULL DEFAULT (date('now', 'localtime')),
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Outreach CRM: recruiter and referral contacts. name and company are
-- nullable for firm-only rows; follow-up dates are computed by outreach.py,
-- never stored. peer_history is someone else's experience with the contact,
-- kept as reference and never counted as the user's own activity.
CREATE TABLE IF NOT EXISTS contacts (
    id              INTEGER PRIMARY KEY,
    name            TEXT,
    company         TEXT,
    email           TEXT,
    linkedin_url    TEXT,
    track           TEXT NOT NULL CHECK (track IN
                    ('agency', 'company_recruiter', 'referral', 'mentor',
                     'platform')),
    kind_detail     TEXT,
    priority        TEXT CHECK (priority IS NULL OR priority IN
                    ('A', 'B', 'C', 'skip')),
    nyc_relevance   TEXT,
    ask             TEXT,
    status          TEXT NOT NULL DEFAULT 'Not started' CHECK (status IN
                    ('Not started', 'Drafted', 'Sent', 'Follow-up 1 sent',
                     'Follow-up 2 sent', 'Replied', 'Call scheduled',
                     'Referred / submitted', 'Cold', 'Skip')),
    date_contacted  TEXT,
    last_reply      TEXT,
    next_step       TEXT,
    notes           TEXT,
    source          TEXT NOT NULL CHECK (source IN
                    ('own_pipeline', 'peer_list', 'research', 'linkedin')),
    peer_history    TEXT,
    verify_flag     TEXT,
    gmail_draft_id  TEXT,
    -- 1 = this person will refer the user whenever there's a role, so their
    -- company is watched for matching postings.
    standing_referral INTEGER NOT NULL DEFAULT 0,
    location        TEXT,  -- the market they cover: NY, AZ, Remote
    new_message     TEXT,  -- day of an inbound message you haven't dealt with
    -- Set when a contact is taken out of the tool. The row stays so the
    -- removal can be undone and a re-import won't bring them back.
    removed_at      TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Append-only outreach log.
CREATE TABLE IF NOT EXISTS interactions (
    id          INTEGER PRIMARY KEY,
    contact_id  INTEGER NOT NULL REFERENCES contacts(id),
    date        TEXT NOT NULL,
    channel     TEXT NOT NULL CHECK (channel IN
                ('email', 'linkedin', 'call', 'in_person')),
    direction   TEXT NOT NULL CHECK (direction IN ('out', 'in')),
    summary     TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Daily schedule check-offs (/schedule). One row per block per day; the
-- plan itself lives in profile.yaml schedule:, so a row only says "done".
-- Blocks the app can see evidence for (applications, outreach) need no row.
CREATE TABLE IF NOT EXISTS day_log (
    id          INTEGER PRIMARY KEY,
    day         TEXT NOT NULL,
    block_key   TEXT NOT NULL,
    note        TEXT,
    source      TEXT NOT NULL CHECK (source IN ('ui', 'claude')),
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (day, block_key)
);

-- A whole day excused from the schedule (travel, sick, holiday): its
-- blocks are shown but not scored, and the week average skips it.
CREATE TABLE IF NOT EXISTS day_excused (
    day         TEXT PRIMARY KEY,
    reason      TEXT NOT NULL,
    source      TEXT NOT NULL CHECK (source IN ('ui', 'claude')),
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Explicit link for when a recruiter submits the user to a specific req.
CREATE TABLE IF NOT EXISTS contact_applications (
    contact_id      INTEGER NOT NULL REFERENCES contacts(id),
    application_id  INTEGER NOT NULL REFERENCES applications(id),
    note            TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (contact_id, application_id)
);
"""


# Kanban lane order for the tracker UI. Must match the applications.lane
# CHECK constraint above.
LANES = (
    "considering",
    # Resume rendered, application not yet submitted on the site —
    # resume_build moves cards here automatically after a render.
    "ready",
    "applied",
    "interviewing",
    "offer",
    "rejected",
    # Terminal "evaluated, decided not to pursue" state from the apply
    # workflow's Stage 2 hiring screen. Last so the active pipeline
    # stays left on the board.
    "skipped",
)

# Lanes where an application is still in play. Companies outside this
# set are "closed" to the contacts tab's follow-up wording.
OPEN_LANES = ("considering", "ready", "applied", "interviewing", "offer")


def fetch_open_application_companies(conn) -> list[str]:
    """Names of companies with at least one application still in play."""
    marks = ",".join("?" * len(OPEN_LANES))
    rows = conn.execute(
        f"""SELECT DISTINCT c.name
            FROM applications a
            JOIN jobs j ON j.id = a.job_id
            JOIN companies c ON c.id = j.company_id
            WHERE a.lane IN ({marks})""",  # nosec B608: only ? marks are interpolated; lanes are bound
        OPEN_LANES,
    ).fetchall()
    return [row["name"] for row in rows]


# Outreach enums. Must match the contacts CHECK constraints above.
CONTACT_TRACKS = ("agency", "company_recruiter", "referral", "mentor", "platform")
CONTACT_PRIORITIES = ("A", "B", "C", "skip")
CONTACT_STATUSES = (
    "Not started",
    "Drafted",
    "Sent",
    "Follow-up 1 sent",
    "Follow-up 2 sent",
    "Replied",
    "Call scheduled",
    "Referred / submitted",
    "Cold",
    "Skip",
)
CONTACT_SOURCES = ("own_pipeline", "peer_list", "research", "linkedin")
INTERACTION_CHANNELS = ("email", "linkedin", "call", "in_person")
INTERACTION_DIRECTIONS = ("out", "in")
# Everything insert_contact/update_contact may write.
_CONTACT_FIELDS = (
    "name", "company", "email", "linkedin_url", "track", "kind_detail",
    "priority", "nyc_relevance", "ask", "status", "date_contacted",
    "last_reply", "next_step", "notes", "source", "peer_history",
    "verify_flag", "gmail_draft_id", "standing_referral", "location",
    "new_message",
)


# How long a connection waits on another writer before giving up with
# 'database is locked'. SQLite's own default is 5 seconds, which a rescore
# or a sweep's writes used to outlast.
BUSY_TIMEOUT_SECONDS = 30


def get_connection(
    db_path: Path = DB_PATH, *, check_same_thread: bool = True,
    read_only: bool = False, must_exist: bool = False,
) -> sqlite3.Connection:
    # check_same_thread=False is for FastAPI's per-request connections:
    # the threadpool may run a dependency and its endpoint on different
    # threads, but each connection is still used by one request at a time.
    if read_only or must_exist:
        # read_only: SQLite itself refuses writes on this connection.
        # must_exist: writable, but a missing file is an error instead of
        # a new empty database (a demo sandbox deleted a moment ago).
        mode = "ro" if read_only else "rw"
        conn = sqlite3.connect(
            f"{db_path.resolve().as_uri()}?mode={mode}", uri=True,
            check_same_thread=check_same_thread, timeout=BUSY_TIMEOUT_SECONDS,
        )
    else:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            db_path, check_same_thread=check_same_thread, timeout=BUSY_TIMEOUT_SECONDS,
        )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def enable_wal(conn: sqlite3.Connection) -> str:
    """Switch this database file to write-ahead logging; returns the mode
    now in force.

    With the default rollback journal a writer blocks every reader, so
    pages hung while a sweep or a rescore wrote. In WAL mode readers keep
    reading the last committed state while one writer writes. The mode is
    stored in the file, so every later connection gets it; calling this
    again is a no-op. It is called for the everyday database only: a demo
    sandbox is a plain copy of one file, and WAL keeps recent writes in a
    second file beside it.
    """
    return conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]


def refresh_statistics(conn: sqlite3.Connection) -> None:
    """Measure the tables and indexes so the query planner knows their sizes.

    Without these numbers SQLite guesses how many rows a filter leaves and
    which index is worth using; with them the feed search's count and the
    Rejected page's company filter pick a cheaper plan. The numbers are
    stored in the file (sqlite_stat1) and go stale as the tables change, so
    the sweep refreshes them each run. It takes about 0.1 seconds.
    """
    conn.execute("ANALYZE")
    conn.commit()


def trim_old_descriptions(conn: sqlite3.Connection, days: int) -> int:
    """Blank the description of postings last seen more than `days` ago.

    Descriptions are most of the file, and a posting that left its board
    weeks ago is never read again: it is gate-rejected as delisted and no
    page shows its text. Kept whole: any job with an application, manual
    jobs (never swept, so last_seen is just when they were made), and
    jobs with a second opinion, whose note quotes the posting. A relisted
    posting gets its text back from the sweep that sees it. days <= 0
    switches this off. Returns how many were blanked.
    """
    if days <= 0:
        return 0
    cur = conn.execute(
        """
        UPDATE jobs SET description = NULL
        WHERE description IS NOT NULL AND description <> ''
          AND last_seen < datetime('now', ?)
          AND fit_verdict IS NULL
          AND company_id NOT IN (SELECT id FROM companies WHERE ats_type = 'manual')
          AND NOT EXISTS (SELECT 1 FROM applications a WHERE a.job_id = jobs.id)
        """,
        (f"-{int(days)} days",),
    )
    conn.commit()
    return cur.rowcount


def init_db(conn: sqlite3.Connection) -> None:
    """Idempotent: safe to call on every startup."""
    conn.executescript(SCHEMA)
    # Additive migration for DBs created before dismissed_at existed
    # (CREATE TABLE IF NOT EXISTS never touches an existing table).
    job_columns = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)")}
    if "dismissed_at" not in job_columns:
        conn.execute("ALTER TABLE jobs ADD COLUMN dismissed_at TEXT")
    for col in ("fit_verdict", "fit_note", "fit_at"):
        if col not in job_columns:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} TEXT")
    # Why a sweep dismissed this job on its own (a copy of a tracked
    # posting). NULL = never touched; '' = restored by hand since, which
    # stops the sweep dismissing it again.
    if "auto_dismissed" not in job_columns:
        conn.execute("ALTER TABLE jobs ADD COLUMN auto_dismissed TEXT")
    sugg_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(email_suggestions)")
    }
    for col in ("body", "message_id"):
        if col not in sugg_columns:
            conn.execute(f"ALTER TABLE email_suggestions ADD COLUMN {col} TEXT")
    conn.commit()
    _migrate_companies_check(conn)
    _migrate_applications_check(conn)
    _migrate_email_suggestions_check(conn)
    # After the rebuild above, whose table copy doesn't carry these.
    sugg_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(email_suggestions)")
    }
    for col in ("from_name", "kind", "evidence"):
        if col not in sugg_columns:
            conn.execute(f"ALTER TABLE email_suggestions ADD COLUMN {col} TEXT")
    conn.commit()
    _migrate_contacts_check(conn)
    contact_columns = {row["name"] for row in conn.execute("PRAGMA table_info(contacts)")}
    if "standing_referral" not in contact_columns:
        conn.execute(
            "ALTER TABLE contacts ADD COLUMN standing_referral INTEGER NOT NULL DEFAULT 0"
        )
    if "location" not in contact_columns:
        conn.execute("ALTER TABLE contacts ADD COLUMN location TEXT")
    if "new_message" not in contact_columns:
        conn.execute("ALTER TABLE contacts ADD COLUMN new_message TEXT")
        conn.commit()
    # Long descriptions sit before these columns in every row, so a table scan
    # walks about 330 MB; these keep the feed and its header off the rows.
    job_columns = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)")}
    if {"score", "gate_failed", "last_seen", "company_id"} <= job_columns:
        conn.executescript("""
            CREATE INDEX IF NOT EXISTS idx_jobs_feed
                ON jobs(score DESC, id, company_id)
                WHERE gate_failed = 0 AND dismissed = 0 AND score IS NOT NULL;
            CREATE INDEX IF NOT EXISTS idx_jobs_last_seen ON jobs(last_seen, company_id);
        """)
    # The Rejected page reads every gate-rejected job; this index holds all
    # the columns it shows, so the read never touches the rows themselves.
    if {"gate_failed", "gate_reason", "company_id"} <= job_columns:
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_jobs_rejected
                ON jobs(company_id, title, location, gate_reason)
                WHERE gate_failed = 1
        """)
    # The Rejected page lists each gate's first rows by company name; with
    # companies readable in name order it stops after those rows.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_companies_name ON companies(name, id)"
    )
    # Only a handful of jobs are ever dismissed, but without this the
    # Dismissed page and the Schedule tab (which counts the day's dismissals
    # on every 60-second reload) each scanned the whole jobs table for them.
    if {"dismissed", "dismissed_at"} <= job_columns:
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_jobs_dismissed
                ON jobs(dismissed_at) WHERE dismissed = 1
        """)
    # "Is this job tracked?" is asked once per feed row and per counted job.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_applications_job ON applications(job_id)"
    )


def _migrate_companies_check(conn: sqlite3.Connection) -> None:
    """Rebuild companies if its CHECK predates the newest ats_type
    ('manual' first, then 'eightfold').

    SQLite can't alter a CHECK constraint, so this is the standard
    copy-drop-rename dance with foreign keys off; jobs.company_id ids are
    preserved. No-op once the constraint mentions 'eightfold'.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'companies'"
    ).fetchone()
    if row is None or "'eightfold'" in row["sql"]:
        return
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute(
        """
        CREATE TABLE companies_new (
            id          INTEGER PRIMARY KEY,
            name        TEXT NOT NULL,
            ats_type    TEXT NOT NULL CHECK (ats_type IN ('greenhouse', 'lever', 'ashby', 'eightfold', 'manual')),
            slug        TEXT NOT NULL,
            active      INTEGER NOT NULL DEFAULT 1,
            created_at  TEXT NOT NULL DEFAULT (datetime('now')),
            UNIQUE (ats_type, slug)
        )
        """
    )
    conn.execute(
        "INSERT INTO companies_new SELECT id, name, ats_type, slug, active, created_at FROM companies"
    )
    conn.execute("DROP TABLE companies")
    conn.execute("ALTER TABLE companies_new RENAME TO companies")
    conn.commit()
    conn.execute("PRAGMA foreign_keys = ON")


def _migrate_applications_check(conn: sqlite3.Connection) -> None:
    """Rebuild applications if its lane CHECK predates the 'ready' lane
    (which arrived together with dropping 'screening'/'ghosted').

    Same copy-drop-rename dance as _migrate_companies_check; application
    ids are preserved so events and email_suggestions stay attached. Rows
    in the dropped lanes map to their nearest survivor (screening ->
    interviewing, ghosted -> rejected) so the copy can't violate the new
    CHECK.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'applications'"
    ).fetchone()
    if row is None or "'ready'" in row["sql"]:
        return
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute(
        """
        CREATE TABLE applications_new (
            id              INTEGER PRIMARY KEY,
            job_id          INTEGER NOT NULL REFERENCES jobs(id),
            lane            TEXT NOT NULL DEFAULT 'considering' CHECK (lane IN
                            ('considering', 'ready', 'applied', 'interviewing',
                             'offer', 'rejected', 'skipped')),
            resume_version  TEXT,
            notes           TEXT,
            next_action     TEXT,
            next_action_due TEXT,
            applied_at      TEXT,
            created_at      TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
        )
        """
    )
    conn.execute(
        """INSERT INTO applications_new
           SELECT id, job_id,
                  CASE lane WHEN 'screening' THEN 'interviewing'
                            WHEN 'ghosted' THEN 'rejected'
                            ELSE lane END,
                  resume_version, notes, next_action,
                  next_action_due, applied_at, created_at, updated_at
           FROM applications"""
    )
    conn.execute("DROP TABLE applications")
    conn.execute("ALTER TABLE applications_new RENAME TO applications")
    conn.commit()
    conn.execute("PRAGMA foreign_keys = ON")


def _migrate_email_suggestions_check(conn: sqlite3.Connection) -> None:
    """Rebuild email_suggestions if its suggested_lane CHECK still allows
    the dropped 'screening'/'ghosted' lanes. Suggestion ids are preserved;
    dropped-lane suggestions map like the applications migration.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'email_suggestions'"
    ).fetchone()
    if row is None or "'ghosted'" not in row["sql"]:
        return
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute(
        """
        CREATE TABLE email_suggestions_new (
            id              INTEGER PRIMARY KEY,
            application_id  INTEGER NOT NULL REFERENCES applications(id),
            msg_uid         TEXT NOT NULL,
            from_addr       TEXT,
            subject         TEXT,
            received_at     TEXT,
            body            TEXT,
            message_id      TEXT,
            suggested_lane  TEXT CHECK (suggested_lane IS NULL OR suggested_lane IN
                            ('considering', 'ready', 'applied', 'interviewing',
                             'offer', 'rejected')),
            reason          TEXT NOT NULL,
            status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN
                            ('pending', 'accepted', 'dismissed')),
            created_at      TEXT NOT NULL DEFAULT (datetime('now')),
            UNIQUE (application_id, msg_uid)
        )
        """
    )
    conn.execute(
        """INSERT INTO email_suggestions_new
           SELECT id, application_id, msg_uid, from_addr, subject, received_at,
                  body, message_id,
                  CASE suggested_lane WHEN 'screening' THEN 'interviewing'
                                      WHEN 'ghosted' THEN 'rejected'
                                      ELSE suggested_lane END,
                  reason, status, created_at
           FROM email_suggestions"""
    )
    conn.execute("DROP TABLE email_suggestions")
    conn.execute("ALTER TABLE email_suggestions_new RENAME TO email_suggestions")
    conn.commit()
    conn.execute("PRAGMA foreign_keys = ON")


def _migrate_contacts_check(conn: sqlite3.Connection) -> None:
    """Rebuild contacts if it predates the 'mentor' track and removed_at.

    Same copy-drop-rename dance as the other migrations; contact ids are
    preserved so interactions and contact_applications stay attached. The
    email index lives here, not in SCHEMA, because on an older table it would
    name a column that doesn't exist yet.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'contacts'"
    ).fetchone()
    if "'mentor'" not in row["sql"]:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            """
            CREATE TABLE contacts_new (
                id              INTEGER PRIMARY KEY,
                name            TEXT,
                company         TEXT,
                email           TEXT,
                linkedin_url    TEXT,
                track           TEXT NOT NULL CHECK (track IN
                                ('agency', 'company_recruiter', 'referral',
                                 'mentor', 'platform')),
                kind_detail     TEXT,
                priority        TEXT CHECK (priority IS NULL OR priority IN
                                ('A', 'B', 'C', 'skip')),
                nyc_relevance   TEXT,
                ask             TEXT,
                status          TEXT NOT NULL DEFAULT 'Not started' CHECK (status IN
                                ('Not started', 'Drafted', 'Sent', 'Follow-up 1 sent',
                                 'Follow-up 2 sent', 'Replied', 'Call scheduled',
                                 'Referred / submitted', 'Cold', 'Skip')),
                date_contacted  TEXT,
                last_reply      TEXT,
                next_step       TEXT,
                notes           TEXT,
                source          TEXT NOT NULL CHECK (source IN
                                ('own_pipeline', 'peer_list', 'research', 'linkedin')),
                peer_history    TEXT,
                verify_flag     TEXT,
                gmail_draft_id  TEXT,
                removed_at      TEXT,
                created_at      TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            """INSERT INTO contacts_new
               SELECT id, name, company, email, linkedin_url, track, kind_detail,
                      priority, nyc_relevance, ask, status, date_contacted,
                      last_reply, next_step, notes, source, peer_history,
                      verify_flag, gmail_draft_id, NULL, created_at, updated_at
               FROM contacts"""
        )
        conn.execute("DROP TABLE contacts")
        conn.execute("ALTER TABLE contacts_new RENAME TO contacts")
        conn.commit()
        conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS contacts_email_unique
            ON contacts (lower(email))
            WHERE email IS NOT NULL AND removed_at IS NULL
        """
    )
    conn.commit()


def _like_pattern(query: str) -> str:
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


_MATCH_WHERE = """
        WHERE j.gate_failed = 0 AND j.dismissed = 0 AND j.score IS NOT NULL
          AND c.ats_type != 'manual'
        """
_MATCH_SEARCH = r" AND (j.title LIKE ? ESCAPE '\' OR c.name LIKE ? ESCAPE '\')"


_MATCH_UNDECIDED = " AND NOT EXISTS (SELECT 1 FROM applications a WHERE a.job_id = j.id)"


def fetch_matches(
    conn: sqlite3.Connection,
    query: str | None = None,
    limit: int | None = None,
    after: tuple[float, int] | None = None,
    undecided: bool = False,
) -> list[sqlite3.Row]:
    """Gate-passing, non-dismissed jobs, best score first.

    query, if given, is a case-insensitive substring filter over the job
    title and company name. limit caps the rows; after is the (score, id)
    of the last row already shown, so paging resumes by position in the
    ranking and a job dismissed meanwhile can't shift the next page.
    undecided leaves out jobs already tracked.
    """
    sql = """
        SELECT j.id, j.title, j.location, j.url, j.posted_at, j.score,
               j.score_breakdown, j.description, c.name AS company,
               -- Lane of the job's application, NULL if untracked (at most
               -- one application per job), so the feed pill can mirror the
               -- tracker board.
               (SELECT a.lane FROM applications a WHERE a.job_id = j.id)
                   AS tracked,
               j.fit_verdict
        FROM jobs j JOIN companies c ON c.id = j.company_id
        """ + _MATCH_WHERE  # nosec B608: constant clauses; values are bound
    params: list = []
    if query:
        sql += _MATCH_SEARCH
        params += [_like_pattern(query)] * 2
    if undecided:
        sql += _MATCH_UNDECIDED
    if after is not None:
        sql += " AND (j.score < ? OR (j.score = ? AND j.id > ?))"
        params += [after[0], after[0], after[1]]
    sql += " ORDER BY j.score DESC, j.id"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    return conn.execute(sql, params).fetchall()


def fetch_job_detail(conn: sqlite3.Connection, job_id: int) -> sqlite3.Row | None:
    """One job with what the feed report shows, whatever its feed status."""
    return conn.execute(
        """
        SELECT j.id, j.title, j.location, j.url, j.posted_at, j.score,
               j.score_breakdown, j.description, c.name AS company,
               (SELECT a.lane FROM applications a WHERE a.job_id = j.id)
                   AS tracked,
               j.fit_verdict, j.fit_note, j.fit_at
        FROM jobs j JOIN companies c ON c.id = j.company_id
        WHERE j.id = ?
        """,
        (job_id,),
    ).fetchone()


# Second opinions: a verdict and a written reason on one job's fit, read
# from the full description against the resume bank. They sit beside the
# score for the user to weigh and are never an input to gates, scoring or
# the feed's order.
FIT_VERDICTS = ("apply", "caveats", "skip")


def save_fit_note(conn: sqlite3.Connection, job_id: int, verdict: str, note: str) -> bool:
    """Store (or replace) a job's second opinion. False if no such job."""
    if verdict not in FIT_VERDICTS:
        raise ValueError(f"verdict must be one of {', '.join(FIT_VERDICTS)}, got {verdict!r}")
    note = note.strip()
    if not note:
        raise ValueError("a second opinion needs its reason written down")
    cur = conn.execute(
        "UPDATE jobs SET fit_verdict = ?, fit_note = ?, fit_at = datetime('now') WHERE id = ?",
        (verdict, note, job_id),
    )
    conn.commit()
    return cur.rowcount > 0


def fetch_fit_queue(
    conn: sqlite3.Connection, limit: int, min_score: float = 0
) -> list[sqlite3.Row]:
    """Best-scored undecided feed jobs that have no second opinion yet."""
    sql = """
        SELECT j.id, j.title, j.location, j.url, j.score, c.name AS company
        FROM jobs j JOIN companies c ON c.id = j.company_id
        """ + _MATCH_WHERE + _MATCH_UNDECIDED  # nosec B608: constant clauses; values are bound
    sql += " AND j.fit_verdict IS NULL AND j.score >= ? ORDER BY j.score DESC, j.id LIMIT ?"
    return conn.execute(sql, (min_score, limit)).fetchall()


LEAD_FIELDS = ("site", "company", "title", "location", "pay", "years", "url",
               "employer_url", "board", "why", "gap", "description")


def save_external_lead(conn: sqlite3.Connection, key: str, fields: dict) -> bool:
    """Store one lead. False when that posting is already on file, whatever
    its status, so a dismissed lead never comes back."""
    values = [fields.get(name) for name in LEAD_FIELDS]
    cur = conn.execute(
        "INSERT OR IGNORE INTO external_leads (key, " + ", ".join(LEAD_FIELDS) + ")"
        " VALUES (?" + ", ?" * len(LEAD_FIELDS) + ")",  # nosec B608: constant column names
        [key, *values],
    )
    conn.commit()
    return cur.rowcount == 1


def fetch_external_leads(conn: sqlite3.Connection, status: str = "new", limit: int = 200):
    """Leads in one status: newest day first, and within a day in the
    order the search filed them, which is best first."""
    return conn.execute(
        "SELECT * FROM external_leads WHERE status = ? ORDER BY found_on DESC, id LIMIT ?",
        (status, limit),
    ).fetchall()


def get_external_lead(conn: sqlite3.Connection, lead_id: int):
    return conn.execute("SELECT * FROM external_leads WHERE id = ?", (lead_id,)).fetchone()


def count_external_leads(conn: sqlite3.Connection, status: str = "new") -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM external_leads WHERE status = ?", (status,)
    ).fetchone()[0]


def external_lead_keys(conn: sqlite3.Connection) -> list[str]:
    return [row[0] for row in conn.execute("SELECT key FROM external_leads ORDER BY key")]


def set_external_lead_status(
    conn: sqlite3.Connection, lead_id: int, status: str, job_id: int | None = None
) -> bool:
    cur = conn.execute(
        "UPDATE external_leads SET status = ?, job_id = COALESCE(?, job_id) WHERE id = ?",
        (status, job_id, lead_id),
    )
    conn.commit()
    return cur.rowcount == 1


def get_state(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO app_state (key, value) VALUES (?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()


def count_matches(
    conn: sqlite3.Connection, query: str | None = None, undecided: bool = False
) -> int:
    """How many jobs fetch_matches would return without a limit."""
    sql = (
        "SELECT COUNT(*) FROM jobs j JOIN companies c ON c.id = j.company_id"
        + _MATCH_WHERE  # nosec B608: a constant clause; values are bound below
    )
    params: list[str] = []
    if query:
        sql += _MATCH_SEARCH
        params = [_like_pattern(query)] * 2
    if undecided:
        sql += _MATCH_UNDECIDED
    return conn.execute(sql, params).fetchone()[0]


def dismiss_job(conn: sqlite3.Connection, job_id: int) -> bool:
    """Mark a job dismissed. Returns False if no such job."""
    cur = conn.execute(
        "UPDATE jobs SET dismissed = 1, dismissed_at = datetime('now') WHERE id = ?",
        (job_id,),
    )
    conn.commit()
    return cur.rowcount > 0


def restore_job(conn: sqlite3.Connection, job_id: int) -> bool:
    """Un-dismiss a job so it reappears in the feed. Returns False if no such job."""
    cur = conn.execute(
        """
        UPDATE jobs SET dismissed = 0, dismissed_at = NULL,
               -- a restored copy stays restored: '' tells the sweep to leave it
               auto_dismissed = CASE WHEN auto_dismissed IS NULL THEN NULL ELSE '' END
        WHERE id = ?
        """,
        (job_id,),
    )
    conn.commit()
    return cur.rowcount > 0


def fetch_copy_candidates(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Feed jobs a sweep may dismiss as a copy of a tracked posting:
    passing gates, not dismissed, never auto-dismissed before, with no
    application of their own and not added by hand. Only the top of the
    description comes back, which is where a scraper's Req line sits."""
    return conn.execute(
        """
        SELECT j.id, j.title, j.url, substr(j.description, 1, 400) AS description,
               c.name AS company
        FROM jobs j JOIN companies c ON c.id = j.company_id
        WHERE j.gate_failed = 0 AND j.dismissed = 0 AND j.auto_dismissed IS NULL
          AND c.ats_type != 'manual'
          AND NOT EXISTS (SELECT 1 FROM applications a WHERE a.job_id = j.id)
        """
    ).fetchall()


def auto_dismiss_jobs(conn: sqlite3.Connection, reasons: list[tuple[int, str]]) -> int:
    """Dismiss jobs on the sweep's behalf, each with its reason. A job
    already dismissed, or restored after an earlier automatic dismissal,
    is left alone. Returns how many were dismissed."""
    done = 0
    for job_id, reason in reasons:
        cur = conn.execute(
            """
            UPDATE jobs SET dismissed = 1, dismissed_at = datetime('now'), auto_dismissed = ?
            WHERE id = ? AND dismissed = 0 AND auto_dismissed IS NULL
            """,
            (reason, job_id),
        )
        done += cur.rowcount
    conn.commit()
    return done


def fetch_dismissed(conn: sqlite3.Connection, limit: int) -> list[sqlite3.Row]:
    """Dismissed jobs, most recently dismissed first.

    Rows dismissed before dismissed_at existed have no timestamp and
    sort last.
    """
    return conn.execute(
        """
        SELECT j.id, j.title, j.location, j.url, j.score, j.gate_failed,
               j.dismissed_at, j.auto_dismissed, c.name AS company
        FROM jobs j JOIN companies c ON c.id = j.company_id
        WHERE j.dismissed = 1
        ORDER BY j.dismissed_at IS NULL, j.dismissed_at DESC, j.id DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()


def fetch_rejected_groups(
    conn: sqlite3.Connection,
    gates: tuple[str, ...],
    company: str | None = None,
    per_gate: int = 100,
) -> list[dict]:
    """Gate-rejected jobs grouped by gate, biggest group first, for auditing.

    Each group is {"gate", "total", "rows"}: the count of rejected jobs whose
    stored reason names that gate, and the first per_gate of them by
    company and title. A job failing several gates is in each of its
    groups. Counting and cutting happen in SQL, so the page never reads
    every rejected row.

    company, if given, is a case-insensitive substring filter on the
    company name ("why don't I see any Stripe jobs?").
    """
    if not gates:
        return []
    # A reason string is "gate: ...; gate: ...", so a gate is named either at
    # the very start or after a "; ".
    names_gate = "(j.gate_reason LIKE ? OR j.gate_reason LIKE ?)"

    def patterns(gate: str) -> list[str]:
        return [f"{gate}: %", f"%; {gate}: %"]

    where = "j.gate_failed = 1"
    filter_params: list[str] = []
    if company:
        where += r" AND c.name LIKE ? ESCAPE '\'"
        filter_params = [_like_pattern(company)]
    sums = ", ".join(f"SUM({names_gate})" for _ in gates)
    totals = conn.execute(
        f"SELECT {sums} FROM jobs j JOIN companies c ON c.id = j.company_id"  # nosec B608: fixed fragments, values bound
        f" WHERE {where}",
        [p for gate in gates for p in patterns(gate)] + filter_params,
    ).fetchone()
    groups = []
    for gate, total in zip(gates, totals):
        if not total:
            continue
        # Companies in name order on the outside and the rejected-jobs index
        # (company, title) inside: rows arrive already sorted, so the read
        # stops at per_gate instead of sorting the whole group.
        rows = conn.execute(
            f"""
            SELECT j.id, j.title, j.location, j.gate_reason, c.name AS company
            FROM companies c CROSS JOIN jobs j ON j.company_id = c.id
            WHERE {where} AND {names_gate}
            ORDER BY c.name, c.id, j.title
            LIMIT ?
            """,  # nosec B608: fixed fragments, values bound
            filter_params + patterns(gate) + [per_gate],
        ).fetchall()
        groups.append({"gate": gate, "total": total, "rows": rows})
    groups.sort(key=lambda group: -group["total"])
    return groups


def create_application(conn: sqlite3.Connection, job_id: int) -> int | None:
    """Track a job: new application in 'considering', plus a 'tracked' event.

    Returns the new application id, or None if the job is already tracked
    (one application per job). Raises sqlite3.IntegrityError for an
    unknown job_id (foreign key).
    """
    existing = conn.execute(
        "SELECT id FROM applications WHERE job_id = ?", (job_id,)
    ).fetchone()
    if existing is not None:
        return None
    cur = conn.execute("INSERT INTO applications (job_id) VALUES (?)", (job_id,))
    app_id = cur.lastrowid
    conn.execute(
        "INSERT INTO events (application_id, type, detail) VALUES (?, 'tracked', 'considering')",
        (app_id,),
    )
    conn.commit()
    return app_id


_APPLICATION_SELECT = """
    SELECT a.id, a.job_id, a.lane, a.resume_version, a.notes, a.next_action,
           a.next_action_due, a.applied_at, a.created_at, a.updated_at,
           j.title, j.url, j.location, j.score, j.score_breakdown,
           j.description, c.name AS company
    FROM applications a
    JOIN jobs j ON j.id = a.job_id
    JOIN companies c ON c.id = j.company_id
"""


def fetch_applications(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """All applications with their job/company, most recently touched first."""
    return conn.execute(
        _APPLICATION_SELECT + "ORDER BY a.updated_at DESC, a.id DESC"
    ).fetchall()


def get_application(conn: sqlite3.Connection, app_id: int) -> sqlite3.Row | None:
    return conn.execute(
        _APPLICATION_SELECT + "WHERE a.id = ?", (app_id,)
    ).fetchone()


def set_resume_version(conn: sqlite3.Connection, app_id: int, version: str) -> bool:
    """Record which resume version an application carries (analytics reads
    it). Returns False if no such application."""
    cur = conn.execute(
        "UPDATE applications SET resume_version = ?, updated_at = datetime('now') WHERE id = ?",
        (version, app_id),
    )
    conn.commit()
    return cur.rowcount > 0


def set_application_lane(conn: sqlite3.Connection, app_id: int, lane: str) -> bool:
    """Move an application to a lane, logging a 'lane_change' event.

    First move into 'applied' stamps applied_at. Returns False if no such
    application; a same-lane move is a no-op (no event).
    """
    row = conn.execute(
        "SELECT lane FROM applications WHERE id = ?", (app_id,)
    ).fetchone()
    if row is None:
        return False
    if lane == row["lane"]:
        return True
    conn.execute(
        """
        UPDATE applications
        SET lane = ?, updated_at = datetime('now'),
            -- localtime: applied_at is a human-facing date; a UTC stamp
            -- can show tomorrow's date for an evening move.
            applied_at = CASE WHEN ? = 'applied' AND applied_at IS NULL
                              THEN date('now', 'localtime') ELSE applied_at END
        WHERE id = ?
        """,
        (lane, lane, app_id),
    )
    conn.execute(
        "INSERT INTO events (application_id, type, detail) VALUES (?, 'lane_change', ?)",
        (app_id, f"{row['lane']} -> {lane}"),
    )
    conn.commit()
    return True


def find_job_by_source(
    conn: sqlite3.Connection, ats_type: str, slug: str, external_id: str
) -> sqlite3.Row | None:
    """The already-scraped job matching an ATS posting, if any."""
    return conn.execute(
        """
        SELECT j.id, j.title, j.gate_failed, j.gate_reason, c.name AS company,
               EXISTS (SELECT 1 FROM applications a WHERE a.job_id = j.id) AS tracked
        FROM jobs j JOIN companies c ON c.id = j.company_id
        WHERE c.ats_type = ? AND c.slug = ? AND j.external_id = ?
        """,
        (ats_type, slug, external_id),
    ).fetchone()


def company_display_name(
    conn: sqlite3.Connection, ats_type: str, slug: str
) -> str | None:
    row = conn.execute(
        "SELECT name FROM companies WHERE ats_type = ? AND slug = ?", (ats_type, slug)
    ).fetchone()
    return row["name"] if row else None


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or "company"


def create_manual_job(
    conn: sqlite3.Connection,
    *,
    company: str,
    title: str,
    url: str | None,
    location: str | None,
    description: str | None,
    score: float | None = None,
    score_breakdown: str | None = None,
) -> int:
    """Insert a hand-entered job and track it (considering lane).

    The company is found-or-created under ats_type 'manual' with
    active=0 so the sweep never touches it. The caller supplies the
    score (db.py stays scoring-free); manual jobs are never gated and
    the matches feed excludes them regardless. Returns the new job id.
    """
    slug = _slugify(company)
    row = conn.execute(
        "SELECT id FROM companies WHERE ats_type = 'manual' AND slug = ?", (slug,)
    ).fetchone()
    if row is not None:
        company_id = row["id"]
    else:
        company_id = conn.execute(
            "INSERT INTO companies (name, ats_type, slug, active) VALUES (?, 'manual', ?, 0)",
            (company, slug),
        ).lastrowid
    job_id = conn.execute(
        """
        INSERT INTO jobs (company_id, external_id, title, url, location,
                          description, gate_failed, score, score_breakdown)
        VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
        """,
        (
            company_id,
            f"manual-{uuid.uuid4().hex[:12]}",
            title,
            url,
            location,
            description,
            score,
            score_breakdown,
        ),
    ).lastrowid
    conn.commit()
    create_application(conn, job_id)
    return job_id


def untrack_application(conn: sqlite3.Connection, app_id: int) -> bool:
    """Delete a considering- or skipped-lane application and its events.

    Reverts the job to plain-match state (the feed's Track button comes
    back). Returns False if no such application. Raises ValueError once
    the card has progressed past those lanes — that history feeds
    analytics, so the card must be moved back first (deliberate two-step).
    """
    row = conn.execute(
        "SELECT lane FROM applications WHERE id = ?", (app_id,)
    ).fetchone()
    if row is None:
        return False
    if row["lane"] not in ("considering", "skipped"):
        raise ValueError(
            f"application {app_id} is in {row['lane']!r}, not considering/skipped"
        )
    conn.execute("DELETE FROM events WHERE application_id = ?", (app_id,))
    conn.execute("DELETE FROM applications WHERE id = ?", (app_id,))
    conn.commit()
    return True


def update_application_details(
    conn: sqlite3.Connection,
    app_id: int,
    *,
    notes: str | None,
    resume_version: str | None,
    next_action: str | None,
    next_action_due: str | None,
    applied_at: str | None,
) -> bool:
    """Overwrite the editable card fields. Returns False if no such application."""
    cur = conn.execute(
        """
        UPDATE applications
        SET notes = ?, resume_version = ?, next_action = ?,
            next_action_due = ?, applied_at = ?, updated_at = datetime('now')
        WHERE id = ?
        """,
        (notes, resume_version, next_action, next_action_due, applied_at, app_id),
    )
    conn.commit()
    return cur.rowcount > 0


def append_application_note(conn: sqlite3.Connection, app_id: int, text: str) -> bool:
    """Append a block of text to an application's notes field.

    For the MCP server: workflow output lands on the tracker card
    without clobbering hand-written notes (blank-line separator).
    Returns False if no such application.
    """
    row = conn.execute(
        "SELECT notes FROM applications WHERE id = ?", (app_id,)
    ).fetchone()
    if row is None:
        return False
    existing = (row["notes"] or "").rstrip()
    combined = f"{existing}\n\n{text}" if existing else text
    conn.execute(
        "UPDATE applications SET notes = ?, updated_at = datetime('now') WHERE id = ?",
        (combined, app_id),
    )
    conn.commit()
    return True


def fetch_analytics_applications(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """One row per application with the job fields analytics.py needs."""
    return conn.execute(
        """
        SELECT a.id, a.lane, a.resume_version, a.applied_at,
               j.score, j.first_seen, j.description
        FROM applications a JOIN jobs j ON j.id = a.job_id
        """
    ).fetchall()


def fetch_lane_changes(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """All lane_change events, oldest first, for deriving stages reached."""
    return conn.execute(
        "SELECT application_id, detail FROM events WHERE type = 'lane_change' ORDER BY id"
    ).fetchall()


def last_sweep_time(conn: sqlite3.Connection) -> str | None:
    """UTC timestamp of the most recent sweep touch, or None before any sweep.

    Every sweep bumps last_seen on each posting still listed, so the max
    across scraped jobs is when the boards were last read. Manual jobs
    are excluded — their last_seen is just their creation time.
    """
    row = conn.execute(
        """
        SELECT MAX(j.last_seen) AS stamp
        FROM jobs j JOIN companies c ON c.id = j.company_id
        WHERE c.ats_type != 'manual'
        """
    ).fetchone()
    return row["stamp"]


def add_email_suggestion(
    conn: sqlite3.Connection,
    *,
    application_id: int,
    msg_uid: str,
    from_addr: str | None,
    subject: str | None,
    received_at: str | None,
    suggested_lane: str | None,
    reason: str,
    body: str | None = None,
    message_id: str | None = None,
    from_name: str | None = None,
    kind: str | None = None,
    evidence: str | None = None,
    status: str = "pending",
) -> bool:
    """Store one inbox suggestion. Returns False if this message was
    already suggested for this application (any status). Automatic
    receipts arrive with status 'accepted': straight into reply history."""
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO email_suggestions
            (application_id, msg_uid, from_addr, subject, received_at,
             suggested_lane, reason, body, message_id, from_name, kind,
             evidence, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (application_id, msg_uid, from_addr, subject, received_at,
         suggested_lane, reason, body, message_id, from_name, kind,
         evidence, status),
    )
    conn.commit()
    return cur.rowcount > 0


def add_ignored_email(
    conn: sqlite3.Connection,
    *,
    msg_uid: str,
    company: str | None,
    from_name: str | None,
    from_addr: str | None,
    subject: str | None,
    received_at: str | None,
    message_id: str | None,
    reason: str,
) -> bool:
    """Record mail filtered out on purpose. False if already recorded."""
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO email_ignored
            (msg_uid, company, from_name, from_addr, subject, received_at,
             message_id, reason)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (msg_uid, company, from_name, from_addr, subject, received_at,
         message_id, reason),
    )
    conn.commit()
    return cur.rowcount > 0


def fetch_ignored_emails(conn: sqlite3.Connection, limit: int = 25) -> list[sqlite3.Row]:
    """Most recent filtered mail, for the tracker's Ignored list."""
    return conn.execute(
        "SELECT * FROM email_ignored ORDER BY received_at DESC, id DESC LIMIT ?",
        (limit,),
    ).fetchall()


def count_ignored_emails(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT count(*) AS n FROM email_ignored").fetchone()["n"]


def known_email_uids(conn: sqlite3.Connection) -> set[str]:
    """Every mail UID already handled, whichever application or list it
    went to. One email belongs to one place, so a known UID is never
    routed again when its application changes lanes."""
    rows = conn.execute(
        "SELECT msg_uid FROM email_suggestions UNION SELECT msg_uid FROM email_ignored"
    ).fetchall()
    return {row["msg_uid"] for row in rows}


def fetch_pending_suggestions(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Pending suggestions, newest mail first, for the tracker cards."""
    return conn.execute(
        """
        SELECT id, application_id, msg_uid, from_addr, from_name, subject,
               received_at, suggested_lane, reason, body, message_id, kind,
               evidence
        FROM email_suggestions WHERE status = 'pending'
        ORDER BY received_at DESC, id DESC
        """
    ).fetchall()


def get_email_suggestion(conn: sqlite3.Connection, sid: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM email_suggestions WHERE id = ?", (sid,)
    ).fetchone()


def fetch_email_activity(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """All non-dismissed suggestions, newest mail first.

    Pending rows are actionable on the tracker card; accepted (and
    lane-less pending) rows double as the application's reply history in
    the details section and modal. Dismissed rows were judged irrelevant
    (newsletters etc.) and stay hidden."""
    return conn.execute(
        """
        SELECT id, application_id, msg_uid, from_addr, from_name, subject,
               received_at, suggested_lane, reason, status, body, message_id,
               kind, evidence
        FROM email_suggestions WHERE status != 'dismissed'
        ORDER BY received_at DESC, id DESC
        """
    ).fetchall()


def set_suggestion_status(conn: sqlite3.Connection, sid: int, status: str) -> bool:
    """Resolve a suggestion (accepted/dismissed). Returns False if no such row."""
    cur = conn.execute(
        "UPDATE email_suggestions SET status = ? WHERE id = ?", (status, sid)
    )
    conn.commit()
    return cur.rowcount > 0


def record_sweep_run(
    conn: sqlite3.Connection,
    *,
    started_at: str,
    companies: int,
    jobs_seen: int,
    jobs_new: int,
    errors: list[str],
    rescore_total: int | None = None,
    rescore_passed: int | None = None,
    rescore_rejected: int | None = None,
) -> int:
    """Log one completed sweep(+rescore). Returns the new row id."""
    cur = conn.execute(
        """
        INSERT INTO sweep_runs (started_at, companies, jobs_seen, jobs_new,
                                errors, rescore_total, rescore_passed, rescore_rejected)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            started_at,
            companies,
            jobs_seen,
            jobs_new,
            json.dumps(errors) if errors else None,
            rescore_total,
            rescore_passed,
            rescore_rejected,
        ),
    )
    conn.commit()
    return cur.lastrowid


def last_sweep_run(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """The most recent recorded sweep run, or None (e.g. pre-feature DB)."""
    return conn.execute(
        "SELECT * FROM sweep_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()


def insert_contact(conn: sqlite3.Connection, **fields) -> int:
    """Insert a contact and return its id. Unknown fields are a bug: raises."""
    unknown = set(fields) - set(_CONTACT_FIELDS)
    if unknown:
        raise ValueError(f"unknown contact fields: {sorted(unknown)}")
    columns = ", ".join(fields)
    marks = ", ".join("?" for _ in fields)
    cur = conn.execute(
        f"INSERT INTO contacts ({columns}) VALUES ({marks})",  # nosec B608: _CONTACT_FIELDS names
        tuple(fields.values()),
    )
    conn.commit()
    return cur.lastrowid


# Contact rows carry the date of the latest outbound interaction, which is
# what the follow-up clock (outreach.follow_up_due) counts from.
_CONTACT_ROW = (
    "contacts.*, (SELECT max(date) FROM interactions"
    " WHERE contact_id = contacts.id AND direction = 'out') AS last_outbound"
)


def get_contact(conn: sqlite3.Connection, contact_id: int) -> sqlite3.Row | None:
    return conn.execute(
        f"SELECT {_CONTACT_ROW} FROM contacts"  # nosec B608: _CONTACT_ROW is a constant
        " WHERE id = ? AND removed_at IS NULL",
        (contact_id,),
    ).fetchone()


def fetch_contacts(
    conn: sqlite3.Connection, include_removed: bool = False
) -> list[sqlite3.Row]:
    """Every contact in the tool. include_removed is for the importer, which
    must recognize removed people so it doesn't add them back."""
    where = "" if include_removed else "WHERE removed_at IS NULL"
    return conn.execute(
        f"SELECT {_CONTACT_ROW} FROM contacts {where} ORDER BY id"  # nosec B608: constants only
    ).fetchall()


def remove_contact(conn: sqlite3.Connection, contact_id: int) -> bool:
    """Take a contact out of every list, count and tool. Reversible by
    clearing removed_at. Returns False if no such contact."""
    cur = conn.execute(
        "UPDATE contacts SET removed_at = datetime('now') "
        "WHERE id = ? AND removed_at IS NULL",
        (contact_id,),
    )
    conn.commit()
    return cur.rowcount > 0


def update_contact(conn: sqlite3.Connection, contact_id: int, **fields) -> bool:
    """Write the given fields. Returns False if no such contact."""
    unknown = set(fields) - set(_CONTACT_FIELDS)
    if unknown:
        raise ValueError(f"unknown contact fields: {sorted(unknown)}")
    if not fields:
        return get_contact(conn, contact_id) is not None
    assignments = ", ".join(f"{name} = ?" for name in fields)
    cur = conn.execute(
        f"UPDATE contacts SET {assignments}, updated_at = datetime('now') "  # nosec B608: _CONTACT_FIELDS names
        "WHERE id = ?",
        (*fields.values(), contact_id),
    )
    conn.commit()
    return cur.rowcount > 0


def add_interaction(
    conn: sqlite3.Connection,
    contact_id: int,
    date: str,
    channel: str,
    direction: str,
    summary: str,
) -> int:
    """Append to the interaction log. Status changes live in outreach.py."""
    cur = conn.execute(
        """
        INSERT INTO interactions (contact_id, date, channel, direction, summary)
        VALUES (?, ?, ?, ?, ?)
        """,
        (contact_id, date, channel, direction, summary),
    )
    conn.commit()
    return cur.lastrowid


def fetch_interactions(
    conn: sqlite3.Connection, contact_id: int | None = None
) -> list[sqlite3.Row]:
    """One contact's log, or every interaction when contact_id is None."""
    if contact_id is None:
        return conn.execute(
            "SELECT * FROM interactions ORDER BY date, id"
        ).fetchall()
    return conn.execute(
        "SELECT * FROM interactions WHERE contact_id = ? ORDER BY date, id",
        (contact_id,),
    ).fetchall()


def seen_contact_mail(conn: sqlite3.Connection) -> set[str]:
    """Message-IDs contact_sync has already handled."""
    rows = conn.execute("SELECT message_id FROM contact_mail").fetchall()
    return {row["message_id"] for row in rows}


def record_contact_mail(
    conn: sqlite3.Connection, message_id: str, contact_id: int | None, outcome: str
) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO contact_mail (message_id, contact_id, outcome) VALUES (?, ?, ?)",
        (message_id, contact_id, outcome),
    )
    conn.commit()


def link_contact_application(
    conn: sqlite3.Connection,
    contact_id: int,
    application_id: int,
    note: str | None = None,
) -> None:
    """Tie a contact to a specific application. Re-linking updates the note."""
    conn.execute(
        """
        INSERT INTO contact_applications (contact_id, application_id, note)
        VALUES (?, ?, ?)
        ON CONFLICT (contact_id, application_id) DO UPDATE SET note = excluded.note
        """,
        (contact_id, application_id, note),
    )
    conn.commit()


def linked_contact_ids(conn: sqlite3.Connection, application_id: int) -> set[int]:
    rows = conn.execute(
        "SELECT contact_id FROM contact_applications WHERE application_id = ?",
        (application_id,),
    ).fetchall()
    return {row["contact_id"] for row in rows}


def fetch_contact_links(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT contact_id, application_id FROM contact_applications"
    ).fetchall()


def fetch_companies(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT id, name FROM companies ORDER BY id").fetchall()


def fetch_open_jobs(
    conn: sqlite3.Connection, company_ids: list[int], contact_id: int
) -> list[sqlite3.Row]:
    """Jobs at these companies that a referral could still be tied to, newest first.

    gate_failed = 0 is the feed's own test, so the user's locations, excluded
    titles and delisted postings all apply. Dismissed jobs and jobs already
    linked to this contact are left out.
    """
    if not company_ids:
        return []
    marks = ", ".join("?" for _ in company_ids)
    return conn.execute(
        f"""
        SELECT j.id, j.title, j.location, j.url, j.description, j.score,
               j.first_seen, c.name AS company
        FROM jobs j JOIN companies c ON c.id = j.company_id
        WHERE j.company_id IN ({marks}) AND j.gate_failed = 0 AND j.dismissed = 0
          AND NOT EXISTS (
              SELECT 1 FROM applications a
              JOIN contact_applications ca ON ca.application_id = a.id
              WHERE a.job_id = j.id AND ca.contact_id = ?
          )
        ORDER BY j.first_seen DESC, j.id
        """,  # nosec B608: marks is only "?" placeholders, one per id
        (*company_ids, contact_id),
    ).fetchall()


# --- daily schedule ---------------------------------------------------------


def log_block(
    conn: sqlite3.Connection, day: str, block_key: str, note: str | None, source: str
) -> None:
    """Mark a block done for a day. A second mark keeps the row and appends the note."""
    conn.execute(
        """
        INSERT INTO day_log (day, block_key, note, source) VALUES (?, ?, ?, ?)
        ON CONFLICT(day, block_key) DO UPDATE SET
            note = CASE
                WHEN excluded.note IS NULL OR excluded.note = '' THEN day_log.note
                WHEN day_log.note IS NULL OR day_log.note = '' THEN excluded.note
                ELSE day_log.note || char(10) || excluded.note
            END,
            source = excluded.source
        """,
        (day, block_key, note or None, source),
    )
    conn.commit()


def clear_block(conn: sqlite3.Connection, day: str, block_key: str) -> bool:
    cur = conn.execute(
        "DELETE FROM day_log WHERE day = ? AND block_key = ?", (day, block_key)
    )
    conn.commit()
    return cur.rowcount > 0


def fetch_day_logs(conn: sqlite3.Connection, start: str, end: str) -> list[sqlite3.Row]:
    """Check-offs for days start..end inclusive (ISO dates)."""
    return conn.execute(
        "SELECT day, block_key, note, source FROM day_log"
        " WHERE day BETWEEN ? AND ? ORDER BY day, id",
        (start, end),
    ).fetchall()


def excuse_day(conn: sqlite3.Connection, day: str, reason: str, source: str) -> None:
    """Excuse a whole day (travel, sick). Re-excusing replaces the reason."""
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("an excused day needs a reason")
    conn.execute(
        "INSERT INTO day_excused (day, reason, source) VALUES (?, ?, ?)"
        " ON CONFLICT(day) DO UPDATE SET reason = excluded.reason, source = excluded.source",
        (day, reason, source),
    )
    conn.commit()


def clear_excuse(conn: sqlite3.Connection, day: str) -> bool:
    cur = conn.execute("DELETE FROM day_excused WHERE day = ?", (day,))
    conn.commit()
    return cur.rowcount > 0


def fetch_excused(conn: sqlite3.Connection, start: str, end: str) -> dict[str, str]:
    """{day: reason} for excused days in start..end inclusive."""
    return {
        row["day"]: row["reason"]
        for row in conn.execute(
            "SELECT day, reason FROM day_excused WHERE day BETWEEN ? AND ?", (start, end)
        )
    }


def fetch_schedule_activity(conn: sqlite3.Connection, start: str, end: str) -> dict:
    """What the tracker and contacts saw happen on each day in start..end.

    Timestamps stored in UTC (events, jobs.dismissed_at, sweep_runs) are read
    in local time so a 9 PM lane move lands on the right day. interactions.date
    is already a local date. Every row carries its day so schedule.py can
    bucket them without touching the database.
    """
    lane_moves = conn.execute(
        """
        SELECT date(e.occurred_at, 'localtime') AS day, e.application_id, e.detail,
               time(e.occurred_at, 'localtime') AS at, j.title, c.name AS company
        FROM events e
        JOIN applications a ON a.id = e.application_id
        JOIN jobs j ON j.id = a.job_id
        JOIN companies c ON c.id = j.company_id
        WHERE e.type IN ('lane_change', 'tracked')
          AND date(e.occurred_at, 'localtime') BETWEEN ? AND ?
        ORDER BY e.id
        """,
        (start, end),
    ).fetchall()
    dismissed = conn.execute(
        """
        SELECT date(dismissed_at, 'localtime') AS day, COUNT(*) AS n
        FROM jobs WHERE dismissed = 1 AND dismissed_at IS NOT NULL
          -- a sweep's own dismissals aren't the day's triage work
          AND COALESCE(auto_dismissed, '') = ''
          AND date(dismissed_at, 'localtime') BETWEEN ? AND ?
        GROUP BY 1
        """,
        (start, end),
    ).fetchall()
    interactions = conn.execute(
        """
        SELECT i.date AS day, i.direction, i.channel, i.summary, i.contact_id,
               c.name, c.company, c.track,
               (c.date_contacted = i.date) AS first_touch
        FROM interactions i JOIN contacts c ON c.id = i.contact_id
        WHERE i.date BETWEEN ? AND ? AND c.removed_at IS NULL
        ORDER BY i.date, i.id
        """,
        (start, end),
    ).fetchall()
    sweeps = conn.execute(
        """
        SELECT date(finished_at, 'localtime') AS day, time(finished_at, 'localtime') AS at
        FROM sweep_runs WHERE date(finished_at, 'localtime') BETWEEN ? AND ?
        ORDER BY id
        """,
        (start, end),
    ).fetchall()
    return {
        "lane_moves": [dict(r) for r in lane_moves],
        "dismissed": {r["day"]: r["n"] for r in dismissed},
        "interactions": [dict(r) for r in interactions],
        "sweeps": [dict(r) for r in sweeps],
    }


def table_names(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return sorted(row["name"] for row in rows)


# --- recommendations --------------------------------------------------------


def fetch_recommend_candidates(conn: sqlite3.Connection, min_score: float) -> list[sqlite3.Row]:
    """Undecided feed jobs at or above the bar, with what the screens read."""
    sql = """
        SELECT j.id, j.title, j.location, j.url, j.description, j.score,
               j.first_seen, j.last_seen, j.fit_verdict, c.name AS company
        FROM jobs j JOIN companies c ON c.id = j.company_id
        """ + _MATCH_WHERE + _MATCH_UNDECIDED  # nosec B608: constant clauses; values are bound
    sql += " AND j.score >= ? ORDER BY j.score DESC, j.id"
    return conn.execute(sql, (min_score,)).fetchall()


def fetch_application_roles(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every tracked application as company, title and lane, for the
    recommendation screens. since is when it was applied to, else when
    it last moved."""
    return conn.execute(
        """
        SELECT a.id, a.job_id, a.lane, COALESCE(a.applied_at, a.updated_at) AS since,
               a.applied_at, j.title, j.url, c.name AS company
        FROM applications a
        JOIN jobs j ON j.id = a.job_id JOIN companies c ON c.id = j.company_id
        ORDER BY a.id DESC
        """
    ).fetchall()


def sweep_run(conn: sqlite3.Connection, run_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM sweep_runs WHERE id = ?", (run_id,)).fetchone()


def previous_sweep_finish(conn: sqlite3.Connection, run_id: int) -> str | None:
    """When the run before this one finished, or None for the first run."""
    row = conn.execute(
        "SELECT finished_at FROM sweep_runs WHERE id < ? ORDER BY id DESC LIMIT 1", (run_id,)
    ).fetchone()
    return row["finished_at"] if row else None


def replace_recommendations(conn: sqlite3.Connection, run_id: int, rows: list[dict]) -> None:
    """Store one run's list, replacing whatever the run had before (a
    re-screen after a second opinion rebuilds the latest run's list)."""
    conn.execute("DELETE FROM recommendations WHERE sweep_run_id = ?", (run_id,))
    conn.executemany(
        """
        INSERT INTO recommendations
            (sweep_run_id, job_id, decision, rank, score, reason, caveats, is_new)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (run_id, r["job_id"], r["decision"], r["rank"], r["score"], r["reason"],
             json.dumps(r["caveats"]) if r.get("caveats") else None, int(bool(r.get("is_new"))))
            for r in rows
        ],
    )
    conn.commit()


def latest_recommendation_run(conn: sqlite3.Connection) -> int | None:
    """The newest sweep run, if a list was built for it (a run with
    nothing to list still has its held rows or none at all, so this is
    the newest run id that has any row)."""
    row = conn.execute("SELECT MAX(sweep_run_id) AS run FROM recommendations").fetchone()
    return row["run"]


def fetch_recommendation_runs(conn: sqlite3.Connection, limit: int) -> list[sqlite3.Row]:
    """Recent runs that have a list, newest first, with how many each put forward."""
    return conn.execute(
        """
        SELECT s.id, s.started_at, s.finished_at,
               SUM(r.decision = 'recommend') AS recommended, SUM(r.decision = 'hold') AS held
        FROM recommendations r JOIN sweep_runs s ON s.id = r.sweep_run_id
        GROUP BY s.id ORDER BY s.id DESC LIMIT ?
        """,
        (limit,),
    ).fetchall()


def fetch_recommendations(conn: sqlite3.Connection, run_id: int) -> list[sqlite3.Row]:
    """One run's rows, recommended first by rank, then held by score, each
    with the job as it stands now (tracked lane, dismissed, delisted)."""
    return conn.execute(
        """
        SELECT r.job_id, r.decision, r.rank, r.score, r.reason, r.caveats, r.is_new,
               j.title, j.location, j.url, j.fit_verdict, j.dismissed, j.gate_failed,
               j.gate_reason, j.last_seen, c.name AS company,
               (SELECT a.lane FROM applications a WHERE a.job_id = j.id) AS tracked,
               (SELECT a.id FROM applications a WHERE a.job_id = j.id) AS app_id
        FROM recommendations r
        JOIN jobs j ON j.id = r.job_id JOIN companies c ON c.id = j.company_id
        WHERE r.sweep_run_id = ?
        ORDER BY r.decision = 'hold', r.rank, r.score DESC, r.job_id
        """,
        (run_id,),
    ).fetchall()


def fetch_stage_job(conn: sqlite3.Connection, job_id: int) -> sqlite3.Row | None:
    """What staging needs to know about one job before it tracks it."""
    return conn.execute(
        """
        SELECT j.id, j.title, j.url, j.external_id, j.last_seen, j.dismissed,
               j.gate_failed, j.gate_reason, c.name AS company, c.ats_type, c.slug,
               (SELECT a.id FROM applications a WHERE a.job_id = j.id) AS app_id
        FROM jobs j JOIN companies c ON c.id = j.company_id WHERE j.id = ?
        """,
        (job_id,),
    ).fetchone()
