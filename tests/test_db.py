import sqlite3

import pytest

import db


@pytest.fixture
def conn(tmp_path):
    conn = db.get_connection(tmp_path / "test.db")
    db.init_db(conn)
    yield conn
    conn.close()


def test_schema_creates_all_tables(conn):
    assert db.table_names(conn) == [
        "app_state", "applications", "companies", "contact_applications", "contact_mail", "contacts",
        "day_excused", "day_log", "email_ignored", "email_suggestions", "events", "external_leads", "interactions", "jobs",
        "recommendations",
        "sweep_runs",
    ]


def test_init_db_is_idempotent(conn):
    db.init_db(conn)
    assert db.table_names(conn) == [
        "app_state", "applications", "companies", "contact_applications", "contact_mail", "contacts",
        "day_excused", "day_log", "email_ignored", "email_suggestions", "events", "external_leads", "interactions", "jobs",
        "recommendations",
        "sweep_runs",
    ]


def test_job_dedupe_key(conn):
    conn.execute(
        "INSERT INTO companies (name, ats_type, slug) VALUES ('Example', 'greenhouse', 'example')"
    )
    conn.execute(
        "INSERT INTO jobs (company_id, external_id, title) VALUES (1, 'ext-1', 'Engineer')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO jobs (company_id, external_id, title) VALUES (1, 'ext-1', 'Engineer dup')"
        )


def test_foreign_keys_enforced(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO jobs (company_id, external_id, title) VALUES (999, 'ext-1', 'Orphan')"
        )


def test_fetch_open_application_companies(conn):
    conn.executemany(
        "INSERT INTO companies (name, ats_type, slug) VALUES (?, 'greenhouse', ?)",
        [("Acme", "acme"), ("Globex", "globex"), ("Initech", "initech")],
    )
    conn.executemany(
        "INSERT INTO jobs (company_id, external_id, title) VALUES (?, ?, 'Engineer')",
        [(1, "a-1"), (2, "g-1"), (3, "i-1")],
    )
    conn.executemany(
        "INSERT INTO applications (job_id, lane) VALUES (?, ?)",
        [(1, "applied"), (2, "rejected"), (3, "skipped")],
    )
    assert db.fetch_open_application_companies(conn) == ["Acme"]
    # A second application in an open lane revives a closed company.
    conn.execute("INSERT INTO jobs (company_id, external_id, title) VALUES (2, 'g-2', 'Engineer')")
    conn.execute("INSERT INTO applications (job_id, lane) VALUES (4, 'considering')")
    assert sorted(db.fetch_open_application_companies(conn)) == ["Acme", "Globex"]


def test_application_lane_constraint(conn):
    conn.execute(
        "INSERT INTO companies (name, ats_type, slug) VALUES ('Example', 'greenhouse', 'example')"
    )
    conn.execute(
        "INSERT INTO jobs (company_id, external_id, title) VALUES (1, 'ext-1', 'Engineer')"
    )
    conn.execute("INSERT INTO applications (job_id) VALUES (1)")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO applications (job_id, lane) VALUES (1, 'daydreaming')")


def test_applications_check_migration_to_ready_lanes(tmp_path):
    """A DB created with the pre-'ready' CHECK gets rebuilt in place; rows
    in the dropped screening/ghosted lanes map to their nearest survivor."""
    path = tmp_path / "old.db"
    conn = db.get_connection(path)
    conn.executescript("""
        CREATE TABLE companies (id INTEGER PRIMARY KEY, name TEXT NOT NULL,
            ats_type TEXT NOT NULL, slug TEXT NOT NULL, active INTEGER DEFAULT 1,
            created_at TEXT DEFAULT (datetime('now')));
        CREATE TABLE applications (
            id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL,
            lane TEXT NOT NULL DEFAULT 'considering' CHECK (lane IN
                ('considering', 'applied', 'screening', 'interviewing',
                 'offer', 'rejected', 'ghosted')),
            resume_version TEXT, notes TEXT, next_action TEXT,
            next_action_due TEXT, applied_at TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now')));
        INSERT INTO applications (id, job_id, lane, notes) VALUES (7, 1, 'applied', 'n');
        INSERT INTO applications (id, job_id, lane) VALUES (8, 1, 'screening');
        INSERT INTO applications (id, job_id, lane) VALUES (9, 1, 'ghosted');
    """)
    conn.commit()
    db.init_db(conn)
    # Rows survived with their ids; dropped lanes mapped, new lanes legal.
    row = conn.execute("SELECT * FROM applications WHERE id = 7").fetchone()
    assert row["lane"] == "applied" and row["notes"] == "n"
    assert conn.execute(
        "SELECT lane FROM applications WHERE id = 8"
    ).fetchone()["lane"] == "interviewing"
    assert conn.execute(
        "SELECT lane FROM applications WHERE id = 9"
    ).fetchone()["lane"] == "rejected"
    conn.execute("UPDATE applications SET lane = 'ready' WHERE id = 7")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE applications SET lane = 'ghosted' WHERE id = 7")
    conn.commit()
    conn.close()


