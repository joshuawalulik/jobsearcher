"""Route tests for the Phase 3 UI, via TestClient over a tmp SQLite DB.

The get_db dependency is overridden to open per-request connections to
a seeded tmp database; profile-touching routes get a tmp copy of the
real profile.yaml via monkeypatching app.PROFILE_PATH.
"""

import json
import re
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app as app_module
import db
import profile_io
from app import app, get_db

REAL_PROFILE = Path(__file__).parent.parent / "config" / "profile.yaml"

BREAKDOWN = {
    "score": 42.5,
    "subtotal": 50,
    "seniority": "mid",
    "components": [
        {"reason": "title matches target 'Software Engineer'", "points": 30},
        {"reason": "required keyword 'react'", "points": 5},
        {"reason": "negative keyword 'php'", "points": -10},
    ],
    "multipliers": [{"reason": "sparse description x0.85", "factor": 0.85}],
}


def seed(conn: sqlite3.Connection) -> dict[str, int]:
    conn.execute(
        "INSERT INTO companies (id, name, ats_type, slug) VALUES (1, 'Acme', 'greenhouse', 'acme')"
    )
    jobs = {
        "match": (
            "Software Engineer, Payments",
            "New York, NY",
            42.5,
            json.dumps(BREAKDOWN),
            0,
            None,
            0,
        ),
        "dismissed": ("Fullstack Engineer DISMISSED-ROW", "New York, NY", 60.0, "{}", 0, None, 1),
        "rejected": (
            "Engineering Manager REJECTED-ROW",
            "San Francisco",
            None,
            None,
            1,
            "excluded-title: title contains 'manager'; "
            "location: 'San Francisco' matches none of allowed_locations",
            0,
        ),
        # A location containing "; " must not split into a bogus gate group.
        "rejected_semicolon": (
            "Backend Engineer SEMICOLON-ROW",
            "Remote - EU; Dublin, Ireland",
            None,
            None,
            1,
            "location: 'Remote - EU; Dublin, Ireland' matches none of allowed_locations",
            0,
        ),
    }
    ids = {}
    for key, (title, location, score, breakdown, failed, reason, dismissed) in jobs.items():
        cur = conn.execute(
            """INSERT INTO jobs (company_id, external_id, title, location, description,
               url, score, score_breakdown, gate_failed, gate_reason, dismissed)
               VALUES (1, ?, ?, ?, 'react and typescript all day', 'https://example.com/job',
                       ?, ?, ?, ?, ?)""",
            (key, title, location, score, breakdown, failed, reason, dismissed),
        )
        ids[key] = cur.lastrowid
    conn.commit()
    return ids


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    conn = db.get_connection(db_path)
    db.init_db(conn)
    client = TestClient(app, base_url="http://localhost")
    client.job_ids = seed(conn)
    client.db = conn

    def override():
        request_conn = db.get_connection(db_path, check_same_thread=False)
        try:
            yield request_conn
        finally:
            request_conn.close()

    app.dependency_overrides[get_db] = override
    profile_path = tmp_path / "profile.yaml"
    shutil.copy(REAL_PROFILE, profile_path)
    monkeypatch.setattr(app_module, "PROFILE_PATH", profile_path)
    yield client
    app.dependency_overrides.clear()
    conn.close()


def test_feed_shows_matches_with_breakdown(client):
    page = client.get("/").text
    assert "Software Engineer, Payments" in page
    assert "DISMISSED-ROW" not in page
    assert "REJECTED-ROW" not in page
    # Rows stay light: the full reasons load into the report on click.
    assert "sparse description x0.85" not in page
    job_id = int(re.search(r'id="job-(\d+)"', page).group(1))
    report = client.get(f"/jobs/{job_id}/detail").text
    assert "Why ranked here" in report
    assert "title matches target &#39;Software Engineer&#39;" in report
    assert "+5" in report and "-10" in report
    assert "sparse description x0.85" in report
    assert "42.5" in report


def test_job_detail_unknown_job_404s(client):
    assert client.get("/jobs/999999/detail").status_code == 404


