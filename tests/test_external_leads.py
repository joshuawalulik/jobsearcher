"""Leads from job sites the sweep can't read: saved once, shown, tracked or dismissed."""

import io
import json
from pathlib import Path
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

import db
import external_leads
from app import app, get_db
from scrapers.sweep import load_profile

LEAD = {
    "key": "LinkedIn:4400000001",
    "site": "LinkedIn",
    "company": "Acme",
    "title": "Software Engineer II",
    "location": "New York, NY",
    "pay": "pay not posted",
    "years": "2+ years",
    "url": "https://www.linkedin.com/jobs/view/4400000001",
    "employer_url": "https://jobs.example.com/acme/1",
    "board": "ashby/acme",
    "why": "React and TypeScript product role.",
    "gap": "GraphQL is asked for.",
    "description": "Build React screens with TypeScript and Node.js.",
}
SCORING = load_profile(Path(__file__).parent.parent / "config" / "profile.demo.yaml")["scoring"]


@pytest.fixture
def conn(tmp_path):
    connection = db.get_connection(tmp_path / "test.db")
    db.init_db(connection)
    yield connection
    connection.close()


@pytest.fixture
def client(tmp_path):
    db_path = tmp_path / "test.db"
    connection = db.get_connection(db_path)
    db.init_db(connection)
    test_client = TestClient(app, base_url="http://localhost")
    test_client.db = connection
    test_client.db_path = db_path

    def override():
        request_conn = db.get_connection(db_path, check_same_thread=False)
        try:
            yield request_conn
        finally:
            request_conn.close()

    app.dependency_overrides[get_db] = override
    yield test_client
    app.dependency_overrides.clear()
    connection.close()


def test_clean_lead_normalizes_and_caps():
    key, fields = external_leads.clean_lead({**LEAD, "why": "x" * 5000})
    assert key == "linkedin:4400000001"
    assert fields["site"] == "linkedin"
    assert len(fields["why"]) == external_leads.LIMITS["why"]
    assert "key" not in fields


@pytest.mark.parametrize("change, message", [
    ({"company": " "}, "company is required"),
    ({"title": None}, "title is required"),
    ({"key": "no-colon"}, "key must look like"),
    ({"pay": ["a"]}, "pay must be text"),
])
def test_clean_lead_refuses_bad_input(change, message):
    with pytest.raises(ValueError, match=message):
        external_leads.clean_lead({**LEAD, **change})


def test_clean_lead_drops_links_that_are_not_web_addresses():
    _, fields = external_leads.clean_lead({**LEAD, "url": "javascript:alert(1)"})
    assert fields["url"] is None
    assert fields["employer_url"] == LEAD["employer_url"]


def test_save_stores_once_and_records_the_run(conn):
    now = datetime(2026, 3, 9, 15, 0, tzinfo=timezone.utc)
    payload = {"ran": {"sites": ["linkedin", "builtin"], "skipped": ["ziprecruiter: human check"],
                       "seen": 140}, "leads": [LEAD]}
    first = external_leads.save(conn, payload, now)
    assert (first["leads"], first["added"]) == (1, 1)
    again = external_leads.save(conn, payload, now)
    assert (again["leads"], again["added"]) == (1, 0)
    assert db.count_external_leads(conn) == 1
    stored = external_leads.last_search(conn)
    assert stored["sites"] == ["linkedin", "builtin"]
    assert stored["skipped"] == ["ziprecruiter: human check"]
    assert stored["seen"] == 140 and stored["when"] == "2026-03-09 15:00:00"


def test_save_checks_every_lead_before_storing_any(conn):
    with pytest.raises(ValueError):
        external_leads.save(conn, {"leads": [LEAD, {**LEAD, "key": "linkedin:2", "title": ""}]})
    assert db.count_external_leads(conn) == 0


def test_save_refuses_an_oversized_batch(conn):
    leads = [{**LEAD, "key": f"linkedin:{n}"} for n in range(external_leads.MAX_LEADS + 1)]
    with pytest.raises(ValueError, match="too many"):
        external_leads.save(conn, {"leads": leads})