def _contact(conn, **overrides):
    fields = {"name": "Pat Doe", "company": "Acme Corp", "track": "agency",
              "source": "research", **overrides}
    return db.insert_contact(conn, **fields)


def test_contact_round_trip_allows_firm_only_rows(conn):
    contact_id = _contact(conn, name=None, company="Globex")
    row = db.get_contact(conn, contact_id)
    assert row["name"] is None
    assert row["company"] == "Globex"
    assert row["status"] == "Not started"


def test_contact_email_is_unique_ignoring_case(conn):
    _contact(conn, email="Pat@Example.com")
    with pytest.raises(sqlite3.IntegrityError):
        _contact(conn, email="pat@example.com")


def test_contacts_without_email_do_not_collide(conn):
    _contact(conn, name="Pat Doe")
    _contact(conn, name="Sam Roe")
    assert len(db.fetch_contacts(conn)) == 2


def test_contact_enums_match_the_schema(conn):
    for status in db.CONTACT_STATUSES:
        _contact(conn, status=status)
    for track in db.CONTACT_TRACKS:
        _contact(conn, track=track)
    for priority in db.CONTACT_PRIORITIES:
        _contact(conn, priority=priority)
    for source in db.CONTACT_SOURCES:
        _contact(conn, source=source)
    with pytest.raises(sqlite3.IntegrityError):
        _contact(conn, status="Ghosted")


def test_contact_writes_reject_unknown_fields(conn):
    contact_id = _contact(conn)
    with pytest.raises(ValueError):
        db.update_contact(conn, contact_id, nonsense="x")
    with pytest.raises(ValueError):
        db.insert_contact(conn, track="agency", source="research", nonsense="x")


def test_update_contact_reports_missing_row(conn):
    assert db.update_contact(conn, 999, notes="x") is False
    contact_id = _contact(conn)
    assert db.update_contact(conn, contact_id, notes="x") is True
    assert db.get_contact(conn, contact_id)["notes"] == "x"


def test_interactions_list_in_date_order(conn):
    contact_id = _contact(conn)
    other = _contact(conn, name="Sam Roe")
    db.add_interaction(conn, contact_id, "2026-03-05", "email", "in", "Reply")
    db.add_interaction(conn, contact_id, "2026-03-02", "email", "out", "First")
    db.add_interaction(conn, other, "2026-03-03", "call", "out", "Call")
    assert [r["summary"] for r in db.fetch_interactions(conn, contact_id)] == [
        "First", "Reply",
    ]
    assert len(db.fetch_interactions(conn)) == 3


def test_link_contact_application_updates_note(conn):
    contact_id = _contact(conn)
    conn.execute(
        "INSERT INTO companies (name, ats_type, slug) VALUES ('Acme', 'greenhouse', 'acme')"
    )
    job_id = conn.execute(
        "INSERT INTO jobs (company_id, external_id, title) VALUES (1, 'x', 'Engineer')"
    ).lastrowid
    app_id = db.create_application(conn, job_id)
    db.link_contact_application(conn, contact_id, app_id, "first")
    db.link_contact_application(conn, contact_id, app_id, "second")
    rows = conn.execute("SELECT note FROM contact_applications").fetchall()
    assert [r["note"] for r in rows] == ["second"]