def test_score_strip_buckets_points_on_one_ramp():
    strip = app_module.score_strip({"components": [
        {"category": "title", "points": 20},
        {"category": "required", "points": 30},
        {"category": "preferred", "points": 10},
        {"category": "negative", "points": -5},
        {"category": "experience", "points": -3},
    ]})
    assert (strip["title"], strip["required"], strip["preferred"], strip["penalty"]) == (20, 30, 10, 8)
    assert strip["widths"]["required"] == 30  # 1 point is 1% of the track


def test_score_strip_never_overflows_the_track():
    strip = app_module.score_strip({"components": [
        {"category": "required", "points": 150},
        {"category": "title", "points": 50},
    ]})
    assert sum(strip["widths"].values()) == 100


def test_score_strip_skips_breakdowns_without_categories():
    assert app_module.score_strip(BREAKDOWN) is None
    assert app_module.score_strip(None) is None


@pytest.mark.parametrize("hour, minute, expected", [
    (7, 0, "8:30 AM"), (8, 30, "4:30 PM"), (12, 0, "4:30 PM"), (18, 40, "8:30 AM"),
])
def test_next_sweep_label(hour, minute, expected):
    now = datetime(2026, 11, 5, hour, minute)
    assert app_module.next_sweep_label(now) == expected


def test_dismiss_removes_job(client):
    job_id = client.job_ids["match"]
    assert client.post(f"/jobs/{job_id}/dismiss").status_code == 200
    row = client.db.execute("SELECT dismissed FROM jobs WHERE id = ?", (job_id,)).fetchone()
    assert row["dismissed"] == 1
    assert "Software Engineer, Payments" not in client.get("/").text


def test_dismiss_unknown_job_404s(client):
    assert client.post("/jobs/999999/dismiss").status_code == 404


def test_rescore_reruns_scoring_and_returns_feed(client):
    page = client.post("/rescore").text
    assert "Rescored 4 jobs" in page
    # Real gates now judge the fixtures: the manager posting stays rejected,
    # the NYC engineer stays in the feed with a freshly computed breakdown.
    assert "Software Engineer, Payments" in page
    assert "REJECTED-ROW" not in page
    row = client.db.execute(
        "SELECT gate_reason FROM jobs WHERE id = ?", (client.job_ids["rejected"],)
    ).fetchone()
    assert "excluded-title" in row["gate_reason"]


def test_rejected_view_groups_by_gate(client):
    page = client.get("/rejected").text
    assert "excluded-title" in page
    assert "location" in page
    assert "REJECTED-ROW" in page
    assert "title contains &#39;manager&#39;" in page
    # The "; " inside the location stays one reason under the location gate.
    assert "SEMICOLON-ROW" in page
    assert "<strong>Dublin" not in page


def test_profile_editor_renders_current_values(client):
    page = client.get("/profile").text
    assert "max_posting_age_days" in page
    assert "recruiter" in page  # excluded title keyword in textarea
    assert "FanDuel | greenhouse | fanduel" in page  # watchlist textarea
    assert "Save &amp; re-score" in page


def _form_from_profile(path: Path) -> dict[str, str]:
    doc = profile_io.load_round_trip(path)
    form = {}
    for field, kind in profile_io.FIELDS.items():
        value = profile_io.get_value(doc, field)
        if kind == "list":
            form[field] = "\n".join(value)
        elif kind == "companies":
            form[field] = "\n".join(
                f"{e['name']} | {e['ats']} | {e['slug']}" for e in value
            )
        elif kind == "bool":
            if value:
                form[field] = "on"
        else:
            form[field] = str(value)
    return form


def test_profile_save_writes_yaml_and_rescores(client, tmp_path):
    profile_path = tmp_path / "profile.yaml"
    form = _form_from_profile(profile_path)
    form["gates.max_posting_age_days"] = "45"

    page = client.post("/profile", data=form).text
    assert "Saved." in page
    assert "Rescored 4 jobs" in page
    text = profile_path.read_text()
    assert "max_posting_age_days: 45" in text
    assert "# US-remote only" in text  # comments survive the save