def test_dismissed_lead_never_comes_back(conn):
    external_leads.save(conn, {"leads": [LEAD]})
    lead_id = db.fetch_external_leads(conn)[0]["id"]
    assert external_leads.dismiss(conn, lead_id)
    assert not external_leads.dismiss(conn, lead_id)
    assert external_leads.save(conn, {"leads": [LEAD]})["added"] == 0
    assert db.count_external_leads(conn) == 0


def test_track_makes_a_scored_hand_added_card(conn):
    external_leads.save(conn, {"leads": [LEAD]})
    lead_id = db.fetch_external_leads(conn)[0]["id"]
    job_id = external_leads.track(conn, lead_id, SCORING)
    job = conn.execute(
        "SELECT j.title, j.url, j.score, c.name, c.ats_type FROM jobs j"
        " JOIN companies c ON c.id = j.company_id WHERE j.id = ?", (job_id,)).fetchone()
    assert (job["title"], job["name"], job["ats_type"]) == ("Software Engineer II", "Acme", "manual")
    assert job["url"] == LEAD["employer_url"] and job["score"] is not None
    lane = conn.execute("SELECT lane FROM applications WHERE job_id = ?", (job_id,)).fetchone()
    assert lane["lane"] == "considering"
    lead = db.get_external_lead(conn, lead_id)
    assert (lead["status"], lead["job_id"]) == ("tracked", job_id)
    assert external_leads.track(conn, lead_id, SCORING) is None  # never twice


def test_cli_save_keys_and_list(conn, tmp_path, monkeypatch, capsys):
    path = tmp_path / "test.db"
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"leads": [LEAD]})))
    assert external_leads.main(["save"], db_path=path) == 0
    assert "Saved 1 new lead(s) of 1 sent." in capsys.readouterr().out
    assert external_leads.main(["keys"], db_path=path) == 0
    assert capsys.readouterr().out.strip() == "linkedin:4400000001"
    assert external_leads.main(["list"], db_path=path) == 0
    assert "Acme — Software Engineer II" in capsys.readouterr().out
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert external_leads.main(["save"], db_path=path) == 1
    assert "nothing saved" in capsys.readouterr().err


def test_page_shows_leads_and_the_last_search(client):
    assert "No leads waiting" in client.get("/leads").text
    assert client.get("/leads/count").text == ""
    external_leads.save(client.db, {"ran": {"sites": ["linkedin"], "seen": 12,
                                            "skipped": ["ziprecruiter: human check"]},
                                    "leads": [LEAD]})
    page = client.get("/leads").text
    for text in ("Software Engineer II", "Acme", "ashby/acme", "GraphQL is asked for.",
                 "12 postings looked at", "Skipped ziprecruiter: human check",
                 'href="https://jobs.example.com/acme/1"'):
        assert text in page
    assert client.get("/leads/count").text == "1"


def test_track_and_dismiss_routes(client):
    external_leads.save(client.db, {"leads": [LEAD, {**LEAD, "key": "builtin:7", "title": "Other"}]})
    first, second = [row["id"] for row in db.fetch_external_leads(client.db)]
    response = client.post(f"/leads/{first}/track")
    assert response.status_code == 200 and response.headers["HX-Trigger"] == "leadsChanged"
    assert client.post(f"/leads/{first}/track").status_code == 409
    redrawn = client.post(f"/leads/{second}/dismiss")
    assert redrawn.status_code == 200 and "No leads waiting" in redrawn.text
    assert 'id="leads-body"' in redrawn.text and "<nav" not in redrawn.text
    assert client.post(f"/leads/{second}/dismiss").status_code == 409
    assert client.post("/leads/999/dismiss").status_code == 409
    page = client.get("/leads").text
    assert "No leads waiting" in page and "Decided (2)" in page
    assert client.get("/leads/count").text == ""
    assert client.db.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == 1