def test_removed_contact_leaves_every_read(conn):
    keep = _contact(conn, name="Sam Roe")
    gone = _contact(conn)
    assert db.remove_contact(conn, gone) is True
    assert [r["id"] for r in db.fetch_contacts(conn)] == [keep]
    assert db.get_contact(conn, gone) is None
    assert len(db.fetch_contacts(conn, include_removed=True)) == 2


def test_remove_contact_reports_missing_row(conn):
    assert db.remove_contact(conn, 999) is False
    contact_id = _contact(conn)
    db.remove_contact(conn, contact_id)
    assert db.remove_contact(conn, contact_id) is False


def test_removed_contacts_email_can_be_added_again(conn):
    db.remove_contact(conn, _contact(conn, email="pat@example.com"))
    _contact(conn, email="PAT@example.com")
    assert len(db.fetch_contacts(conn)) == 1


OLD_CONTACTS_TABLE = """
CREATE TABLE contacts (
    id INTEGER PRIMARY KEY, name TEXT, company TEXT, email TEXT, linkedin_url TEXT,
    track TEXT NOT NULL CHECK (track IN
        ('agency', 'company_recruiter', 'referral', 'platform')),
    kind_detail TEXT, priority TEXT, nyc_relevance TEXT, ask TEXT,
    status TEXT NOT NULL DEFAULT 'Not started', date_contacted TEXT,
    last_reply TEXT, next_step TEXT, notes TEXT, source TEXT NOT NULL,
    peer_history TEXT, verify_flag TEXT, gmail_draft_id TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX contacts_email_unique ON contacts (lower(email))
    WHERE email IS NOT NULL;
"""


@pytest.fixture
def old_contacts_db(tmp_path):
    """A DB as it looked before the mentor track, with linked rows."""
    conn = db.get_connection(tmp_path / "old.db")
    db.init_db(conn)
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("DROP TABLE contacts")
    conn.executescript(OLD_CONTACTS_TABLE)
    conn.execute(
        """
        INSERT INTO contacts (id, name, company, email, track, source, peer_history)
        VALUES (7, 'Pat Doe', 'Acme', 'pat@example.com', 'referral', 'peer_list', 'History')
        """
    )
    conn.execute(
        "INSERT INTO companies (name, ats_type, slug) VALUES ('Acme', 'greenhouse', 'acme')"
    )
    job_id = conn.execute(
        "INSERT INTO jobs (company_id, external_id, title) VALUES (1, 'x', 'Engineer')"
    ).lastrowid
    conn.commit()
    conn.execute("PRAGMA foreign_keys = ON")
    app_id = db.create_application(conn, job_id)
    db.add_interaction(conn, 7, "2026-03-02", "email", "out", "Hello")
    db.link_contact_application(conn, 7, app_id, "Submitted")
    yield conn
    conn.close()


def test_contacts_migration_keeps_rows_and_their_links(old_contacts_db):
    conn = old_contacts_db
    db.init_db(conn)
    row = db.get_contact(conn, 7)
    assert row["name"] == "Pat Doe"
    assert row["peer_history"] == "History"
    assert row["removed_at"] is None
    assert [i["summary"] for i in db.fetch_interactions(conn, 7)] == ["Hello"]
    assert conn.execute("SELECT note FROM contact_applications").fetchone()["note"] == "Submitted"
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_contacts_migration_allows_the_new_track_and_keeps_rules(old_contacts_db):
    conn = old_contacts_db
    db.init_db(conn)
    db.update_contact(conn, 7, track="mentor")
    assert db.get_contact(conn, 7)["track"] == "mentor"
    with pytest.raises(sqlite3.IntegrityError):
        db.update_contact(conn, 7, track="nonsense")
    with pytest.raises(sqlite3.IntegrityError):
        _contact(conn, email="PAT@example.com")


def test_contacts_migration_adds_the_standing_referral_flag(old_contacts_db):
    db.init_db(old_contacts_db)
    assert db.get_contact(old_contacts_db, 7)["standing_referral"] == 0