def test_profile_save_rejects_bad_input(client, tmp_path):
    profile_path = tmp_path / "profile.yaml"
    original = profile_path.read_text()
    form = _form_from_profile(profile_path)
    form["scoring.title_match_weight"] = "not-a-number"

    response = client.post("/profile", data=form)
    assert response.status_code == 422
    assert "not a number" in response.text
    assert profile_path.read_text() == original  # nothing written


def test_health(client):
    body = client.get("/health").json()
    assert body["status"] == "ok"
    assert "jobs" in body["tables"]


def test_rejected_company_filter(client):
    client.db.execute(
        "INSERT INTO companies (id, name, ats_type, slug) VALUES (2, 'Beta Corp', 'lever', 'beta')"
    )
    client.db.execute(
        """INSERT INTO jobs (company_id, external_id, title, location, gate_failed,
           gate_reason, dismissed)
           VALUES (2, 'b1', 'Staff Engineer BETA-ROW', 'Austin, TX', 1,
                   "excluded-title: title contains 'staff'", 0)"""
    )
    client.db.commit()
    # Full page with ?q= filters, case-insensitively.
    page = client.get("/rejected", params={"q": "beta"}).text
    assert "BETA-ROW" in page
    assert "REJECTED-ROW" not in page
    # HTMX partial does the same and auto-opens groups.
    partial = client.get("/rejected/groups", params={"q": "BETA"}).text
    assert "BETA-ROW" in partial and "<details" in partial and "open" in partial
    # Unfiltered still shows both companies.
    both = client.get("/rejected").text
    assert "BETA-ROW" in both and "REJECTED-ROW" in both


def test_rejected_filter_no_hits_message(client):
    page = client.get("/rejected/groups", params={"q": "nonesuch"}).text
    assert "No rejections from companies matching" in page


def test_feed_shows_last_sweep_stamp(client):
    page = client.get("/").text
    assert "Swept " in page
    assert "min ago" in page  # seeded last_seen is datetime('now')
    # No recorded runs yet (pre-feature DB): stamp works without counts.
    assert "passed gates" not in page


def test_no_sweep_stamp_on_empty_db(client):
    client.db.execute("DELETE FROM jobs")
    client.db.commit()
    assert "Boards last swept" not in client.get("/").text


def test_sweep_button_sweeps_rescores_and_reports(client, monkeypatch):
    from scrapers import sweep as sweep_module

    monkeypatch.setattr(
        sweep_module, "run",
        lambda conn, profile: {
            "companies": 2, "seen": 7, "new": 3,
            "errors": ["Beta: board not found — check slug 'beta'"],
        },
    )
    page = client.post("/sweep").text
    assert "Swept 2 companies: 7 jobs (3 new), 1 error" in page
    assert "Rescored 4 jobs" in page  # the rescore ran for real over the seed
    # The out-of-band stamp update carries the run summary and its errors.
    assert 'hx-swap-oob="true"' in page
    assert "3 new from 2 companies" in page
    assert "board not found" in page

    # The run was recorded and shows on a fresh page load too.
    home = client.get("/").text
    assert "3 new from 2 companies" in home
    assert "1 sweep error" in home


def test_feed_has_sweep_button(client):
    page = client.get("/").text
    assert 'hx-post="/sweep"' in page


def test_short_date_shows_the_year_only_when_it_differs():
    this_year = datetime.now().year
    assert app_module.short_date(f"{this_year}-11-04 10:00:00") == "Nov 4"
    assert app_module.short_date(f"{this_year - 1}-01-28") == f"Jan 28, {this_year - 1}"
    assert app_module.short_date(None) == ""


def test_startup_waits_for_a_locked_database(tmp_path, monkeypatch):
    # A rescore holding the write lock used to kill the worker at startup,
    # leaving the reloader holding the port with nothing behind it.
    calls = []

    def init_db(conn):
        calls.append(conn)
        if len(calls) < 3:
            raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "get_connection", lambda: sqlite3.connect(tmp_path / "t.db"))
    monkeypatch.setattr(db, "init_db", init_db)
    slept = []
    app_module.init_db_when_free(wait_seconds=60, retry_seconds=2, sleep=slept.append)
    assert len(calls) == 3
    assert slept == [2, 2]


