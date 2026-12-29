"""Recommendations end to end: built after a sweep, shown on Matches, staged on a click."""

import json
import sqlite3
from datetime import date
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

import app as app_module
import autosweep
import db
import demo
import fit_notes
import mcp_server
import recommend_run
from app import app, get_db
from scrapers import common

DEMO_PROFILE = Path(__file__).parent.parent / "config" / "profile.demo.yaml"
TODAY = date(2026, 3, 9)
BODY = "Build product features in React and TypeScript. 3+ years of experience. Pay $150,000 - $180,000."


@pytest.fixture
def profile():
    cfg = yaml.safe_load(DEMO_PROFILE.read_text())
    cfg["recommend"].update(min_score=40, max_per_run=2)
    cfg["outreach"]["snoozed_companies"] = []
    return cfg


def add_job(conn, key, title, score, *, company_id=1, description=BODY, seen="2026-03-09 13:31:00",
            first="2026-03-01 13:31:00", fit=None, gate_failed=0):
    cur = conn.execute(
        """INSERT INTO jobs (company_id, external_id, title, location, url, description, score,
                             gate_failed, dismissed, first_seen, last_seen, fit_verdict)
           VALUES (?, ?, ?, 'New York, NY', ?, ?, ?, ?, 0, ?, ?, ?)""",
        (company_id, key, title, f"https://example.com/{key}", description, score,
         gate_failed, first, seen, fit),
    )
    return cur.lastrowid


def add_run(conn, started="2026-03-09 13:30:00", finished="2026-03-09 13:38:00") -> int:
    cur = conn.execute(
        """INSERT INTO sweep_runs (started_at, finished_at, companies, jobs_seen, jobs_new)
           VALUES (?, ?, 2, 10, 1)""", (started, finished))
    conn.commit()
    return cur.lastrowid


class Conn(sqlite3.Connection):
    """A connection that can carry its file's path for the tests that reopen it."""


@pytest.fixture
def conn(tmp_path):
    path = tmp_path / "test.db"
    connection = sqlite3.connect(path, factory=Conn)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.path = path
    db.init_db(connection)
    connection.executescript("""
        INSERT INTO companies (id, name, ats_type, slug) VALUES
            (1, 'Acme', 'greenhouse', 'acme'), (2, 'Globex', 'ashby', 'globex'),
            (3, 'Initech', 'eightfold', 'initech'), (4, 'Hand Added', 'manual', 'hand-added');
    """)
    yield connection
    connection.close()


@pytest.fixture
def listed(conn, profile):
    """A run whose list is: Globex 70 and Acme 60 recommended, Acme 55 past
    the cap, a senior title and a skip opinion held, one under the bar."""
    ids = {
        "top": add_job(conn, "g1", "Full Stack Engineer", 70.0, company_id=2,
                       first="2026-03-09 13:31:00"),
        "second": add_job(conn, "a1", "Software Engineer", 60.0),
        "third": add_job(conn, "a2", "Frontend Engineer", 55.0),
        "senior": add_job(conn, "a3", "Senior Software Engineer", 80.0),
        "skipped": add_job(conn, "a4", "Backend Engineer", 65.0, fit="skip"),
        "low": add_job(conn, "a5", "Platform Engineer", 20.0),
    }
    add_run(conn, "2026-03-08 13:30:00", "2026-03-08 13:38:00")
    run_id = add_run(conn)
    summary = recommend_run.build(conn, profile, run_id, today=TODAY)
    return {"ids": ids, "run_id": run_id, "summary": summary}


# --- build -----------------------------------------------------------------