def test_location_is_added_to_an_existing_contacts_table(conn):
    conn.execute("ALTER TABLE contacts DROP COLUMN location")
    contact_id = _contact(conn)
    db.init_db(conn)
    assert db.get_contact(conn, contact_id)["location"] is None
    db.update_contact(conn, contact_id, location="NY")
    assert db.get_contact(conn, contact_id)["location"] == "NY"


def test_new_message_is_added_to_an_existing_contacts_table(conn):
    conn.execute("ALTER TABLE contacts DROP COLUMN new_message")
    contact_id = _contact(conn)
    db.init_db(conn)
    assert db.get_contact(conn, contact_id)["new_message"] is None


def test_contact_mail_records_each_message_once(conn):
    db.record_contact_mail(conn, "<a@x>", None, "skipped")
    db.record_contact_mail(conn, "<a@x>", 5, "log")
    assert db.seen_contact_mail(conn) == {"<a@x>"}


def test_flag_is_added_to_a_table_that_already_has_the_mentor_track(conn):
    conn.execute("ALTER TABLE contacts DROP COLUMN standing_referral")
    contact_id = _contact(conn)
    db.init_db(conn)
    assert db.get_contact(conn, contact_id)["standing_referral"] == 0
    db.update_contact(conn, contact_id, standing_referral=1)
    assert db.get_contact(conn, contact_id)["standing_referral"] == 1


def test_contacts_migration_runs_once(old_contacts_db):
    conn = old_contacts_db
    db.init_db(conn)
    db.remove_contact(conn, 7)
    db.init_db(conn)
    assert db.get_contact(conn, 7) is None


def test_old_email_suggestions_table_gains_the_new_columns(tmp_path):
    # A database from before the sender/kind/evidence columns and the
    # ignored-mail table: existing rows stay and read as NULL.
    conn = db.get_connection(tmp_path / "old.db")
    db.init_db(conn)
    conn.execute("DROP TABLE email_ignored")
    for col in ("from_name", "kind", "evidence"):
        conn.execute(f"ALTER TABLE email_suggestions DROP COLUMN {col}")
    conn.execute("INSERT INTO companies (id, name, ats_type, slug) VALUES (1, 'Acme', 'greenhouse', 'a')")
    conn.execute("INSERT INTO jobs (id, company_id, external_id, title) VALUES (1, 1, 'j', 'Engineer')")
    app_id = db.create_application(conn, 1)
    conn.execute(
        "INSERT INTO email_suggestions (application_id, msg_uid, reason) VALUES (?, '5', 'old')",
        (app_id,),
    )
    conn.commit()

    db.init_db(conn)

    row = db.get_email_suggestion(conn, 1)
    assert row["reason"] == "old"
    assert row["kind"] is None and row["evidence"] is None and row["from_name"] is None
    assert db.count_ignored_emails(conn) == 0
    assert db.known_email_uids(conn) == {"5"}
    conn.close()


def test_known_email_uids_covers_suggestions_and_ignored(conn):
    conn.execute("INSERT INTO companies (id, name, ats_type, slug) VALUES (1, 'Acme', 'greenhouse', 'a')")
    conn.execute("INSERT INTO jobs (id, company_id, external_id, title) VALUES (1, 1, 'j', 'Engineer')")
    app_id = db.create_application(conn, 1)
    db.add_email_suggestion(
        conn, application_id=app_id, msg_uid="1", from_addr=None, subject=None,
        received_at=None, suggested_lane=None, reason="r",
    )
    kept = dict(company="Acme", from_name=None, from_addr=None, subject=None,
                received_at=None, message_id=None, reason="r")
    assert db.add_ignored_email(conn, msg_uid="2", **kept) is True
    assert db.add_ignored_email(conn, msg_uid="2", **kept) is False
    assert db.known_email_uids(conn) == {"1", "2"}


def _reject(conn, company_id, title, reason, location="Austin, TX"):
    conn.execute(
        """INSERT INTO jobs (company_id, external_id, title, location,
                             gate_failed, gate_reason, description)
           VALUES (?, ?, ?, ?, 1, ?, 'long text')""",
        (company_id, title, title, location, reason),
    )


