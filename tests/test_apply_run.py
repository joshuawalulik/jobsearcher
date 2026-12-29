"""Tests for the batch application-run staging CLI helpers."""

import pytest

import apply_run
import db


@pytest.fixture
def conn(tmp_path):
    connection = db.get_connection(tmp_path / "test.db")
    db.init_db(connection)
    connection.execute(
        "INSERT INTO companies (id, name, ats_type, slug) VALUES (1, 'Acme', 'greenhouse', 'acme')"
    )
    for i, score in ((1, 50), (2, 40), (3, 30)):
        connection.execute(
            """INSERT INTO jobs (id, company_id, external_id, title, url, score,
                                 gate_failed, dismissed, description)
               VALUES (?, 1, ?, ?, ?, ?, 0, 0, 'JD text')""",
            (i, f"j{i}", f"Engineer {i}", f"https://acme.example/{i}", score),
        )
    connection.commit()
    yield connection
    connection.close()


def test_top_untracked_orders_by_score_and_skips_tracked(conn):
    db.create_application(conn, 1)  # tracked: must not be listed
    rows = apply_run.top_untracked(conn, 5)
    assert [r["id"] for r in rows] == [2, 3]
    assert apply_run.top_untracked(conn, 1)[0]["id"] == 2


def test_applications_dir_prefers_profile_home(tmp_path):
    assert apply_run.applications_dir(
        {"workflow": {"home": str(tmp_path)}}
    ) == tmp_path / "Applications"
    fallback = apply_run.applications_dir({})
    assert fallback.name == "Applications"
    assert fallback.parent.name == "ResumesAndJobSearch"


def test_start_job_tracks_and_writes_role_folder(conn, tmp_path):
    info = apply_run.start_job(conn, 2, root=tmp_path)
    assert info["url"] == "https://acme.example/2"
    assert info["folder"] == tmp_path / "Acme" / "Engineer 2"
    assert info["basename"] == "Joshua_Walulik_Resume_Acme_v1"
    job_md = (info["folder"] / f"job_{info['app_id']}.md").read_text()
    assert "apply here: https://acme.example/2" in job_md
    assert "JD text" in job_md
    # The job is now tracked in considering.
    app = conn.execute(
        "SELECT * FROM applications WHERE id = ?", (info["app_id"],)
    ).fetchone()
    assert app["lane"] == "considering"

    # Re-running reuses the application instead of duplicating.
    again = apply_run.start_job(conn, 2, root=tmp_path)
    assert again["app_id"] == info["app_id"]
    assert conn.execute("SELECT COUNT(*) c FROM applications").fetchone()["c"] == 1

    with pytest.raises(ValueError, match="no job"):
        apply_run.start_job(conn, 999, root=tmp_path)


def test_mark_applied_moves_lane_and_reports_missing(conn, tmp_path):
    info_a = apply_run.start_job(conn, 2, root=tmp_path)
    moved = apply_run.mark_applied(conn, [info_a["app_id"], 999])
    assert moved == [info_a["app_id"]]
    row = conn.execute(
        "SELECT lane, applied_at FROM applications WHERE id = ?", (info_a["app_id"],)
    ).fetchone()
    assert row["lane"] == "applied"
    assert row["applied_at"] is not None


def test_mark_ready_moves_lane(conn, tmp_path):
    info = apply_run.start_job(conn, 2, root=tmp_path)
    assert apply_run.mark_ready(conn, [info["app_id"], 999]) == [info["app_id"]]
    row = conn.execute(
        "SELECT lane, applied_at FROM applications WHERE id = ?", (info["app_id"],)
    ).fetchone()
    assert row["lane"] == "ready"
    assert row["applied_at"] is None  # only the applied lane stamps it


def test_resume_build_mark_ready_from_yaml_stem(conn, tmp_path):
    import resume_build
    info = apply_run.start_job(conn, 2, root=tmp_path)
    app_id = info["app_id"]
    resume_build.mark_ready(tmp_path / f"resume_{app_id}.yaml", conn)
    assert conn.execute(
        "SELECT lane FROM applications WHERE id = ?", (app_id,)
    ).fetchone()["lane"] == "ready"
    # A re-render never demotes a card that has moved on.
    db.set_application_lane(conn, app_id, "applied")
    resume_build.mark_ready(tmp_path / f"resume_{app_id}.yaml", conn)
    assert conn.execute(
        "SELECT lane FROM applications WHERE id = ?", (app_id,)
    ).fetchone()["lane"] == "applied"
    # Ad-hoc yaml names without an app id are left alone (no crash).
    resume_build.mark_ready(tmp_path / "resume_globex_custom.yaml", conn)