def test_build_stores_the_list_with_reasons_and_counts(conn, listed):
    assert listed["summary"] == {
        "run_id": listed["run_id"], "recommended": 2, "new": 1, "held": 2,
        "over_cap": 1, "no_opinion": 2,
    }
    rows = [dict(r) for r in db.fetch_recommendations(conn, listed["run_id"])]
    ids = listed["ids"]
    assert [(r["job_id"], r["decision"], r["rank"], r["is_new"]) for r in rows] == [
        (ids["top"], "recommend", 1, 1), (ids["second"], "recommend", 2, 0),
        (ids["senior"], "hold", None, 0), (ids["skipped"], "hold", None, 0),
    ]
    assert rows[0]["reason"] == "scored 70 (bar 40) and passed every screen"
    assert rows[2]["reason"] == "title says 'senior'"
    assert rows[3]["reason"] == "second opinion on file says skip"


def test_summary_line_reads_plainly(listed):
    assert recommend_run.format_summary(listed["summary"]) == (
        "Recommended 2 jobs (1 new since the last run); held back 2, "
        "1 more passed but are past the cap. 2 listed with no second opinion yet."
    )
    assert "switched off" in recommend_run.format_summary(None)


def test_tracked_dismissed_manual_and_gate_failed_jobs_are_never_candidates(conn, profile):
    tracked = add_job(conn, "t", "Software Engineer", 90.0)
    db.create_application(conn, tracked)
    dismissed = add_job(conn, "d", "Data Engineer", 90.0)
    db.dismiss_job(conn, dismissed)
    add_job(conn, "m", "Web Engineer", 90.0, company_id=4)
    add_job(conn, "x", "Systems Engineer", 90.0, gate_failed=1)
    keep = add_job(conn, "k", "Frontend Engineer", 50.0, company_id=2)
    run_id = add_run(conn)
    recommend_run.build(conn, profile, run_id, today=TODAY)
    rows = db.fetch_recommendations(conn, run_id)
    assert [r["job_id"] for r in rows if r["decision"] == "recommend"] == [keep]
    # The tracked Acme application shows on nothing here: Globex is another company.
    assert json.loads(rows[0]["caveats"] or "[]") == []


def test_build_again_replaces_the_runs_list(conn, profile, listed):
    db.save_fit_note(conn, listed["ids"]["top"], "skip", "Python-first role.")
    summary = recommend_run.rebuild_latest(conn, profile, today=TODAY)
    assert summary["run_id"] == listed["run_id"] and summary["recommended"] == 2
    recommended = [r["job_id"] for r in db.fetch_recommendations(conn, listed["run_id"])
                   if r["decision"] == "recommend"]
    assert recommended == [listed["ids"]["second"], listed["ids"]["third"]]


def test_switched_off_builds_nothing(conn, profile):
    profile["recommend"]["enabled"] = False
    add_job(conn, "a", "Software Engineer", 60.0)
    assert recommend_run.build(conn, profile, add_run(conn), today=TODAY) is None
    assert db.latest_recommendation_run(conn) is None


def test_building_never_changes_a_score_or_the_feed_order(conn, profile):
    for i, score in enumerate((70.0, 60.0, 50.0, 45.0)):
        add_job(conn, f"j{i}", f"Engineer {i}", score, fit="skip" if i == 0 else None)
    before = [(r["id"], r["score"]) for r in db.fetch_matches(conn)]
    recommend_run.build(conn, profile, add_run(conn), today=TODAY)
    assert [(r["id"], r["score"]) for r in db.fetch_matches(conn)] == before


def test_rebuild_latest_follows_a_newer_sweep_run(conn, profile, listed):
    newer = add_run(conn, "2026-03-09 21:30:00", "2026-03-09 21:38:00")
    assert recommend_run.rebuild_latest(conn, profile, today=TODAY)["run_id"] == newer


# --- the sweep step ----------------------------------------------------------


def _fake_sweep(monkeypatch, conn):
    monkeypatch.setattr(autosweep.sweep, "run", lambda c, p: {
        "companies": 2, "seen": 3, "new": 1, "errors": []})
    monkeypatch.setattr(autosweep, "rescore_all", lambda c, p, now: {
        "total": 3, "passed": 3, "rejected": 0, "rejections_by_gate": {}})