def _two_companies(conn):
    conn.execute(
        "INSERT INTO companies (id, name, ats_type, slug) VALUES"
        " (1, 'Globex', 'lever', 'globex'), (2, 'Acme', 'ashby', 'acme')"
    )


GATES = ("excluded-title", "location", "delisted")


def test_rejected_groups_count_and_cut_in_sql(conn):
    _two_companies(conn)
    _reject(conn, 1, "Zeta", "location: 'Paris' matches none; delisted: gone 9 days")
    _reject(conn, 1, "Alpha", "delisted: gone 4 days")
    _reject(conn, 2, "Manager", "excluded-title: title contains 'manager'; delisted: gone 3 days")
    conn.execute(
        "INSERT INTO jobs (company_id, external_id, title, gate_failed) VALUES (2, 'ok', 'Passing', 0)"
    )
    groups = db.fetch_rejected_groups(conn, GATES, per_gate=2)
    assert [(g["gate"], g["total"]) for g in groups] == [
        ("delisted", 3), ("excluded-title", 1), ("location", 1),
    ]
    delisted = groups[0]
    # Cut to per_gate, in company then title order; the total is the full count.
    assert [(r["company"], r["title"]) for r in delisted["rows"]] == [
        ("Acme", "Manager"), ("Globex", "Alpha"),
    ]


def test_rejected_groups_gate_name_inside_a_reason_is_not_a_gate(conn):
    _two_companies(conn)
    # "delisted" appears in the text, but never as a reason's opening name.
    _reject(conn, 1, "Odd", "location: 'Remote; not delisted: x' matches none")
    groups = db.fetch_rejected_groups(conn, GATES)
    assert [(g["gate"], g["total"]) for g in groups] == [("location", 1)]


def test_rejected_groups_company_filter(conn):
    _two_companies(conn)
    _reject(conn, 1, "One", "delisted: gone 4 days")
    _reject(conn, 2, "Two", "delisted: gone 4 days")
    groups = db.fetch_rejected_groups(conn, GATES, "ACM")
    assert groups[0]["total"] == 1
    assert [r["title"] for r in groups[0]["rows"]] == ["Two"]
    assert db.fetch_rejected_groups(conn, GATES, "nonesuch") == []
    # A literal % in the filter is not a wildcard.
    assert db.fetch_rejected_groups(conn, GATES, "%") == []


def test_rejected_read_stays_on_its_indexes(conn):
    # Without the jobs index this read walks every job row, descriptions
    # included (14 seconds on the real database); without the company-name
    # index each gate's first rows need the whole group sorted.
    _two_companies(conn)
    _reject(conn, 1, "One", "delisted: gone 4 days")
    plan = _plan_of(conn, lambda: db.fetch_rejected_groups(conn, GATES))
    assert "COVERING INDEX idx_jobs_rejected" in plan
    assert "idx_companies_name" in plan
    assert "SCAN j USING INDEX" not in plan and "SCAN jobs" not in plan
    assert "TEMP B-TREE FOR ORDER BY" not in plan


def _plan_of(conn, call) -> str:
    ran = []
    conn.set_trace_callback(ran.append)
    call()
    conn.set_trace_callback(None)
    return " | ".join(
        row["detail"]
        for statement in ran
        for row in conn.execute("EXPLAIN QUERY PLAN " + statement).fetchall()
    )


def test_dismissed_reads_stay_on_their_index(conn):
    # A handful of jobs are dismissed; without the index both reads walked
    # every job row (about 1.5 seconds each on the real database, and the
    # Schedule tab asks every 60 seconds).
    assert "idx_jobs_dismissed" in _plan_of(conn, lambda: db.fetch_dismissed(conn, 10))
    plan = _plan_of(
        conn, lambda: db.fetch_schedule_activity(conn, "2026-01-01", "2026-01-07")
    )
    assert "idx_jobs_dismissed" in plan
    assert "SCAN jobs" not in plan