def test_mark_skipped_moves_lane(conn, tmp_path):
    info = apply_run.start_job(conn, 3, root=tmp_path)
    assert apply_run.mark_skipped(conn, [info["app_id"], 999]) == [info["app_id"]]
    row = conn.execute(
        "SELECT lane FROM applications WHERE id = ?", (info["app_id"],)
    ).fetchone()
    assert row["lane"] == "skipped"
    # Skipped cards can be untracked straight back to plain matches.
    assert db.untrack_application(conn, info["app_id"]) is True


def test_find_company_dir_reuses_name_variants(tmp_path):
    (tmp_path / "globex").mkdir()
    (tmp_path / "hooli").mkdir()
    assert apply_run.find_company_dir(tmp_path, "Globex Corp") == tmp_path / "globex"
    # No normalized containment match -> new folder named after company.
    assert apply_run.find_company_dir(tmp_path, "Initech") == tmp_path / "Initech"
    # _archive and hidden folders are never matched.
    (tmp_path / "_archive").mkdir()
    assert apply_run.find_company_dir(tmp_path, "Archive Co") == tmp_path / "Archive Co"


def test_find_company_dir_never_matches_inside_a_word(tmp_path):
    # A short folder that is only the first letters of another company's
    # first word is a different company: staging must not reuse it (or
    # its resume version counter).
    (tmp_path / "ACME").mkdir()
    assert (
        apply_run.find_company_dir(tmp_path, "Acmeworks Analytics")
        == tmp_path / "Acmeworks Analytics"
    )
    # Same in the other direction: a short company name is not a longer
    # folder's first letters.
    (tmp_path / "Globexhood").mkdir()
    assert apply_run.find_company_dir(tmp_path, "Glo") == tmp_path / "Glo"


def test_find_company_dir_prefers_exact_match_over_shorter_variant(tmp_path):
    (tmp_path / "ACME").mkdir()
    (tmp_path / "Acmeworks Analytics").mkdir()
    assert (
        apply_run.find_company_dir(tmp_path, "Acmeworks Analytics")
        == tmp_path / "Acmeworks Analytics"
    )
    assert apply_run.find_company_dir(tmp_path, "Acme") == tmp_path / "ACME"
    # An exact match beats a shorter leading-words match too.
    (tmp_path / "initech").mkdir()
    (tmp_path / "Initech Labs").mkdir()
    assert (
        apply_run.find_company_dir(tmp_path, "Initech Labs")
        == tmp_path / "Initech Labs"
    )


def test_find_company_dir_keeps_real_variants(tmp_path):
    for name in ("The Daily Planet", "umbrella", "Hooli Inc", "Vandelaycom",
                 "acme co", "stark"):
        (tmp_path / name).mkdir()
    # Case, spacing and punctuation differences.
    assert (
        apply_run.find_company_dir(tmp_path, "the daily-planet")
        == tmp_path / "The Daily Planet"
    )
    assert apply_run.find_company_dir(tmp_path, "AcmeCo") == tmp_path / "acme co"
    assert apply_run.find_company_dir(tmp_path, "Vandelay.com") == tmp_path / "Vandelaycom"
    # Extra words on the company side: the folder is its leading words.
    assert (
        apply_run.find_company_dir(tmp_path, "Umbrella Entertainment and Media")
        == tmp_path / "umbrella"
    )
    # Fewer words on the company side: the company is the folder's leading words.
    assert apply_run.find_company_dir(tmp_path, "Hooli") == tmp_path / "Hooli Inc"
    # A slug-style glued company name has no word ends to check, so a
    # short folder still serves it.
    assert apply_run.find_company_dir(tmp_path, "Starkindustries") == tmp_path / "stark"
    assert apply_run.find_company_dir(tmp_path, "Starkfbg") == tmp_path / "stark"


def test_lookalike_folder_does_not_lend_its_version_counter(tmp_path):
    # The misfile this guards: staging reused a lookalike company's folder
    # and continued its _v<N> counter.
    other = tmp_path / "Acme" / "old role"
    other.mkdir(parents=True)
    (other / "Joshua_Walulik_Resume_Acme_v1.pdf").touch()
    company = tmp_path / "Acmeworks Analytics"
    assert apply_run.next_resume_version(
        apply_run.find_company_dir(tmp_path, "Acmeworks Analytics")
    ) == 1
    assert apply_run.find_company_dir(tmp_path, "Acmeworks Analytics") == company