def test_sweep_and_rescore_builds_the_runs_list(conn, profile, monkeypatch):
    add_job(conn, "a", "Software Engineer", 60.0, seen="2999-01-01 00:00:00")
    _fake_sweep(monkeypatch, conn)
    summary = autosweep.sweep_and_rescore(conn, profile)
    assert summary["recommend"]["recommended"] == 1
    assert db.latest_recommendation_run(conn) == db.last_sweep_run(conn)["id"]


def test_a_failure_in_the_step_never_fails_the_sweep(conn, profile, monkeypatch, capsys):
    _fake_sweep(monkeypatch, conn)

    def boom(*args, **kwargs):
        raise RuntimeError("rules broke")

    monkeypatch.setattr(recommend_run, "build", boom)
    summary = autosweep.sweep_and_rescore(conn, profile)
    assert summary["recommend"] is None and summary["sweep"]["seen"] == 3
    assert "Recommendations failed: rules broke" in capsys.readouterr().out
    assert db.last_sweep_run(conn) is not None


# --- second opinions ---------------------------------------------------------


def test_recommended_jobs_lead_the_fit_queue(conn, profile, listed):
    ids = listed["ids"]
    rows = fit_notes.queue(conn, 3, profile)
    assert [r["id"] for r in rows] == [ids["top"], ids["second"], ids["senior"]]
    assert rows[0]["recommended"] and "recommended" not in rows[2]
    only = fit_notes.queue(conn, None, profile, recommended_only=True)
    assert [r["id"] for r in only] == [ids["top"], ids["second"]]


def test_saving_an_opinion_from_the_cli_rescreens_the_list(conn, profile, listed, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("Python-first role, no React."))
    assert fit_notes.main(["save", str(listed["ids"]["top"]), "skip"],
                          db_path=conn.path, profile=profile) == 0
    out = capsys.readouterr().out
    assert "saved: job" in out and "Recommended 2 jobs" in out
    waiting = [r["job_id"] for r in recommend_run.needs_opinion(conn)]
    assert waiting == [listed["ids"]["second"], listed["ids"]["third"]]


def test_list_recommended_says_when_nothing_waits(conn, profile, capsys):
    assert fit_notes.main(["list", "--recommended"], db_path=conn.path, profile=profile) == 0
    assert "every job on the latest recommendation list has an opinion" in capsys.readouterr().out


# --- staging -----------------------------------------------------------------


def _no_network(job, profile):
    raise AssertionError("the board must not be asked for a job the latest sweep saw")


def test_stage_tracks_and_writes_the_role_folder(conn, profile, listed, tmp_path):
    job_id = listed["ids"]["second"]
    info = recommend_run.stage(conn, profile, job_id, root=tmp_path / "Applications",
                               fetch=_no_network)
    lane = conn.execute("SELECT lane FROM applications WHERE id = ?", (info["app_id"],)).fetchone()[0]
    assert lane == "considering" and not info["already"]
    text = (info["folder"] / f"job_{info['app_id']}.md").read_text()
    assert "Software Engineer — Acme" in text and BODY in text
    assert info["folder"].parent.name == "Acme"


def test_stage_again_reuses_the_application(conn, profile, listed, tmp_path):
    job_id = listed["ids"]["second"]
    first = recommend_run.stage(conn, profile, job_id, root=tmp_path, fetch=_no_network)
    again = recommend_run.stage(conn, profile, job_id, root=tmp_path, fetch=_no_network)
    assert again["already"] and again["app_id"] == first["app_id"]


def _stale(conn, job_id):
    conn.execute("UPDATE jobs SET last_seen = '2026-03-08 13:31:00' WHERE id = ?", (job_id,))
    conn.commit()


