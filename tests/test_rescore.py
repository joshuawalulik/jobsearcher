"""Tests for the rescore command: gates + scorer applied over the whole DB."""

import json
from datetime import datetime, timezone

import pytest

import db
from scoring.rescore import rescore_all
from scrapers.sweep import load_profile

NOW = datetime(2026, 7, 18, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def conn(tmp_path):
    connection = db.get_connection(tmp_path / "test.db")
    db.init_db(connection)
    connection.execute(
        "INSERT INTO companies (id, name, ats_type, slug) VALUES (1, 'Acme', 'lever', 'acme')"
    )
    connection.commit()
    yield connection
    connection.close()


@pytest.fixture
def profile():
    return {
        "gates": {
            "excluded_title_keywords": ["recruiter", "staff"],
            "work_type": {"mine": "hybrid", "reject_conflicts": True},
            "allowed_locations": ["New York", "Remote"],
            "clearance_keywords": ["TS/SCI"],
            "max_posting_age_days": 30,
        },
        "scoring": {
            "target_titles": ["Software Engineer"],
            "title_match_weight": 30,
            "exact_title_bonus": 15,
            "required_keywords": ["react"],
            "required_keyword_weight": 5,
            "preferred_keywords": ["aws"],
            "preferred_keyword_weight": 2,
            "negative_keywords": ["php"],
            "negative_keyword_weight": -10,
            "must_haves": [],
            "missing_must_have_penalty": -20,
            "seniority": {
                "target": "mid",
                "multipliers": {"intern": 0.2, "junior": 0.75, "mid": 1.0,
                                "senior": 0.7, "staff": 0.4, "principal": 0.3},
            },
            "sparse_description": {"min_chars": 400, "multiplier": 0.85},
        },
    }


def insert_job(conn, external_id, **overrides):
    base = {
        "title": "Software Engineer",
        "location": "New York, NY",
        "description": "We build react apps on aws. " * 20,
        "posted_at": "2026-07-10 00:00:00",
    }
    row = {**base, **overrides}
    conn.execute(
        """INSERT INTO jobs (company_id, external_id, title, location, description, posted_at)
           VALUES (1, ?, ?, ?, ?, ?)""",
        (external_id, row["title"], row["location"], row["description"], row["posted_at"]),
    )
    conn.commit()


def test_scores_passing_job_and_stores_breakdown(conn, profile):
    insert_job(conn, "j-pass")
    summary = rescore_all(conn, profile, now=NOW)
    assert summary == {
        "total": 1, "passed": 1, "rejected": 0, "skipped": 0, "rejections_by_gate": {},
    }
    row = conn.execute("SELECT * FROM jobs").fetchone()
    assert row["gate_failed"] == 0
    assert row["gate_reason"] is None
    assert row["score"] == 30 + 15 + 5 + 2  # title + exact + react + aws, mid x1.0
    breakdown = json.loads(row["score_breakdown"])
    assert breakdown["score"] == row["score"]
    assert breakdown["seniority"] == "mid"
    assert any("react" in c["reason"] for c in breakdown["components"])


def test_rejected_job_stores_reason_and_null_score(conn, profile):
    insert_job(conn, "j-fail", title="Staff Engineer", location="London")
    summary = rescore_all(conn, profile, now=NOW)
    assert summary["rejected"] == 1
    assert summary["rejections_by_gate"] == {"excluded-title": 1, "location": 1}
    row = conn.execute("SELECT * FROM jobs").fetchone()
    assert row["gate_failed"] == 1
    assert row["gate_reason"] == (
        "excluded-title: title contains 'staff'; "
        "location: 'London' matches none of allowed_locations"
    )
    assert row["score"] is None
    assert row["score_breakdown"] is None


def test_rescore_applies_profile_edits_and_flips_verdicts(conn, profile):
    insert_job(conn, "j-1")
    rescore_all(conn, profile, now=NOW)
    assert conn.execute("SELECT gate_failed FROM jobs").fetchone()[0] == 0

    profile["gates"]["excluded_title_keywords"].append("software")
    profile["scoring"]["required_keyword_weight"] = 50
    rescore_all(conn, profile, now=NOW)
    row = conn.execute("SELECT * FROM jobs").fetchone()
    assert row["gate_failed"] == 1
    assert "software" in row["gate_reason"]
    assert row["score"] is None

    # revert: the job comes back with the new weight applied
    profile["gates"]["excluded_title_keywords"].remove("software")
    rescore_all(conn, profile, now=NOW)
    row = conn.execute("SELECT * FROM jobs").fetchone()
    assert row["gate_failed"] == 0
    assert row["score"] == 30 + 15 + 50 + 2


def test_real_profile_yaml_drives_gates_and_scoring(conn):
    """Integration guard: the checked-in profile.yaml has every key we read."""
    real_profile = load_profile()
    insert_job(conn, "j-real", description="We build react and typescript apps. " * 20)
    insert_job(conn, "j-real-2", title="Recruiter", location="London")
    summary = rescore_all(conn, real_profile, now=NOW)
    assert summary["total"] == 2
    assert summary["passed"] == 1
    assert summary["rejected"] == 1


def _stored(conn):
    return [
        tuple(row) for row in conn.execute(
            "SELECT id, gate_failed, gate_reason, score, score_breakdown FROM jobs ORDER BY id"
        )
    ]


def test_second_rescore_writes_nothing(conn, profile):
    insert_job(conn, "j-pass")
    insert_job(conn, "j-reject", location="Berlin")
    rescore_all(conn, profile, now=NOW)
    before, writes = _stored(conn), conn.total_changes
    summary = rescore_all(conn, profile, now=NOW)
    assert conn.total_changes == writes  # unchanged results are not rewritten
    assert _stored(conn) == before
    assert (summary["total"], summary["passed"], summary["rejected"]) == (2, 1, 1)


def test_changed_profile_rewrites_only_what_changed(conn, profile):
    insert_job(conn, "j-pass")
    insert_job(conn, "j-reject", location="Berlin")
    rescore_all(conn, profile, now=NOW)
    writes = conn.total_changes
    profile["gates"]["allowed_locations"].append("Berlin")
    rescore_all(conn, profile, now=NOW)
    assert conn.total_changes == writes + 1
    assert [row[1] for row in _stored(conn)] == [0, 0]


def test_reads_in_chunks_cover_every_job(conn, profile, monkeypatch):
    from scoring import rescore

    monkeypatch.setattr(rescore, "_CHUNK", 2)
    for n in range(5):
        insert_job(conn, f"j-{n}", location="Berlin" if n % 2 else "New York, NY")
    summary = rescore_all(conn, profile, now=NOW)
    assert (summary["total"], summary["passed"], summary["rejected"]) == (5, 3, 2)
    assert all(row[1] is not None for row in _stored(conn))


# --- long-delisted jobs are skipped -----------------------------------------

def _seen(conn, external_id, days_ago):
    conn.execute(
        "UPDATE jobs SET last_seen = datetime(?, ?) WHERE external_id = ?",
        (NOW.strftime("%Y-%m-%d %H:%M:%S"), f"-{days_ago} days", external_id),
    )
    conn.commit()


def _skipping(profile, skip_days=30, gate_days=2):
    profile = {**profile, "gates": {**profile["gates"], "delisted_after_days": gate_days}}
    profile["maintenance"] = {"rescore_skip_unseen_days": skip_days}
    return profile


def test_rescore_skips_long_delisted_jobs_but_still_counts_them(conn, profile):
    profile = _skipping(profile)
    insert_job(conn, "old"); _seen(conn, "old", 45)
    insert_job(conn, "recent"); _seen(conn, "recent", 10)
    insert_job(conn, "live"); _seen(conn, "live", 0)
    first = rescore_all(conn, profile, now=NOW)  # nothing stored yet, so nothing to skip
    assert first["skipped"] == 0 and first["rejected"] == 2
    stale = "delisted: frozen marker"
    conn.execute("UPDATE jobs SET gate_reason = ? WHERE external_id IN ('old', 'recent')", (stale,))
    conn.commit()

    summary = rescore_all(conn, profile, now=NOW)
    assert summary["skipped"] == 1
    assert (summary["total"], summary["passed"], summary["rejected"]) == (3, 1, 2)
    assert summary["rejections_by_gate"]["delisted"] == 2
    reasons = dict(conn.execute("SELECT external_id, gate_reason FROM jobs").fetchall())
    assert reasons["old"] == stale                      # left alone
    assert reasons["recent"].startswith("delisted: last seen")  # still refreshed


def test_skip_is_off_without_the_setting_or_the_delisted_gate(conn, profile):
    insert_job(conn, "old"); _seen(conn, "old", 45)
    on = _skipping(profile)
    rescore_all(conn, on, now=NOW)
    assert rescore_all(conn, on, now=NOW)["skipped"] == 1
    assert rescore_all(conn, _skipping(profile, skip_days=0), now=NOW)["skipped"] == 0
    # Gate switched off: the job must be re-read, and it passes again.
    off = rescore_all(conn, _skipping(profile, gate_days=0), now=NOW)
    assert off["skipped"] == 0 and off["passed"] == 1


def test_a_longer_delisted_gate_outranks_the_skip_setting(conn, profile):
    insert_job(conn, "old"); _seen(conn, "old", 45)
    rescore_all(conn, _skipping(profile), now=NOW)
    summary = rescore_all(conn, _skipping(profile, skip_days=30, gate_days=60), now=NOW)
    assert summary["skipped"] == 0 and summary["passed"] == 1


def test_tracked_and_relisted_jobs_are_never_skipped(conn, profile):
    profile = _skipping(profile)
    insert_job(conn, "tracked"); _seen(conn, "tracked", 45)
    insert_job(conn, "back"); _seen(conn, "back", 45)
    rescore_all(conn, profile, now=NOW)
    job_id = conn.execute("SELECT id FROM jobs WHERE external_id = 'tracked'").fetchone()[0]
    db.create_application(conn, job_id)
    _seen(conn, "back", 0)  # a sweep saw it again
    summary = rescore_all(conn, profile, now=NOW)
    assert summary["skipped"] == 0
    rows = {r["external_id"]: r for r in conn.execute("SELECT * FROM jobs")}
    assert rows["tracked"]["score"] is not None   # tracked jobs keep a fresh score
    assert rows["back"]["gate_failed"] == 0


def test_never_scored_jobs_are_read_even_when_long_unseen(conn, profile):
    # NULL gate columns must not fall through the skip filter.
    insert_job(conn, "new-but-old"); _seen(conn, "new-but-old", 45)
    summary = rescore_all(conn, _skipping(profile), now=NOW)
    assert (summary["total"], summary["skipped"], summary["rejected"]) == (1, 0, 1)
    assert conn.execute("SELECT gate_failed FROM jobs").fetchone()[0] == 1
