"""Second opinions: stored beside the score, shown in the feed, never ranked on."""

import io
import sqlite3

import pytest
from fastapi.testclient import TestClient

import db
import fit_notes
from app import app, get_db


def seed(conn: sqlite3.Connection) -> dict[str, int]:
    conn.execute(
        "INSERT INTO companies (id, name, ats_type, slug) VALUES (1, 'Acme', 'greenhouse', 'acme')"
    )
    ids = {}
    for key, title, score in [
        ("top", "Software Engineer, Payments", 70.0),
        ("mid", "Full Stack Engineer", 45.0),
        ("low", "Platform Engineer", 20.0),
    ]:
        cur = conn.execute(
            """INSERT INTO jobs (company_id, external_id, title, location, url,
               description, score, gate_failed, dismissed)
               VALUES (1, ?, ?, 'New York, NY', 'https://example.com/job',
                       'Build payment flows in React.', ?, 0, 0)""",
            (key, title, score),
        )
        ids[key] = cur.lastrowid
    conn.commit()
    return ids


@pytest.fixture
def client(tmp_path):
    db_path = tmp_path / "test.db"
    conn = db.get_connection(db_path)
    db.init_db(conn)
    client = TestClient(app, base_url="http://localhost")
    client.job_ids = seed(conn)
    client.db = conn
    client.db_path = db_path

    def override():
        request_conn = db.get_connection(db_path, check_same_thread=False)
        try:
            yield request_conn
        finally:
            request_conn.close()

    app.dependency_overrides[get_db] = override
    yield client
    app.dependency_overrides.clear()
    conn.close()


PROFILE = {"second_opinion": {"batch_size": 5, "min_score": 30}}


def test_save_stores_verdict_note_and_time(client):
    job_id = client.job_ids["top"]
    assert db.save_fit_note(client.db, job_id, "caveats", "  React fits; Python is a gap.  ")
    row = client.db.execute(
        "SELECT fit_verdict, fit_note, fit_at FROM jobs WHERE id = ?", (job_id,)
    ).fetchone()
    assert (row["fit_verdict"], row["fit_note"]) == ("caveats", "React fits; Python is a gap.")
    assert row["fit_at"] is not None


def test_save_refuses_unknown_verdict_blank_note_and_unknown_job(client):
    job_id = client.job_ids["top"]
    with pytest.raises(ValueError, match="verdict must be one of"):
        db.save_fit_note(client.db, job_id, "maybe", "reason")
    with pytest.raises(ValueError, match="needs its reason"):
        db.save_fit_note(client.db, job_id, "skip", "   ")
    assert db.save_fit_note(client.db, 9999, "skip", "reason") is False


def test_queue_is_best_first_and_leaves_out_judged_dismissed_and_low(client):
    ids = client.job_ids
    assert [r["id"] for r in fit_notes.queue(client.db, profile=PROFILE)] == [
        ids["top"],
        ids["mid"],
    ]

    db.save_fit_note(client.db, ids["top"], "apply", "Strong match.")
    assert [r["id"] for r in fit_notes.queue(client.db, profile=PROFILE)] == [ids["mid"]]

    db.dismiss_job(client.db, ids["mid"])
    assert fit_notes.queue(client.db, profile=PROFILE) == []
    # An explicit count overrides the batch size but not the score floor.
    assert fit_notes.queue(client.db, 10, profile=PROFILE) == []


def test_queue_leaves_out_tracked_jobs(client):
    ids = client.job_ids
    assert client.post(f"/jobs/{ids['top']}/track").status_code == 200
    assert [r["id"] for r in fit_notes.queue(client.db, profile=PROFILE)] == [ids["mid"]]


def test_an_opinion_never_changes_the_score_or_the_feed_order(client):
    ids = client.job_ids
    before = [(r["id"], r["score"]) for r in db.fetch_matches(client.db)]
    db.save_fit_note(client.db, ids["top"], "skip", "Domain is a must-have I lack.")
    db.save_fit_note(client.db, ids["low"], "apply", "Best real fit of the three.")
    assert [(r["id"], r["score"]) for r in db.fetch_matches(client.db)] == before


def test_report_and_row_show_the_opinion(client):
    job_id = client.job_ids["top"]
    assert "Second opinion" not in client.get(f"/jobs/{job_id}/detail").text
    db.save_fit_note(client.db, job_id, "caveats", "React fits <b>well</b>; Python is a gap.")

    report = client.get(f"/jobs/{job_id}/detail").text
    assert "Second opinion" in report
    assert "Apply with caveats" in report
    assert "React fits &lt;b&gt;well&lt;/b&gt;; Python is a gap." in report

    feed = client.get("/").text
    assert 'class="pill fit-caveats"' in feed


def test_job_text_carries_reasons_and_description(client):
    job_id = client.job_ids["top"]
    client.db.execute(
        "UPDATE jobs SET score_breakdown = ? WHERE id = ?",
        (
            '{"components": [{"reason": "title matches", "points": 30, "category": "title"}],'
            ' "multipliers": [{"reason": "seniority mid x1.0", "factor": 1.0}]}',
            job_id,
        ),
    )
    client.db.commit()
    text = fit_notes.job_text(client.db, job_id)
    assert "Acme — Software Engineer, Payments" in text
    assert "+30  title matches" in text
    assert "Build payment flows in React." in text
    assert fit_notes.job_text(client.db, 9999) is None


def test_cli_save_reads_the_reason_from_stdin(client, monkeypatch, capsys):
    job_id = client.job_ids["mid"]
    monkeypatch.setattr("sys.stdin", io.StringIO("Good stack match.\n"))
    assert fit_notes.main(["save", str(job_id), "apply"], db_path=client.db_path) == 0
    assert "saved" in capsys.readouterr().out
    row = client.db.execute(
        "SELECT fit_verdict, fit_note FROM jobs WHERE id = ?", (job_id,)
    ).fetchone()
    assert (row["fit_verdict"], row["fit_note"]) == ("apply", "Good stack match.")

    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert fit_notes.main(["save", str(job_id), "skip"], db_path=client.db_path) == 1


def test_init_db_adds_the_columns_to_an_older_database(tmp_path):
    conn = db.get_connection(tmp_path / "old.db")
    db.init_db(conn)
    for col in ("fit_verdict", "fit_note", "fit_at"):
        conn.execute(f"ALTER TABLE jobs DROP COLUMN {col}")
    conn.commit()
    db.init_db(conn)
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)")}
    assert {"fit_verdict", "fit_note", "fit_at"} <= columns
    conn.close()