def test_a_posting_the_latest_sweep_missed_is_asked_of_its_board(conn, profile, listed, tmp_path):
    job_id = listed["ids"]["second"]
    _stale(conn, job_id)
    asked = []

    def gone(job, cfg):
        asked.append((job["ats_type"], job["slug"], job["external_id"]))
        return None

    with pytest.raises(recommend_run.Refused, match="its board no longer lists it"):
        recommend_run.stage(conn, profile, job_id, root=tmp_path / "Applications", fetch=gone)
    assert asked == [("greenhouse", "acme", "a1")]
    assert conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == 0
    assert not (tmp_path / "Applications").exists()

    info = recommend_run.stage(conn, profile, job_id, root=tmp_path / "Applications",
                               fetch=lambda job, cfg: {"title": "Software Engineer"})
    assert info["app_id"]


def test_an_unreachable_board_or_one_that_cant_be_asked_refuses(conn, profile, listed, tmp_path):
    job_id = listed["ids"]["second"]
    _stale(conn, job_id)

    def down(job, cfg):
        raise common.FetchError("timed out")

    with pytest.raises(recommend_run.Refused, match="couldn't be reached to confirm"):
        recommend_run.stage(conn, profile, job_id, root=tmp_path, fetch=down)
    with pytest.raises(recommend_run.Refused, match="can't be asked from here"):
        recommend_run.stage(conn, profile, job_id, root=tmp_path, fetch=None)
    swept_as_search = add_job(conn, "e1", "Software Engineer II", 60.0, company_id=3,
                              seen="2026-03-08 13:31:00")
    with pytest.raises(recommend_run.Refused, match="can't be asked from here"):
        recommend_run.stage(conn, profile, swept_as_search, root=tmp_path, fetch=_no_network)


def test_stage_refuses_unknown_dismissed_and_gate_failed_jobs(conn, profile, listed, tmp_path):
    with pytest.raises(recommend_run.Refused, match="no job with id 9999"):
        recommend_run.stage(conn, profile, 9999, root=tmp_path, fetch=_no_network)
    job_id = listed["ids"]["second"]
    db.dismiss_job(conn, job_id)
    with pytest.raises(recommend_run.Refused, match="was dismissed"):
        recommend_run.stage(conn, profile, job_id, root=tmp_path, fetch=_no_network)
    other = listed["ids"]["top"]
    conn.execute("UPDATE jobs SET gate_failed = 1, gate_reason = 'delisted: gone' WHERE id = ?", (other,))
    conn.commit()
    with pytest.raises(recommend_run.Refused, match="no longer passes the gates: delisted: gone"):
        recommend_run.stage(conn, profile, other, root=tmp_path, fetch=_no_network)


def test_an_unwritable_folder_is_a_refusal_not_a_crash(conn, profile, listed, tmp_path):
    blocker = tmp_path / "Applications"
    blocker.write_text("a file where the folder should be")
    with pytest.raises(recommend_run.Refused, match="role folder couldn't be written"):
        recommend_run.stage(conn, profile, listed["ids"]["second"], root=blocker, fetch=_no_network)


def test_stage_all_stages_open_rows_and_reports_refusals(conn, profile, listed, tmp_path):
    ids = listed["ids"]
    _stale(conn, ids["top"])
    result = recommend_run.stage_all(conn, profile, root=tmp_path, fetch=lambda job, cfg: None)
    assert result["staged"] == [ids["second"]]
    assert list(result["refused"]) == [ids["top"]]
    statuses = {r["job_id"]: r["status"] for r in recommend_run.listing(conn)["recommended"]}
    assert statuses == {ids["top"]: "open", ids["second"]: "staged"}


def test_listing_shows_live_status_and_history(conn, listed):
    ids = listed["ids"]
    db.dismiss_job(conn, ids["top"])
    latest = recommend_run.listing(conn)
    assert latest["is_latest"] and [r["status"] for r in latest["recommended"]] == ["dismissed", "open"]
    assert [r["id"] for r in latest["runs"]] == [listed["run_id"]]
    assert recommend_run.listing(conn, 9999) is None


