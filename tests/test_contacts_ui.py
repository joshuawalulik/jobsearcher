"""Route tests for the Contacts page and job-card badges, over a tmp SQLite DB."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import app as app_module
import contact_sync
import db
from app import app, get_db

CFG = {
    "default_ask": "Who handles engineering hiring?",
    "follow_up": {"first_business_days": 5, "second_business_days": 12},
    "weekly_targets": {
        "agency_first_touches": 5,
        "company_recruiter_emails_min": 5,
        "company_recruiter_emails_max": 8,
        "referral_touches": 1,
    },
    "company_suffixes": ["Inc", "Group"],
    "company_aliases": [["Acme", "Acme Holdings"]],
    "dont_double_up": [{"company": "Initrode", "covered_by": "Pat Doe"}],
    "do_not_contact": [{"company": "Umbrella", "email_domains": ["umbrella.example"],
                        "reason": "former employer"}],
    "referral_watch": {"levels": ["mid"], "title_keywords": ["software"]},
    "templates": {
        "company_recruiter": {"subject": "Hello", "body": "Hi {first}, about {company}."},
        "agency": {"subject": "Searches", "body": "Hi {first}."},
        "alumni": {"subject": "Alum", "body": "Hi {first}."},
        "follow_up": {"subject": "", "body": "Hi {first}. {new_detail}"},
    },
}


@pytest.fixture
def conn(tmp_path, monkeypatch):
    path = tmp_path / "test.db"
    connection = db.get_connection(path, check_same_thread=False)
    db.init_db(connection)

    def override():
        request_conn = db.get_connection(path, check_same_thread=False)
        try:
            yield request_conn
        finally:
            request_conn.close()

    app.dependency_overrides[get_db] = override
    monkeypatch.setattr(app_module, "_outreach_cfg", lambda: CFG)
    monkeypatch.setattr(app_module, "_today", lambda: "2026-03-02")
    monkeypatch.setattr(app_module, "_years_cfg", lambda: {"junior_max": 1, "senior_min": 5})
    yield connection
    app.dependency_overrides.clear()
    connection.close()


@pytest.fixture
def client(conn):
    return TestClient(app, base_url="http://localhost")


def contact(conn, **overrides):
    fields = {"name": "Pat Doe", "company": "Acme", "track": "company_recruiter",
              "source": "peer_list", "priority": "A", **overrides}
    return db.insert_contact(conn, **fields)


def blocked(conn):
    return contact(conn, name="Sam Blocked", company="Umbrella", priority="skip",
                   status="Skip", notes="Do not contact: former employer")


def job(conn, company="Acme", tracked=False):
    company_id = conn.execute(
        "INSERT INTO companies (name, ats_type, slug) VALUES (?, 'greenhouse', ?)",
        (company, company.lower().replace(" ", "-")),
    ).lastrowid
    job_id = conn.execute(
        """
        INSERT INTO jobs (company_id, external_id, title, score, score_breakdown, gate_failed)
        VALUES (?, 'x', 'Engineer', 50, '{}', 0)
        """,
        (company_id,),
    ).lastrowid
    conn.commit()
    return db.create_application(conn, job_id) if tracked else job_id


# The page


def test_page_groups_by_track_with_referrals_first(client, conn):
    contact(conn, name="Agency Person", track="agency")
    contact(conn, name="Real Friend", track="referral", source="own_pipeline", priority=None)
    html = client.get("/contacts").text
    assert html.index("Referrals (1)") < html.index("Agencies (1)")


def test_default_view_shows_unranked_and_hides_c(client, conn):
    contact(conn, name="Top Person", priority="A")
    contact(conn, name="Real Friend", track="referral", source="own_pipeline", priority=None)
    contact(conn, name="Backup Person", priority="C")
    html = client.get("/contacts").text
    assert "Top Person" in html
    assert "Real Friend" in html
    assert "Backup Person" not in html
    assert "Backup Person" in client.get("/contacts?show_c=1").text


def test_search_finds_c_contacts(client, conn):
    contact(conn, name="Backup Person", priority="C")
    assert "Backup Person" in client.get("/contacts/body?q=backup").text


def test_filters_narrow_the_body(client, conn):
    contact(conn, name="Agency Person", track="agency")
    contact(conn, name="Company Person")
    html = client.get("/contacts/body?track=agency").text
    assert "Agency Person" in html
    assert "Company Person" not in html


def test_location_tag_and_filter(client, conn):
    contact(conn, name="Desert Person", location="AZ")
    contact(conn, name="City Person", location="NY")
    page = client.get("/contacts").text
    assert '<option value="AZ"' in page
    assert '<span class="contact-badge location">NY</span>' in page
    html = client.get("/contacts/body?location=AZ").text
    assert "Desert Person" in html
    assert "City Person" not in html


def test_location_saves_from_the_add_and_edit_forms(client, conn):
    client.post("/contacts", data={"track": "agency", "name": "Sam Roe", "location": "NY"})
    row = next(c for c in db.fetch_contacts(conn) if c["name"] == "Sam Roe")
    assert row["location"] == "NY"
    client.post(f"/contacts/{row['id']}", data={"location": "Remote"})
    assert db.get_contact(conn, row["id"])["location"] == "Remote"


@pytest.fixture
def conversations(tmp_path, monkeypatch):
    folder = tmp_path / "conversations"
    (folder / "leads").mkdir(parents=True)
    monkeypatch.setattr(app_module, "CONVERSATIONS_DIR", folder)
    return folder


def test_a_conversation_path_in_notes_is_a_link(client, conn):
    contact_id = contact(conn, notes="See data/conversations/leads/pat-doe.md for <more>")
    html = client.get(f"/contacts/{contact_id}/modal").text
    assert '<a href="/conversations/leads/pat-doe.md">' in html
    assert "&lt;more&gt;" in html


def test_conversation_page_shows_the_saved_text(client, conversations):
    (conversations / "leads" / "pat-doe.md").write_text(
        "# Pat Doe\n\n## 2026-03-02\n\n**Pat Doe, 9:00 AM**\n\n<b>hello</b>\n", encoding="utf-8"
    )
    html = client.get("/conversations/leads/pat-doe.md").text
    assert "<h2>2026-03-02</h2>" in html
    assert "<strong>Pat Doe, 9:00 AM</strong>" in html
    assert "&lt;b&gt;hello&lt;/b&gt;" in html


def test_links_in_a_conversation_work(client, conversations):
    (conversations / "pat-doe.md").write_text(
        "See https://example.com/job?a=1&b=2. Book calendly.com/pat-doe or "
        "(https://example.com/x), mail pat@example.com. Uses Node.js.\n",
        encoding="utf-8",
    )
    html = client.get("/conversations/pat-doe.md").text
    assert '<a href="https://example.com/job?a=1&amp;b=2" target="_blank" rel="noopener">' in html
    assert 'b=2</a>. Book' in html
    assert '<a href="https://calendly.com/pat-doe" target="_blank"' in html
    assert 'example.com/x</a>)' in html
    assert '<a href="mailto:pat@example.com">pat@example.com</a>' in html
    assert ">Node.js" not in html
    assert 'href="/contacts"' in html


@pytest.mark.parametrize("name", ["missing.md", "secret.txt", "%2e%2e/outside.md"])
def test_conversation_page_only_serves_saved_conversations(client, conversations, name):
    (conversations / "secret.txt").write_text("no", encoding="utf-8")
    (conversations.parent / "outside.md").write_text("no", encoding="utf-8")
    assert client.get(f"/conversations/{name}").status_code == 404


def test_reply_rate_label_says_who_it_counts(client, conn):
    assert "of people you messaged first" in client.get("/contacts").text


def test_i_replied_logs_the_answer_and_clears_the_row(client, conn):
    contact_id = contact(conn, status="Replied", source="own_pipeline",
                         new_message="2026-03-01", last_reply="2026-03-01")
    db.add_interaction(conn, contact_id, "2026-03-01", "linkedin", "in", "Wrote back")
    html = client.get("/contacts").text
    assert f'hx-post="/contacts/{contact_id}/replied"' in html
    response = client.post(f"/contacts/{contact_id}/replied")
    assert response.status_code == 200 and "contactsChanged" in response.headers["HX-Trigger"]
    row = db.get_contact(conn, contact_id)
    assert row["new_message"] is None and row["next_step"].startswith("Waiting on their reply")
    last = db.fetch_interactions(conn, contact_id)[-1]
    assert (last["date"], last["channel"], last["direction"]) == ("2026-03-02", "linkedin", "out")
    assert f"/contacts/{contact_id}/replied" not in client.get("/contacts").text


def test_i_replied_is_refused_when_nothing_is_waiting(client, conn):
    contact_id = contact(conn, status="Sent", date_contacted="2026-02-01")
    response = client.post(f"/contacts/{contact_id}/replied")
    assert response.status_code == 409 and "waiting on a reply" in response.text
    assert db.fetch_interactions(conn, contact_id) == []
    assert client.post("/contacts/9999/replied").status_code == 404


def test_a_follow_up_row_has_no_i_replied_button(client, conn):
    contact(conn, status="Sent", date_contacted="2026-02-01")
    html = client.get("/contacts").text
    assert "ollow-up due" in html and "/replied" not in html


def test_header_shows_the_last_contact_mail_sync(client, conn):
    assert "Contact mail" not in client.get("/contacts").text  # before any run
    now = datetime.now(timezone.utc)
    ok = contact_sync.result_record(
        {"logged": 2, "leads": 1, "ignored": [], "refused": [], "baseline": 0}, None, now
    )
    db.set_state(conn, contact_sync.STATE_KEY, json.dumps(ok))
    html = client.get("/contacts").text
    assert "Contact mail synced 0 min ago" in html
    assert "2 messages logged, 1 new lead" in html and "sync-failed" not in html


def test_header_shows_a_failed_contact_mail_sync_and_when_it_last_worked(client, conn):
    now = datetime.now(timezone.utc)
    earlier = contact_sync.result_record(
        {"logged": 0, "leads": 0, "ignored": [], "refused": [], "baseline": 0},
        None, now - timedelta(hours=9),
    )
    failed = contact_sync.result_record(None, "<b>timed out</b>", now, earlier)
    db.set_state(conn, contact_sync.STATE_KEY, json.dumps(failed))
    html = client.get("/contacts").text
    assert 'class="sync-failed">Contact mail sync failed 0 min ago' in html
    assert "&lt;b&gt;timed out&lt;/b&gt;" in html  # an error's text is never markup
    assert "Last worked 9h ago" in html


def test_a_new_message_shows_under_due_with_dismiss(client, conn):
    contact_id = contact(conn, new_message="2026-03-02")
    html = client.get("/contacts/body").text
    assert "New message 2026-03-02" in html
    assert f'hx-post="/contacts/{contact_id}/seen"' in html
    assert client.post(f"/contacts/{contact_id}/seen").status_code == 200
    assert db.get_contact(conn, contact_id)["new_message"] is None
    assert client.post("/contacts/9999/seen").status_code == 404


def test_empty_page_renders(client, conn):
    html = client.get("/contacts").text
    assert "No contacts match." in html
    assert "Nothing due." in html


def test_due_today_and_nav_count(client, conn):
    contact(conn, name="Overdue Person", status="Sent", date_contacted="2026-02-02")
    contact(conn, name="Fresh Person", status="Sent", date_contacted="2026-03-01")
    html = client.get("/contacts").text
    # No application exists at the test company, so the prompt says so.
    assert "no open application" in html
    assert client.get("/contacts/due-count").text == "1"


def test_nav_count_is_empty_when_nothing_is_due(client, conn):
    assert client.get("/contacts/due-count").text == ""


def test_week_panel_shows_rate_and_targets(client, conn):
    contact(conn, status="Replied", next_step="Call", date_contacted="2026-03-02")
    contact(conn, name="Sam Roe", status="Sent", date_contacted="2026-03-02")
    html = client.get("/contacts").text
    assert "50%" in html
    assert "target 5 to 8" in html


def test_mentors_get_their_own_section_after_referrals(client, conn):
    contact(conn, name="Wise Mentor", track="mentor", source="own_pipeline", priority=None)
    contact(conn, name="Real Friend", track="referral", source="own_pipeline", priority=None)
    html = client.get("/contacts").text
    assert html.index("Referrals (1)") < html.index("Mentors / informational (1)")


def test_removed_contact_is_gone_from_the_page_and_modal(client, conn):
    contact_id = contact(conn, name="Gone Person")
    db.remove_contact(conn, contact_id)
    assert "Gone Person" not in client.get("/contacts?show_c=1").text
    assert client.get(f"/contacts/{contact_id}/modal").status_code == 404


# Skipped


def test_skipped_tab_shows_reasons_and_restore(client, conn):
    contact(conn, name="Skipped Person", status="Skip", priority="skip",
            notes="Not a recruiter")
    html = client.get("/contacts?tab=skipped").text
    assert "Skipped Person" in html
    assert "Not a recruiter" in html
    assert "/restore" in html


def test_skip_stays_out_of_the_active_view(client, conn):
    contact(conn, name="Skipped Person", status="Skip", priority="skip")
    assert "Skipped Person" not in client.get("/contacts?show_c=1").text


def test_do_not_contact_row_has_no_restore_button(client, conn):
    blocked(conn)
    html = client.get("/contacts?tab=skipped").text
    assert "Do not contact" in html
    assert "/restore" not in html


def test_restore_brings_a_contact_back_and_keeps_the_reason(client, conn):
    contact_id = contact(conn, status="Skip", priority="skip", notes="Not a recruiter")
    response = client.post(f"/contacts/{contact_id}/restore")
    assert response.status_code == 200
    assert response.headers["HX-Trigger"] == "contactsChanged"
    row = db.get_contact(conn, contact_id)
    assert (row["status"], row["priority"]) == ("Not started", "C")
    assert row["notes"] == "Not a recruiter"


def test_tab_counts_are_in_the_part_that_refreshes(client, conn):
    contact(conn, status="Skip", priority="skip")
    contact(conn, name="Sam Roe")
    html = client.get("/contacts/body").text
    assert "Active (1)" in html
    assert "Skipped (1)" in html


def test_restore_refuses_do_not_contact(client, conn):
    contact_id = blocked(conn)
    response = client.post(f"/contacts/{contact_id}/restore")
    assert response.status_code == 409
    assert "former employer" in response.json()["detail"]
    assert db.get_contact(conn, contact_id)["status"] == "Skip"


# Modal


def test_modal_shows_details_history_and_template(client, conn):
    contact_id = contact(conn, peer_history="Replied to them once")
    db.add_interaction(conn, contact_id, "2026-03-01", "email", "out", "First hello")
    html = client.get(f"/contacts/{contact_id}/modal").text
    assert "Replied to them once" in html
    assert "It isn't your relationship with them." in html
    assert "First hello" in html
    assert "Hi Pat, about Acme." in html


def test_modal_escapes_text_from_the_list(client, conn):
    contact_id = contact(conn, peer_history="<script>alert(1)</script>")
    html = client.get(f"/contacts/{contact_id}/modal").text
    assert "<script>alert(1)" not in html
    assert "&lt;script&gt;" in html


def test_modal_unknown_contact(client, conn):
    assert client.get("/contacts/999/modal").status_code == 404


def test_do_not_contact_modal_has_no_template_or_status_control(client, conn):
    contact_id = blocked(conn)
    html = client.get(f"/contacts/{contact_id}/modal").text
    assert "Do not contact: former employer" in html
    assert "Suggested message" not in html
    assert 'name="status"' not in html


# Editing


def test_marking_sent_starts_the_clock_and_refreshes_the_page(client, conn):
    contact_id = contact(conn, status="Drafted")
    response = client.post(f"/contacts/{contact_id}", data={"status": "Sent"})
    assert response.headers["HX-Trigger"] == "contactsChanged"
    row = db.get_contact(conn, contact_id)
    assert row["status"] == "Sent"
    assert row["date_contacted"] == "2026-03-02"
    assert "follow-up due 2026-03-09" in response.text


def test_saving_an_unchanged_form_changes_nothing(client, conn):
    contact_id = contact(conn, status="Replied", next_step="Call", last_reply="2026-03-01")
    before = dict(db.get_contact(conn, contact_id))
    client.post(f"/contacts/{contact_id}", data={
        "status": "Replied", "priority": "A", "name": "Pat Doe", "company": "Acme",
        "email": "", "linkedin_url": "", "kind_detail": "", "ask": "",
        "next_step": "Call", "date_contacted": "", "last_reply": "2026-03-01",
        "verify_flag": "", "notes": "",
    })
    after = dict(db.get_contact(conn, contact_id))
    before.pop("updated_at"), after.pop("updated_at")
    assert after == before


def test_notes_append(client, conn):
    contact_id = contact(conn, notes="First")
    client.post(f"/contacts/{contact_id}", data={"notes": "Second"})
    assert db.get_contact(conn, contact_id)["notes"] == "First\n\nSecond"


def test_double_up_warning_shows_inline(client, conn):
    contact_id = contact(conn, company="Initrode", priority="B")
    response = client.post(f"/contacts/{contact_id}", data={"status": "Sent"})
    assert "already covered by Pat Doe" in response.text
    assert db.get_contact(conn, contact_id)["status"] == "Sent"


def test_refusal_shows_the_reason_and_saves_nothing(client, conn):
    contact_id = blocked(conn)
    response = client.post(f"/contacts/{contact_id}", data={"status": "Sent"})
    assert response.status_code == 200
    assert "Do not contact: former employer" in response.text
    assert "HX-Trigger" not in response.headers
    assert db.get_contact(conn, contact_id)["status"] == "Skip"


def test_email_in_use_is_refused(client, conn):
    contact(conn, email="pat@acme.example")
    other = contact(conn, name="Sam Roe")
    response = client.post(f"/contacts/{other}", data={"email": "PAT@acme.example"})
    assert "Email already used" in response.text
    assert db.get_contact(conn, other)["email"] is None


def test_bad_date_shows_an_error_not_a_crash(client, conn):
    contact_id = contact(conn)
    response = client.post(f"/contacts/{contact_id}", data={"last_reply": "soon"})
    assert response.status_code == 200
    assert 'class="status error"' in response.text


def test_edit_unknown_contact(client, conn):
    assert client.post("/contacts/999", data={"notes": "x"}).status_code == 404


# Interactions


def test_logging_a_reply_flags_it_for_a_response(client, conn):
    contact_id = contact(conn, status="Sent", date_contacted="2026-02-20",
                         next_step="Send the draft")
    response = client.post(f"/contacts/{contact_id}/interactions", data={
        "channel": "email", "direction": "in", "summary": "Happy to chat",
        "on_date": "2026-03-01",
    })
    assert response.headers["HX-Trigger"] == "contactsChanged"
    assert "respond within 24 hours" in response.text
    row = db.get_contact(conn, contact_id)
    assert (row["status"], row["last_reply"]) == ("Replied", "2026-03-01")


def test_blank_interaction_date_means_today(client, conn):
    contact_id = contact(conn)
    client.post(f"/contacts/{contact_id}/interactions", data={
        "channel": "linkedin", "direction": "out", "summary": "Connection note",
    })
    assert db.fetch_interactions(conn, contact_id)[0]["date"] == "2026-03-02"
    assert db.get_contact(conn, contact_id)["status"] == "Sent"


def test_outbound_to_do_not_contact_is_refused_and_not_logged(client, conn):
    contact_id = blocked(conn)
    response = client.post(f"/contacts/{contact_id}/interactions", data={
        "channel": "email", "direction": "out", "summary": "Hello",
    })
    assert "Do not contact: former employer" in response.text
    assert db.fetch_interactions(conn, contact_id) == []


def test_inbound_from_do_not_contact_still_logs(client, conn):
    contact_id = blocked(conn)
    client.post(f"/contacts/{contact_id}/interactions", data={
        "channel": "email", "direction": "in", "summary": "They wrote first",
    })
    assert len(db.fetch_interactions(conn, contact_id)) == 1
    assert db.get_contact(conn, contact_id)["status"] == "Skip"


@pytest.mark.parametrize(
    "data",
    [
        {"channel": "fax", "direction": "out", "summary": "Hi"},
        {"channel": "email", "direction": "out", "summary": "  "},
        {"channel": "email", "direction": "out", "summary": "Hi", "on_date": "soon"},
    ],
)
def test_bad_interaction_shows_an_error_and_logs_nothing(client, conn, data):
    contact_id = contact(conn)
    response = client.post(f"/contacts/{contact_id}/interactions", data=data)
    assert response.status_code == 200
    assert 'class="status error"' in response.text
    assert db.fetch_interactions(conn, contact_id) == []


# Adding


def test_add_contact(client, conn):
    response = client.post("/contacts", data={
        "track": "agency", "source": "own_pipeline", "name": "New Person",
        "company": "Globex", "priority": "", "email": "",
    })
    assert "Added New Person." in response.text
    assert response.headers["HX-Trigger"] == "contactsChanged"
    [row] = db.fetch_contacts(conn)
    assert row["source"] == "own_pipeline"
    assert row["priority"] is None
    assert row["email"] is None


def test_add_firm_with_no_person(client, conn):
    response = client.post("/contacts", data={"track": "agency", "company": "Globex"})
    assert "Added Globex." in response.text
    assert db.fetch_contacts(conn)[0]["name"] is None


def test_add_needs_a_name_or_company(client, conn):
    response = client.post("/contacts", data={"track": "agency"})
    assert "needs a name or a company" in response.text
    assert db.fetch_contacts(conn) == []


def test_add_duplicate_email_adds_nothing(client, conn):
    contact(conn, email="pat@acme.example")
    response = client.post("/contacts", data={"track": "agency", "name": "P",
                                              "email": "PAT@acme.example"})
    assert "Already saved: Pat Doe." in response.text
    assert len(db.fetch_contacts(conn)) == 1


def test_add_do_not_contact_saves_as_skip_with_a_warning(client, conn):
    response = client.post("/contacts", data={"track": "agency", "name": "Sam",
                                              "company": "Umbrella"})
    assert "Saved as Skip" in response.text
    assert db.fetch_contacts(conn)[0]["status"] == "Skip"


def test_add_warns_on_double_up(client, conn):
    response = client.post("/contacts", data={"track": "agency", "name": "Sam",
                                              "company": "Initrode"})
    assert "already covered by Pat Doe" in response.text


# Standing referrals


def watched(conn):
    job_id = job(conn)
    conn.execute(
        "UPDATE jobs SET title = 'Software Engineer', url = 'https://example.com/j', "
        "location = 'New York', description = '3+ years of experience' WHERE id = ?",
        (job_id,),
    )
    conn.commit()
    return job_id, contact(conn, name="Sam Standing", track="referral",
                           source="own_pipeline", priority=None, standing_referral=1)


def test_matching_role_shows_in_due_today_and_the_nav_count(client, conn):
    watched(conn)
    html = client.get("/contacts").text
    assert "Send this role:" in html
    assert 'href="https://example.com/j"' in html
    assert "mid level: description asks for 3+ years of experience" in html
    assert client.get("/contacts/due-count").text == "1"


def test_nav_count_adds_watch_matches_to_follow_ups(client, conn):
    watched(conn)
    contact(conn, name="Overdue Person", status="Sent", date_contacted="2026-02-02")
    assert client.get("/contacts/due-count").text == "2"


def test_dismissing_a_match_clears_it_and_refreshes(client, conn):
    job_id, _ = watched(conn)
    response = client.post(f"/jobs/{job_id}/dismiss")
    assert response.headers["HX-Trigger"] == "contactsChanged"
    assert "Send this role:" not in client.get("/contacts").text
    assert client.get("/contacts/due-count").text == ""


def test_standing_referral_shows_on_the_row(client, conn):
    watched(conn)
    assert "Standing referral" in client.get("/contacts").text


def test_modal_checkbox_turns_the_watch_on_and_off(client, conn):
    contact_id = contact(conn, track="referral", source="own_pipeline")
    client.post(f"/contacts/{contact_id}", data={"standing_referral": ["0", "1"]})
    assert db.get_contact(conn, contact_id)["standing_referral"] == 1
    assert "checked" in client.get(f"/contacts/{contact_id}/modal").text
    client.post(f"/contacts/{contact_id}", data={"standing_referral": ["0"]})
    assert db.get_contact(conn, contact_id)["standing_referral"] == 0


# Removing


def test_modal_has_a_remove_button_naming_the_person(client, conn):
    contact_id = contact(conn, name="Pat O'Doe")
    html = client.get(f"/contacts/{contact_id}/modal").text
    assert f'hx-post="/contacts/{contact_id}/remove"' in html
    assert "hx-confirm=\"Remove Pat O&#39;Doe? They'll disappear from every list" in html


def test_remove_confirm_falls_back_to_the_company(client, conn):
    contact_id = contact(conn, name=None)
    html = client.get(f"/contacts/{contact_id}/modal").text
    assert 'hx-confirm="Remove Acme?' in html


def test_remove_hides_a_contact_and_refreshes_the_page(client, conn):
    contact_id = contact(conn, status="Replied")
    assert client.get("/contacts/due-count").text.strip() == "1"
    response = client.post(f"/contacts/{contact_id}/remove")
    assert response.status_code == 200
    assert response.text == ""
    assert response.headers["HX-Trigger"] == "contactsChanged"
    assert "Pat Doe" not in client.get("/contacts").text
    assert client.get("/contacts/due-count").text.strip() == ""
    assert client.get(f"/contacts/{contact_id}/modal").status_code == 404


def test_remove_is_soft_and_keeps_the_row_and_its_log(client, conn):
    contact_id = contact(conn)
    db.add_interaction(conn, contact_id, "2026-03-02", "email", "out", "Intro")
    client.post(f"/contacts/{contact_id}/remove")
    row = conn.execute("SELECT * FROM contacts WHERE id = ?", (contact_id,)).fetchone()
    assert row["removed_at"] is not None
    assert row["name"] == "Pat Doe"
    assert len(db.fetch_interactions(conn, contact_id)) == 1


def test_remove_works_for_a_skipped_contact(client, conn):
    contact_id = contact(conn, name="Sam Roe", priority="skip", status="Skip")
    assert client.post(f"/contacts/{contact_id}/remove").status_code == 200
    assert "Sam Roe" not in client.get("/contacts?tab=skipped").text


def test_remove_works_for_do_not_contact(client, conn):
    contact_id = blocked(conn)
    assert "/remove" in client.get(f"/contacts/{contact_id}/modal").text
    assert client.post(f"/contacts/{contact_id}/remove").status_code == 200
    assert "Sam Blocked" not in client.get("/contacts?tab=skipped").text


def test_remove_unknown_contact_is_404(client, conn):
    assert client.post("/contacts/999/remove").status_code == 404


def test_remove_twice_is_404_and_keeps_the_first_timestamp(client, conn):
    contact_id = contact(conn)
    client.post(f"/contacts/{contact_id}/remove")
    conn.execute("UPDATE contacts SET removed_at = '2026-01-01' WHERE id = ?", (contact_id,))
    conn.commit()
    response = client.post(f"/contacts/{contact_id}/remove")
    assert response.status_code == 404
    assert "HX-Trigger" not in response.headers
    row = conn.execute("SELECT removed_at FROM contacts WHERE id = ?", (contact_id,)).fetchone()
    assert row["removed_at"] == "2026-01-01"


def test_removed_contact_cannot_be_edited_or_logged(client, conn):
    contact_id = contact(conn)
    client.post(f"/contacts/{contact_id}/remove")
    assert client.post(f"/contacts/{contact_id}", data={"name": "X"}).status_code == 404
    assert client.post(f"/contacts/{contact_id}/restore").status_code == 404


def test_removed_contact_loses_its_job_badge(client, conn):
    job(conn)
    contact_id = contact(conn)
    assert ">Contact</a>" in client.get("/").text
    client.post(f"/contacts/{contact_id}/remove")
    assert "contact-badge" not in client.get("/").text


def test_email_can_be_added_again_after_removal(client, conn):
    contact_id = contact(conn, email="pat@acme.example")
    client.post(f"/contacts/{contact_id}/remove")
    response = client.post("/contacts", data={
        "name": "Pat Doe", "company": "Acme", "email": "pat@acme.example",
        "track": "agency", "source": "linkedin",
    })
    assert response.headers.get("HX-Trigger") == "contactsChanged"
    assert [c["email"] for c in db.fetch_contacts(conn)] == ["pat@acme.example"]


# Badges


def test_feed_shows_referral_path_for_a_real_connection(client, conn):
    job(conn)
    contact(conn, source="own_pipeline", priority=None, track="referral")
    assert 'class="contact-badge path"' in client.get("/").text


def test_feed_shows_contact_for_a_or_b(client, conn):
    job(conn)
    contact(conn, priority="B")
    html = client.get("/").text
    assert ">Contact</a>" in html
    assert 'href="/contacts?q=Acme"' in html


def test_feed_matches_company_aliases(client, conn):
    job(conn)
    contact(conn, company="Acme Holdings")
    assert ">Contact</a>" in client.get("/").text


def test_feed_shows_no_badge_for_c_or_skip(client, conn):
    job(conn)
    contact(conn, priority="C")
    contact(conn, name="Sam Roe", priority="A", status="Skip")
    assert "contact-badge" not in client.get("/").text


def test_feed_shows_no_badge_for_a_mentor(client, conn):
    job(conn)
    contact(conn, track="mentor", source="own_pipeline", priority=None)
    assert "contact-badge" not in client.get("/").text


def test_feed_works_with_no_contacts(client, conn):
    job(conn)
    assert "contact-badge" not in client.get("/").text


def test_feed_partial_keeps_badges(client, conn):
    job(conn)
    contact(conn)
    assert ">Contact</a>" in client.get("/feed").text


def test_tracker_card_shows_a_badge(client, conn):
    job(conn, tracked=True)
    contact(conn, priority="A")
    assert ">Contact</a>" in client.get("/tracker").text


def test_tracker_card_shows_a_link_to_a_recruiter_at_another_company(client, conn):
    app_id = job(conn, tracked=True)
    contact_id = contact(conn, company="Staffing Firm", track="agency",
                         source="own_pipeline")
    assert "contact-badge" not in client.get("/tracker").text
    db.link_contact_application(conn, contact_id, app_id)
    page = client.get("/tracker").text
    assert 'class="contact-badge touch"' in page
    assert ">In touch</a>" in page
