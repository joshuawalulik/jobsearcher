"""Backup: one dated archive of everything that exists nowhere else.

The database, the config, saved conversations and this repo's history sit
on one disk. After each scheduled sweep, run() writes them as a single
compressed archive into backup.dir (a synced folder, or any folder off
this disk) and keeps the newest backup.keep days.

Run as: python -m backup            write today's archive now
        python -m backup --list     show the archives kept
        python -m backup --dest DIR write into another folder, once

All settings are in profile.yaml under backup:. An empty dir means off.
"""

import argparse
import os
import re
import sqlite3
import subprocess  # nosec B404: runs git to bundle the repo's history
import sys
import tarfile
import tempfile
from datetime import date
from pathlib import Path

import db
from scrapers.sweep import load_profile

ROOT = Path(__file__).parent
PREFIX = "jobsearcher-"
SUFFIX = ".tar.gz"
_ARCHIVE = re.compile(rf"^{re.escape(PREFIX)}(\d{{4}}-\d{{2}}-\d{{2}}){re.escape(SUFFIX)}$")
BUNDLE_TIMEOUT_SECONDS = 120

RESTORE = """JobSearcher backup, written {day}.

To restore onto a new machine:
  1. repo.bundle is the code and its history: git clone repo.bundle JobSearcher
  2. Copy data/, config/ and any other folders here over that checkout.
     data/jobs.db is the tracker database, complete as of this backup.
  3. Make a virtual environment and install requirements.txt, then start
     the app as the repo's README or notes describe.
Files missing from this archive did not exist when it was written.
"""


def settings(profile: dict) -> dict:
    return profile.get("backup") or {}


def destination(cfg: dict) -> Path | None:
    """The folder archives go to, or None when backups are off."""
    raw = str(cfg.get("dir") or "").strip()
    return Path(raw).expanduser() if raw else None


def archive_name(day: date) -> str:
    return f"{PREFIX}{day.isoformat()}{SUFFIX}"


def archives(names: list[str]) -> list[str]:
    """The backup archives among a folder's file names, oldest first."""
    return sorted(name for name in names if _ARCHIVE.match(name))


def to_prune(names: list[str], keep: int) -> list[str]:
    """Archives past the newest keep. keep of 0 or less keeps everything."""
    found = archives(names)
    if keep <= 0 or len(found) <= keep:
        return []
    return found[: len(found) - keep]


def _copy_database(db_path: Path, dest: Path) -> None:
    """A consistent copy of a database that may be mid-write (SQLite's own
    backup, so it is safe beside a running sweep or the web app)."""
    source = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        target = sqlite3.connect(dest)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()


def _bundle_repo(root: Path, dest: Path) -> bool:
    """The repo's whole history as one file. False when root isn't a
    repository or git fails; the backup goes on without it."""
    try:
        result = subprocess.run(  # nosec B603 B607
            ["git", "bundle", "create", str(dest), "--all"],
            cwd=root, capture_output=True, timeout=BUNDLE_TIMEOUT_SECONDS,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and dest.is_file()


def run(profile: dict, *, root: Path = ROOT, db_path: Path | None = None,
        dest: Path | None = None, today: date | None = None) -> dict | None:
    """Write today's archive and prune old ones.

    Returns {path, bytes, kept, pruned, missing, history}, or None when
    backups are off. A second run on the same day replaces that day's
    archive, so the newest state wins.
    """
    cfg = settings(profile)
    dest = dest or destination(cfg)
    if dest is None:
        return None
    today = today or date.today()
    db_path = db_path or db.DB_PATH
    dest.mkdir(parents=True, exist_ok=True)
    final = dest / archive_name(today)
    partial = dest / (final.name + ".partial")
    missing: list[str] = []

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        with tarfile.open(partial, "w:gz") as tar:
            if Path(db_path).is_file():
                _copy_database(Path(db_path), work / "jobs.db")
                tar.add(work / "jobs.db", arcname="data/jobs.db")
            else:
                missing.append("data/jobs.db")
            for entry in cfg.get("include") or []:
                source = root / entry
                # Only paths inside the project: an include can't reach out.
                if ".." in Path(entry).parts or Path(entry).is_absolute():
                    missing.append(f"{entry} (outside the project, skipped)")
                elif source.exists():
                    tar.add(source, arcname=str(entry))
                else:
                    missing.append(str(entry))
            history = bool(cfg.get("repo_history", True)) and _bundle_repo(
                root, work / "repo.bundle")
            if history:
                tar.add(work / "repo.bundle", arcname="repo.bundle")
            note = work / "RESTORE.txt"
            note.write_text(RESTORE.format(day=today.isoformat()))
            tar.add(note, arcname="RESTORE.txt")
    os.chmod(partial, 0o600)  # the archive holds the config, secrets included
    os.replace(partial, final)

    pruned = to_prune([p.name for p in dest.iterdir()], int(cfg.get("keep", 7)))
    for name in pruned:
        (dest / name).unlink()
    return {
        "path": final,
        "bytes": final.stat().st_size,
        "kept": len(archives([p.name for p in dest.iterdir()])),
        "pruned": pruned,
        "missing": missing,
        "history": history,
    }


def format_result(result: dict | None) -> str:
    if result is None:
        return "Backup is off (backup.dir is empty in profile.yaml)."
    line = (f"Backed up to {result['path']}: {result['bytes'] / 1_000_000:.0f} MB, "
            f"{result['kept']} kept")
    if result["pruned"]:
        line += f", {len(result['pruned'])} old removed"
    if not result["history"]:
        line += "; repo history NOT included"
    if result["missing"]:
        line += "; not found: " + ", ".join(result["missing"])
    return line + "."


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m backup",
        description="Write a dated archive of the database, config and repo history.",
    )
    parser.add_argument("--dest", metavar="DIR", help="write into this folder instead of backup.dir")
    parser.add_argument("--list", action="store_true", help="show the archives kept and write nothing")
    args = parser.parse_args(argv or [])
    profile = load_profile()
    dest = Path(args.dest).expanduser() if args.dest else destination(settings(profile))
    if args.list:
        if dest is None or not dest.is_dir():
            print("No backup folder yet.")
            return 0
        for name in archives([p.name for p in dest.iterdir()]):
            print(f"  {name}  {(dest / name).stat().st_size / 1_000_000:.0f} MB")
        return 0
    result = run(profile, dest=dest)
    print(format_result(result))
    return 0 if result is not None else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