# --- the page ----------------------------------------------------------------


@pytest.fixture
def client(conn, profile, listed, tmp_path, monkeypatch):
    profile["workflow"]["home"] = str(tmp_path / "home")
    path = tmp_path / "profile.yaml"
    path.write_text(yaml.safe_dump(profile))
    monkeypatch.setattr(app_module, "PROFILE_PATH", path)

    def override():
        request_conn = db.get_connection(conn.path, check_same_thread=False)
        try:
            yield request_conn
        finally:
            request_conn.close()

    app.dependency_overrides[get_db] = override
    test_client = TestClient(app, base_url="http://localhost")
    test_client.ids, test_client.home = listed["ids"], tmp_path / "home"
    yield test_client
    app.dependency_overrides.clear()


def test_matches_shows_the_block_with_reasons_and_buttons(client):
    page = client.get("/").text
    assert "Recommended from the latest sweep" in page
    assert "2 to apply to · 2 held back" in page
    assert "scored 70 (bar 40) and passed every screen" in page
    assert "title says &#39;senior&#39;" in page
    assert f'hx-post="/recommended/{client.ids["top"]}/stage"' in page
    assert "Stage all 2" in page and "No opinion yet" in page and ">New<" in page


def test_every_button_in_a_row_names_its_own_target(client):
    block = client.get("/recommended").text
    for chunk in block.split("<button")[1:]:
        assert 'hx-target="#recommended"' in chunk.split(">")[0]


def test_stage_click_tracks_writes_the_folder_and_updates_the_block(client, conn):
    job_id = client.ids["second"]
    response = client.post(f"/recommended/{job_id}/stage")
    assert response.status_code == 200
    assert json.loads(response.headers["HX-Trigger"]) == {"jobStaged": [job_id]}
    assert 'class="tracked considering"' in response.text
    assert f'/recommended/{job_id}/stage' not in response.text
    app_id = conn.execute("SELECT id FROM applications WHERE job_id = ?", (job_id,)).fetchone()[0]
    assert (client.home / "Applications" / "Acme" / "Software Engineer" / f"job_{app_id}.md").exists()


def test_stage_refusal_is_a_plain_reason_the_toast_can_show(client, conn):
    job_id = client.ids["second"]
    conn.execute("UPDATE jobs SET gate_failed = 1, gate_reason = 'delisted: gone' WHERE id = ?", (job_id,))
    conn.commit()
    response = client.post(f"/recommended/{job_id}/stage")
    assert response.status_code == 409
    assert response.headers["content-type"].startswith("text/plain")
    assert "no longer passes the gates" in response.text


def test_stage_all_and_dismiss_from_the_block(client, conn):
    top = client.ids["top"]
    response = client.post(f"/recommended/{top}/dismiss")
    assert json.loads(response.headers["HX-Trigger"]) == {"jobDismissed": top}
    assert "Dismissed" in response.text
    assert conn.execute("SELECT dismissed FROM jobs WHERE id = ?", (top,)).fetchone()[0] == 1
    response = client.post("/recommended/stage-all")
    assert "Staged 1 job into Considering." in response.text
    assert json.loads(response.headers["HX-Trigger"]) == {"jobStaged": [client.ids["second"]]}
    assert client.post("/recommended/9999/dismiss").status_code == 404


def test_an_earlier_runs_list_is_kept_as_history(client, conn, profile):
    newer = add_run(conn, "2026-03-09 21:30:00", "2026-03-09 21:38:00")
    recommend_run.build(conn, profile, newer, today=TODAY)
    older = client.get(f"/recommended?run={newer - 1}").text
    assert "Recommended from an earlier sweep" in older and "Back to latest" in older
    assert "Stage all" not in older
    assert "Earlier sweeps" in client.get("/recommended").text