def test_startup_gives_up_after_the_wait_and_on_other_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "get_connection", lambda: sqlite3.connect(tmp_path / "t.db"))

    def locked(conn):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "init_db", locked)
    with pytest.raises(sqlite3.OperationalError):
        app_module.init_db_when_free(wait_seconds=0, sleep=lambda s: None)

    def broken(conn):
        raise sqlite3.OperationalError("no such table: jobs")

    slept = []
    monkeypatch.setattr(db, "init_db", broken)
    with pytest.raises(sqlite3.OperationalError):
        app_module.init_db_when_free(wait_seconds=60, sleep=slept.append)
    assert slept == []


def test_rejected_view_gives_a_snoozed_company_its_own_group(client):
    client.db.execute(
        """INSERT INTO jobs (company_id, external_id, title, location, gate_failed,
           gate_reason, dismissed)
           VALUES (1, 'sn1', 'Engineer SNOOZED-ROW', 'Austin, TX', 1,
                   "location: 'Austin, TX' matches none of allowed_locations; company snoozed: Acme", 0)"""
    )
    client.db.commit()
    page = client.get("/rejected").text
    assert "<strong>company snoozed</strong>" in page
    assert '<td class="reason">company snoozed: Acme</td>' in page
    # Under location the row shows only the location reason.
    assert "allowed_locations; company snoozed" not in page


# --- the already-tracked flag on feed rows ------------------------------------


def _add_job(conn, title, url, score=40.0, company_id=1):
    cur = conn.execute(
        """INSERT INTO jobs (company_id, external_id, title, location, description, url,
           score, score_breakdown, gate_failed, dismissed)
           VALUES (?, ?, ?, 'New York, NY', 'react', ?, ?, '{}', 0, 0)""",
        (company_id, url, title, url, score),
    )
    conn.commit()
    return cur.lastrowid


def test_a_repost_of_an_applied_role_is_flagged_and_keeps_its_place(client):
    first = _add_job(client.db, "Backend Engineer", "https://example.com/a/1", 30.0)
    repost = _add_job(client.db, "Backend  engineer", "https://example.com/a/2", 30.0)
    other = _add_job(client.db, "Data Engineer", "https://example.com/a/3", 29.0)
    before = client.get("/feed").text
    assert "pill twin" not in before
    app_id = db.create_application(client.db, first)
    db.set_application_lane(client.db, app_id, "applied")
    client.db.execute("UPDATE applications SET applied_at = '2026-03-04' WHERE id = ?", (app_id,))
    client.db.commit()
    after = client.get("/feed?view=all").text
    row = after.split(f'id="job-{repost}"')[1].split("</article>")[0]
    assert "Same role: applied Mar 4" in row
    assert f"Same role as application {app_id}" in row  # the full reason, on hover
    assert "pill twin" not in after.split(f'id="job-{other}"')[1].split("</article>")[0]
    # The tracked row shows its lane, not a flag about itself.
    assert "pill twin" not in after.split(f'id="job-{first}"')[1].split("</article>")[0]
    # A flag, never a ranking change: the repost is still listed, above the lower score.
    assert after.index(f'id="job-{repost}"') < after.index(f'id="job-{other}"')


def test_a_second_copy_of_a_tracked_posting_is_flagged_by_its_link(client):
    tracked = _add_job(client.db, "Software Engineer", "https://example.com/jobs/R0123456")
    copy = _add_job(client.db, "Engineer, Wallet", "https://example.com/jobs/R0123456/")
    app_id = db.create_application(client.db, tracked)
    row = client.get("/feed").text.split(f'id="job-{copy}"')[1].split("</article>")[0]
    assert "Same posting: considering" in row
    report = client.get(f"/jobs/{copy}/detail").text
    assert "Already on the tracker" in report
    assert f"Same posting as application {app_id} (considering): the link matches" in report


def test_the_report_of_an_ordinary_job_has_no_tracker_note(client):
    job_id = _add_job(client.db, "Platform Engineer", "https://example.com/p/9")
    assert "Already on the tracker" not in client.get(f"/jobs/{job_id}/detail").text