def test_tracked_lookup_uses_the_applications_index(conn):
    plan = _plan_of(conn, lambda: db.count_matches(conn, undecided=True))
    assert "idx_applications_job" in plan


def test_enable_wal_switches_the_file_and_is_repeatable(tmp_path):
    path = tmp_path / "wal.db"
    conn = db.get_connection(path)
    assert db.enable_wal(conn) == "wal"
    assert db.enable_wal(conn) == "wal"
    db.init_db(conn)
    conn.close()
    again = db.get_connection(path)
    assert again.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    again.close()


def test_wal_lets_a_reader_read_while_a_writer_holds_the_database(tmp_path):
    path = tmp_path / "wal.db"
    writer = db.get_connection(path)
    db.enable_wal(writer)
    db.init_db(writer)
    writer.execute("INSERT INTO companies (name, ats_type, slug) VALUES ('Acme', 'greenhouse', 'acme')")
    writer.commit()
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT INTO companies (name, ats_type, slug) VALUES ('Globex', 'lever', 'globex')")
    reader = db.get_connection(path, read_only=True)
    assert reader.execute("SELECT COUNT(*) FROM companies").fetchone()[0] == 1
    reader.close()
    writer.commit()
    writer.close()


def test_connections_wait_longer_than_sqlites_default_on_a_lock(tmp_path):
    conn = db.get_connection(tmp_path / "t.db")
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == db.BUSY_TIMEOUT_SECONDS * 1000
    conn.close()


def _trim_job(conn, company_id, ext, *, seen, description="Long posting text."):
    conn.execute(
        "INSERT INTO jobs (company_id, external_id, title, description, last_seen)"
        " VALUES (?, ?, 'Software Engineer', ?, datetime('now', ?))",
        (company_id, ext, description, seen),
    )
    return conn.execute("SELECT last_insert_rowid()").fetchone()[0]


def test_trim_old_descriptions_blanks_only_long_unseen_untracked_postings(conn):
    conn.execute("INSERT INTO companies (name, ats_type, slug) VALUES ('Acme', 'greenhouse', 'acme')")
    conn.execute("INSERT INTO companies (name, ats_type, slug) VALUES ('Globex', 'manual', 'globex')")
    board, manual = (r[0] for r in conn.execute("SELECT id FROM companies ORDER BY id"))
    old = _trim_job(conn, board, "old", seen="-45 days")
    recent = _trim_job(conn, board, "recent", seen="-5 days")
    tracked = _trim_job(conn, board, "tracked", seen="-45 days")
    judged = _trim_job(conn, board, "judged", seen="-45 days")
    by_hand = _trim_job(conn, manual, "hand", seen="-45 days")
    db.create_application(conn, tracked)
    conn.execute("UPDATE jobs SET fit_verdict = 'skip', fit_note = 'n' WHERE id = ?", (judged,))
    conn.commit()

    assert db.trim_old_descriptions(conn, 30) == 1
    text = dict(conn.execute("SELECT id, description FROM jobs").fetchall())
    assert text[old] is None
    assert all(text[j] == "Long posting text." for j in (recent, tracked, judged, by_hand))
    assert db.trim_old_descriptions(conn, 30) == 0  # nothing left to do


def test_trim_old_descriptions_is_off_at_zero(conn):
    conn.execute("INSERT INTO companies (name, ats_type, slug) VALUES ('Acme', 'greenhouse', 'acme')")
    job = _trim_job(conn, 1, "old", seen="-400 days")
    conn.commit()
    assert db.trim_old_descriptions(conn, 0) == 0
    assert conn.execute("SELECT description FROM jobs WHERE id = ?", (job,)).fetchone()[0]


def test_refresh_statistics_records_table_sizes(conn):
    _two_companies(conn)
    _reject(conn, 1, "One", "delisted: gone 4 days")
    conn.commit()
    db.refresh_statistics(conn)
    measured = {
        row["tbl"] for row in conn.execute("SELECT DISTINCT tbl FROM sqlite_stat1")
    }
    assert {"jobs", "companies"} <= measured
    db.refresh_statistics(conn)  # safe to run again