def test_no_list_yet_renders_an_empty_block(conn, tmp_path):
    conn.execute("DELETE FROM recommendations")
    conn.commit()

    def override():
        request_conn = db.get_connection(conn.path, check_same_thread=False)
        try:
            yield request_conn
        finally:
            request_conn.close()

    app.dependency_overrides[get_db] = override
    try:
        block = TestClient(app, base_url="http://localhost").get("/recommended").text
    finally:
        app.dependency_overrides.clear()
    assert 'id="recommended"' in block and "Recommended from" not in block


def test_demo_stage_tracks_without_a_folder_or_a_board_call(monkeypatch):
    monkeypatch.setattr(demo, "ENABLED", True)
    assert app_module._stage_args() == {"root": None, "fetch": None}


def test_stage_with_no_root_only_tracks(conn, profile, listed):
    info = recommend_run.stage(conn, profile, listed["ids"]["second"], root=None, fetch=None)
    assert info["app_id"] and info["folder"] is None


# --- the connector -----------------------------------------------------------


def test_connector_lists_the_latest_run_read_only(conn, listed, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", conn.path)
    result = mcp_server.list_recommendations()
    assert result["run"]["id"] == listed["run_id"]
    assert [r["job_id"] for r in result["recommended"]] == [listed["ids"]["top"], listed["ids"]["second"]]
    assert result["recommended"][0]["status"] == "open"
    assert result["held"][0]["reason"] == "title says 'senior'"
    assert conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == 0


# --- second copies and caps read the tracker's own rows ----------------------


def test_a_board_copy_of_a_hand_added_job_is_held_by_its_req_number(conn, profile):
    run = add_run(conn)
    conn.execute(
        """INSERT INTO jobs (id, company_id, external_id, title, url, description, score, gate_failed, dismissed)
           VALUES (900, 4, 'manual-1', 'Software Engineer (Payments, Backend)',
                   'https://hand.example/job/Software-Engineer_R0139261-1', ?, 47, 0, 0)""", (BODY,))
    conn.execute("INSERT INTO applications (job_id, lane, applied_at) VALUES (900, 'applied', '2026-03-01')")
    copy = add_job(conn, "copy", "Software Engineer", 55.0, company_id=3,
                   description="Req: R0139261\n" + BODY)
    recommend_run.build(conn, profile, run, today=TODAY)
    row = conn.execute("SELECT decision, reason FROM recommendations WHERE job_id = ?", (copy,)).fetchone()
    assert row["decision"] == "hold"
    assert "requisition 0139261 matches" in row["reason"]


def test_a_stated_cap_counts_submitted_applications_from_the_tracker(conn, profile):
    run = add_run(conn)
    capped = BODY + " Candidates may submit no more than 1 applications in any 90 days."
    first = add_job(conn, "first", "Backend Engineer", 20.0)
    conn.execute("INSERT INTO applications (job_id, lane, applied_at) VALUES (?, 'applied', '2026-02-20')", (first,))
    second = add_job(conn, "second", "Software Engineer", 55.0, description=capped)
    recommend_run.build(conn, profile, run, today=TODAY)
    row = conn.execute("SELECT decision, reason FROM recommendations WHERE job_id = ?", (second,)).fetchone()
    assert row["decision"] == "hold"
    assert row["reason"] == (
        "application cap from the posting: 1 per 90 days, 1 used; the next slot opens 2026-05-21"
    )


# --- a sweep dismisses a board's copy of a tracked posting ----------------------


def _tracked_by_hand(conn):
    conn.execute(
        """INSERT INTO jobs (id, company_id, external_id, title, url, description, score, gate_failed, dismissed)
           VALUES (900, 4, 'manual-1', 'Software Engineer (Payments, Backend)',
                   'https://hand.example/job/Software-Engineer_R0139261-1', ?, 47, 0, 0)""", (BODY,))
    conn.execute("INSERT INTO applications (job_id, lane, applied_at) VALUES (900, 'applied', '2026-03-01')")
    conn.commit()


def test_a_sweep_dismisses_the_boards_copy_with_its_reason(conn, profile):
    profile["maintenance"] = {"dismiss_tracked_copies": True}
    _tracked_by_hand(conn)
    copy = add_job(conn, "copy", "Software Engineer", 55.0, company_id=3,
                   description="Req: R0139261\n" + BODY)
    other = add_job(conn, "other", "Software Engineer", 50.0)
    assert recommend_run.dismiss_copies(conn, profile) == 1
    row = conn.execute("SELECT dismissed, dismissed_at, auto_dismissed FROM jobs WHERE id = ?", (copy,)).fetchone()
    assert row["dismissed"] == 1 and row["dismissed_at"]
    assert "requisition 0139261 matches" in row["auto_dismissed"]
    assert conn.execute("SELECT dismissed FROM jobs WHERE id = ?", (other,)).fetchone()[0] == 0
    assert conn.execute("SELECT dismissed FROM jobs WHERE id = 900").fetchone()[0] == 0
    assert recommend_run.dismiss_copies(conn, profile) == 0   # nothing left to do


def test_a_restored_copy_stays_restored(conn, profile):
    profile["maintenance"] = {"dismiss_tracked_copies": True}
    _tracked_by_hand(conn)
    copy = add_job(conn, "copy", "Software Engineer", 55.0, company_id=3,
                   description="Req: R0139261\n" + BODY)
    recommend_run.dismiss_copies(conn, profile)
    assert db.restore_job(conn, copy)
    assert recommend_run.dismiss_copies(conn, profile) == 0
    row = conn.execute("SELECT dismissed, auto_dismissed FROM jobs WHERE id = ?", (copy,)).fetchone()
    assert row["dismissed"] == 0 and row["auto_dismissed"] == ""


def test_a_repost_with_the_same_title_only_is_not_dismissed(conn, profile):
    # Same company and title is a flag on the feed row, never a dismissal:
    # a reposted role can be worth a fresh application.
    profile["maintenance"] = {"dismiss_tracked_copies": True}
    first = add_job(conn, "first", "Software Engineer", 50.0)
    conn.execute("INSERT INTO applications (job_id, lane, applied_at) VALUES (?, 'applied', '2026-03-01')", (first,))
    add_job(conn, "repost", "Software Engineer", 50.0)
    assert recommend_run.dismiss_copies(conn, profile) == 0


def test_copy_dismissal_is_off_without_the_setting(conn, profile):
    profile.pop("maintenance", None)
    _tracked_by_hand(conn)
    add_job(conn, "copy", "Software Engineer", 55.0, company_id=3, description="Req: R0139261\n" + BODY)
    assert recommend_run.dismiss_copies(conn, profile) == 0


def test_sweep_and_rescore_dismisses_copies_before_listing(conn, profile, monkeypatch):
    profile["maintenance"] = {"dismiss_tracked_copies": True}
    _fake_sweep(monkeypatch, conn)
    _tracked_by_hand(conn)
    copy = add_job(conn, "copy", "Software Engineer", 55.0, company_id=3,
                   description="Req: R0139261\n" + BODY)
    summary = autosweep.sweep_and_rescore(conn, profile)
    assert summary["copies"] == 1
    assert conn.execute("SELECT COUNT(*) FROM recommendations WHERE job_id = ?", (copy,)).fetchone()[0] == 0


def test_a_failed_copy_step_never_fails_the_sweep(conn, profile, monkeypatch, capsys):
    _fake_sweep(monkeypatch, conn)
    monkeypatch.setattr(recommend_run, "dismiss_copies", lambda *a: 1 / 0)
    summary = autosweep.sweep_and_rescore(conn, profile)
    assert summary["copies"] == 0 and "Dismissing tracked copies failed" in capsys.readouterr().out