def test_next_resume_version_scans_company_tree(tmp_path):
    company = tmp_path / "acme"
    (company / "old role").mkdir(parents=True)
    (company / "old role" / "Joshua_Walulik_Resume_Acme_v3.docx").write_text("x")
    (company / "Joshua_Walulik_Resume_Acme_v1.pdf").write_text("x")
    assert apply_run.next_resume_version(company) == 4
    assert apply_run.next_resume_version(tmp_path / "missing") == 1


def test_start_job_scores_unscored_job(conn, tmp_path, monkeypatch):
    # Gate-failed jobs arrive unscored; start must score them like the
    # app's track route so the staged job file carries a breakdown.
    conn.execute(
        """INSERT INTO jobs (id, company_id, external_id, title, url, score,
                             gate_failed, dismissed, description)
           VALUES (9, 1, 'j9', 'Software Engineer', 'https://acme.example/9',
                   NULL, 1, 0, 'Build products with react and typescript')"""
    )
    conn.commit()
    import scrapers.sweep

    monkeypatch.setattr(
        scrapers.sweep,
        "load_profile",
        lambda *a, **k: {
            "companies": [{"ats": "greenhouse", "slug": "acme", "weight": 1.5}],
            "scoring": {
                "target_titles": ["Software Engineer"],
                "title_match_weight": 30,
                "exact_title_bonus": 15,
                "required_keywords": ["react", "typescript"],
                "required_keyword_weight": 5,
                "preferred_keywords": [],
                "preferred_keyword_weight": 2,
                "negative_keywords": [],
                "negative_keyword_weight": -10,
                "must_haves": [],
                "missing_must_have_penalty": -20,
                "seniority": {"target": "mid", "multipliers": {"mid": 1.0}},
                "sparse_description": {"min_chars": 1, "multiplier": 0.85},
            },
        },
    )
    info = apply_run.start_job(conn, 9, root=tmp_path)
    row = conn.execute("SELECT score, score_breakdown FROM jobs WHERE id = 9").fetchone()
    assert row["score"] is not None and row["score"] > 0
    assert "react" in row["score_breakdown"]
    job_md = (info["folder"] / f"job_{info['app_id']}.md").read_text()
    assert f"- score: {row['score']}" in job_md
    assert "required keyword" in job_md

    # Already-scored jobs are left untouched (score 40 from the fixture).
    apply_run.start_job(conn, 2, root=tmp_path)
    assert conn.execute("SELECT score FROM jobs WHERE id = 2").fetchone()["score"] == 40


# --- resume version on the card ---------------------------------------------------


@pytest.mark.parametrize("basename, label", [
    ("Joshua_Walulik_Resume_Acme_v2", "Acme_v2"),
    ("Joshua_Walulik_Resume_General_v11", "General_v11"),
    ("Joshua_Walulik_Resume", None),               # the submitted marker
    ("Joshua_Walulik_Resume_Acme", None),          # no version number
    ("resume_12", None),
])
def test_version_label(basename, label):
    assert apply_run.version_label(basename) == label


def _staged(conn, tmp_path):
    job_id = conn.execute("SELECT id FROM jobs ORDER BY score DESC LIMIT 1").fetchone()["id"]
    return apply_run.start_job(conn, job_id, tmp_path)


def _version_of(conn, app_id):
    return conn.execute("SELECT resume_version FROM applications WHERE id = ?", (app_id,)).fetchone()[0]


def test_applied_reads_the_newest_versioned_pdf_in_the_role_folder(conn, tmp_path):
    info = _staged(conn, tmp_path)
    folder = info["folder"]
    for name in ("Joshua_Walulik_Resume_Acme_v1.pdf", "Joshua_Walulik_Resume_Acme_v2.pdf",
                 "Joshua_Walulik_Resume_Acme_v2.docx", "Joshua_Walulik_Resume.pdf"):
        (folder / name).write_text("x")
    assert apply_run.role_folder(conn, info["app_id"], tmp_path) == folder
    assert apply_run.fill_resume_version(conn, info["app_id"], tmp_path) == "Acme_v2"
    assert _version_of(conn, info["app_id"]) == "Acme_v2"


