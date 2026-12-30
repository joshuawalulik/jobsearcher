"""Backup: one dated archive of the database, config and repo history."""

import sqlite3
import subprocess
import tarfile
from datetime import date

import pytest

import autosweep
import backup

DAY = date(2026, 3, 9)


@pytest.fixture
def project(tmp_path):
    """A small project folder with a database, config and a conversation."""
    root = tmp_path / "project"
    (root / "config").mkdir(parents=True)
    (root / "data" / "conversations").mkdir(parents=True)
    (root / "config" / "profile.yaml").write_text("companies: []\n")
    (root / "data" / "conversations" / "acme.md").write_text("hello\n")
    conn = sqlite3.connect(root / "data" / "jobs.db")
    conn.execute("CREATE TABLE jobs (id INTEGER PRIMARY KEY, title TEXT)")
    conn.execute("INSERT INTO jobs (title) VALUES ('Software Engineer')")
    conn.commit()
    conn.close()
    return root


def profile(dest, **extra):
    return {"backup": {"dir": str(dest), "keep": 7,
                       "include": ["config", "data/conversations"],
                       "repo_history": False, **extra}}


def run(project, cfg, day=DAY):
    return backup.run(cfg, root=project, db_path=project / "data" / "jobs.db", today=day)


def test_the_archive_holds_the_database_and_the_included_paths(project, tmp_path):
    dest = tmp_path / "out"
    result = run(project, profile(dest))
    assert result["path"] == dest / "jobsearcher-2026-03-09.tar.gz"
    assert result["missing"] == [] and result["kept"] == 1
    with tarfile.open(result["path"]) as tar:
        names = tar.getnames()
        tar.extractall(tmp_path / "restored", filter="data")
    assert {"data/jobs.db", "config/profile.yaml", "data/conversations/acme.md",
            "RESTORE.txt"} <= set(names)
    restored = sqlite3.connect(tmp_path / "restored" / "data" / "jobs.db")
    assert restored.execute("SELECT title FROM jobs").fetchone()[0] == "Software Engineer"
    restored.close()
    # The archive holds the config, so only its owner can read it.
    assert result["path"].stat().st_mode & 0o077 == 0
    assert not list(dest.glob("*.partial"))


def test_a_second_run_the_same_day_replaces_that_days_archive(project, tmp_path):
    dest = tmp_path / "out"
    run(project, profile(dest))
    (project / "data" / "conversations" / "globex.md").write_text("later\n")
    result = run(project, profile(dest))
    assert result["kept"] == 1
    with tarfile.open(result["path"]) as tar:
        assert "data/conversations/globex.md" in tar.getnames()


def test_only_the_newest_days_are_kept(project, tmp_path):
    dest = tmp_path / "out"
    for day in range(1, 6):
        result = run(project, profile(dest, keep=3), date(2026, 3, day))
    assert result["pruned"] == ["jobsearcher-2026-03-02.tar.gz"]
    assert sorted(p.name for p in dest.iterdir()) == [
        f"jobsearcher-2026-03-0{d}.tar.gz" for d in (3, 4, 5)]


@pytest.mark.parametrize("keep, pruned", [(0, []), (2, ["jobsearcher-2026-03-01.tar.gz"]), (9, [])])
def test_to_prune_never_touches_other_files(keep, pruned):
    names = ["notes.txt", "jobsearcher-2026-03-02.tar.gz", "jobsearcher-2026-03-01.tar.gz",
             "jobsearcher-2026-03-03.tar.gz", "jobsearcher-old.tar.gz"]
    assert backup.to_prune(names, keep) == pruned


def test_a_missing_path_is_reported_and_an_outside_one_is_refused(project, tmp_path):
    cfg = profile(tmp_path / "out", include=["config", "recruiter", "../elsewhere", "/etc"])
    result = run(project, cfg)
    assert result["missing"] == ["recruiter", "../elsewhere (outside the project, skipped)",
                                 "/etc (outside the project, skipped)"]
    assert "not found: recruiter" in backup.format_result(result)


def test_repo_history_goes_in_as_a_bundle(project, tmp_path):
    env = {"GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "Alex J. Candidate", "GIT_AUTHOR_EMAIL": "alex@example.com",
           "GIT_COMMITTER_NAME": "Alex J. Candidate", "GIT_COMMITTER_EMAIL": "alex@example.com",
           "PATH": "/usr/bin:/bin:/opt/homebrew/bin"}
    for args in (["init", "-q", "-b", "main"], ["add", "config"], ["commit", "-q", "-m", "first"]):
        subprocess.run(["git", *args], cwd=project, check=True, env=env)
    result = run(project, profile(tmp_path / "out", repo_history=True))
    assert result["history"] is True
    with tarfile.open(result["path"]) as tar:
        assert "repo.bundle" in tar.getnames()


def test_a_folder_that_is_no_repo_still_backs_up(project, tmp_path):
    result = run(project, profile(tmp_path / "out", repo_history=True))
    assert result["history"] is False
    assert "repo history NOT included" in backup.format_result(result)


def test_off_without_a_folder(project):
    assert run(project, {"backup": {"dir": ""}}) is None
    assert run(project, {}) is None
    assert "off" in backup.format_result(None)


def test_the_sweeps_backup_step_is_never_fatal(monkeypatch, capsys):
    monkeypatch.setattr(backup, "run", lambda profile: 1 / 0)
    autosweep._backup({})
    assert "Backup failed" in capsys.readouterr().out
    monkeypatch.setattr(backup, "run", lambda profile: None)
    autosweep._backup({})
    assert capsys.readouterr().out == ""