def test_applied_keeps_a_version_already_on_the_card(conn, tmp_path):
    info = _staged(conn, tmp_path)
    db.set_resume_version(conn, info["app_id"], "Acme_v1")
    (info["folder"] / "Joshua_Walulik_Resume_Acme_v3.pdf").write_text("x")
    assert apply_run.fill_resume_version(conn, info["app_id"], tmp_path) == "Acme_v1"
    # Named outright, it replaces what was there.
    assert apply_run.fill_resume_version(conn, info["app_id"], tmp_path, "Acme_v3") == "Acme_v3"
    assert _version_of(conn, info["app_id"]) == "Acme_v3"


def test_applied_sets_nothing_it_cannot_read(conn, tmp_path):
    info = _staged(conn, tmp_path)
    assert apply_run.fill_resume_version(conn, info["app_id"], tmp_path) is None
    # Two different names at the same top number: only the user knows.
    for name in ("Joshua_Walulik_Resume_Acme_v2.pdf", "Joshua_Walulik_Resume_General_v2.pdf"):
        (info["folder"] / name).write_text("x")
    assert apply_run.fill_resume_version(conn, info["app_id"], tmp_path) is None
    assert _version_of(conn, info["app_id"]) is None
    assert apply_run.fill_resume_version(conn, 999, tmp_path) is None


def test_a_build_records_its_version_until_the_application_is_in(conn, tmp_path):
    import resume_build
    info = _staged(conn, tmp_path)
    app_id = info["app_id"]
    yaml_path = tmp_path / f"resume_{app_id}.yaml"
    resume_build.record_version(yaml_path, "Joshua_Walulik_Resume_Acme_v1", conn)
    assert _version_of(conn, app_id) == "Acme_v1"
    resume_build.record_version(yaml_path, "Joshua_Walulik_Resume_Acme_v2", conn)
    assert _version_of(conn, app_id) == "Acme_v2"
    # A scratch render and an unversioned name change nothing.
    resume_build.record_version(tmp_path / "draft.yaml", "Joshua_Walulik_Resume_Acme_v9", conn)
    resume_build.record_version(yaml_path, None, conn)
    assert _version_of(conn, app_id) == "Acme_v2"
    # Once submitted, a later render never rewrites what was sent.
    apply_run.mark_applied(conn, [app_id])
    resume_build.record_version(yaml_path, "Joshua_Walulik_Resume_Acme_v3", conn)
    assert _version_of(conn, app_id) == "Acme_v2"


def test_another_companys_own_folder_is_never_lent_out(tmp_path):
    # 'ACME' is a whole leading word of 'Acme Street', so the variant rule
    # alone would hand that folder (and its version counter) over.
    (tmp_path / "ACME").mkdir()
    assert apply_run.find_company_dir(tmp_path, "Acme Street") == tmp_path / "ACME"
    known = ["ACME", "Acme Street", "Globex"]
    assert apply_run.find_company_dir(tmp_path, "Acme Street", known) == tmp_path / "Acme Street"
    # The folder's own company still gets it, and so does a real variant
    # of a name nobody else holds.
    assert apply_run.find_company_dir(tmp_path, "Acme", known) == tmp_path / "ACME"
    (tmp_path / "globex").mkdir()
    assert apply_run.find_company_dir(tmp_path, "Globex Corp", ["ACME", "Globex Corp"]) == tmp_path / "globex"


def test_start_job_keeps_lookalike_companies_apart(conn, tmp_path):
    conn.execute("INSERT INTO companies (id, name, ats_type, slug) VALUES (2, 'Acme Street', 'greenhouse', 'acmestreet')")
    conn.execute(
        """INSERT INTO jobs (id, company_id, external_id, title, url, score, gate_failed, dismissed, description)
           VALUES (9, 2, 'j9', 'Engineer 9', 'https://acmestreet.example/9', 45, 0, 0, 'JD text')""")
    conn.commit()
    first = apply_run.start_job(conn, 1, root=tmp_path)
    (first["folder"] / "Joshua_Walulik_Resume_Acme_v1.pdf").write_text("x")
    second = apply_run.start_job(conn, 9, root=tmp_path)
    assert second["folder"] == tmp_path / "Acme Street" / "Engineer 9"
    assert second["basename"] == "Joshua_Walulik_Resume_AcmeStreet_v1"
