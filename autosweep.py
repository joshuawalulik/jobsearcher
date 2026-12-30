"""Automated sweep + rescore, run on a schedule by launchd.

Run as: .venv/bin/python -m autosweep
(installed via launchd/com.jobsearcher.sweep.plist; output appends to
data/sweep.log)

The rescore is not optional: the matches feed only shows scored jobs, so
a sweep without a rescore leaves new postings invisible.
"""

import time
from datetime import datetime, timezone

import backup
import contact_sync
import db
import email_sync
import recommend_run
from scoring.rescore import rescore_all
from scrapers import sweep


def _timed(label: str, step, timings: dict | None = None, detail=None):
    """Run one step and log how long it took, as soon as it ends.

    Printed per step, not as one closing line, so a run that hangs still
    shows in sweep.log which steps finished and how long each took.
    """
    started = time.monotonic()
    try:
        result = step()
    finally:
        seconds = round(time.monotonic() - started, 1)
        if timings is not None:
            timings[label] = seconds
    extra = detail(result) if detail else ""
    print(f"  time: {label} {seconds:.1f}s" + (f" ({extra})" if extra else ""), flush=True)
    return result


def sweep_and_rescore(conn, profile: dict) -> dict:
    """Sweep all boards, rescore everything, record the run in sweep_runs.

    Shared by the launchd job and the UI sweep button. Returns
    {"sweep": ..., "rescore": ..., "copies": ..., "recommend": ...}: the
    two summary dicts, how many feed rows were dismissed as copies of a
    tracked posting, and the recommendation step's summary (None if it is
    switched off or failed; it never fails the sweep).
    """
    started = datetime.now(timezone.utc)
    timings: dict[str, float] = {}
    swept = _timed("sweep", lambda: sweep.run(conn, profile), timings, sweep.format_timing)
    rescored = _timed(
        "rescore", lambda: rescore_all(conn, profile, now=datetime.now(timezone.utc)), timings,
        lambda r: f"{r.get('skipped', 0)} long-delisted jobs skipped",
    )
    run_id = db.record_sweep_run(
        conn,
        started_at=started.strftime("%Y-%m-%d %H:%M:%S"),
        companies=swept["companies"],
        jobs_seen=swept["seen"],
        jobs_new=swept["new"],
        errors=swept["errors"],
        rescore_total=rescored["total"],
        rescore_passed=rescored["passed"],
        rescore_rejected=rescored["rejected"],
    )
    copies = _timed("tracked copies", lambda: _dismiss_copies(conn, profile), timings)
    recommended = _timed("recommendations", lambda: _recommend(conn, profile, run_id), timings)
    return {
        "sweep": swept, "rescore": rescored, "copies": copies, "recommend": recommended,
        "timings": timings,
    }


def _dismiss_copies(conn, profile: dict) -> int:
    """Dismiss feed rows that are a tracked posting under another row.
    Never fatal: a failure here must not lose the sweep."""
    try:
        return recommend_run.dismiss_copies(conn, profile)
    except Exception as exc:
        print(f"Dismissing tracked copies failed: {exc}", flush=True)
        return 0


def _recommend(conn, profile: dict, run_id: int) -> dict | None:
    """Build this run's recommendation list; never fatal."""
    try:
        return recommend_run.build(conn, profile, run_id)
    except Exception as exc:
        print(f"Recommendations failed: {exc}", flush=True)
        return None


def _trim_descriptions(conn, profile: dict) -> None:
    """Blank long-delisted postings' descriptions; never fatal."""
    days = (profile.get("maintenance") or {}).get("trim_descriptions_after_days", 0)
    if not days:
        return
    try:
        count = db.trim_old_descriptions(conn, days)
        print(f"Trimmed {count} descriptions of postings unseen for {days}+ days.", flush=True)
    except Exception as exc:
        print(f"Description trim failed: {exc}", flush=True)


def _refresh_statistics(conn) -> None:
    """Refresh the query planner's table statistics; never fatal."""
    try:
        db.refresh_statistics(conn)
    except Exception as exc:
        print(f"Table statistics failed: {exc}", flush=True)


def main() -> None:
    started = datetime.now(timezone.utc)
    print(f"=== autosweep {started.isoformat(timespec='seconds')} ===", flush=True)
    profile = sweep.load_profile()
    conn = db.get_connection()
    try:
        db.enable_wal(conn)
        db.init_db(conn)
        summary = sweep_and_rescore(conn, profile)
        print(sweep.format_summary(summary["sweep"]), flush=True)
        rescored = summary["rescore"]
        print(
            f"Rescored {rescored['total']} jobs: {rescored['passed']} passed gates, "
            f"{rescored['rejected']} rejected.",
            flush=True,
        )
        if summary["copies"]:
            print(
                f"Dismissed {summary['copies']} feed jobs that copy a tracked posting "
                "(listed on the Dismissed page).",
                flush=True,
            )
        if (profile.get("recommend") or {}).get("enabled"):
            print(recommend_run.format_summary(summary["recommend"]), flush=True)
        _timed("description trim", lambda: _trim_descriptions(conn, profile))
        _timed("table statistics", lambda: _refresh_statistics(conn))
        _timed("email sync", lambda: _email_sync(conn, profile))
        _timed("contact mail sync", lambda: _contact_sync(conn, profile))
    finally:
        conn.close()
    _timed("backup", lambda: _backup(profile))
    _timed("dependency pull", _pull_dependency_bump)
    total = (datetime.now(timezone.utc) - started).total_seconds()
    print(f"  time: whole run {int(total // 60)}m {int(total % 60):02d}s", flush=True)


def _email_sync(conn, profile: dict) -> None:
    """Inbox → tracker suggestions after the sweep; never fatal, and
    silently skipped until config/secrets.yaml exists."""
    secrets = email_sync.load_secrets()
    if not (profile.get("email") or {}).get("enabled") or secrets is None:
        return
    try:
        print(email_sync.format_summary(email_sync.sync(conn, profile, secrets=secrets)), flush=True)
    except Exception as exc:
        print(f"Email sync failed: {exc}", flush=True)


def _contact_sync(conn, profile: dict) -> None:
    """Contacts' mail → the interaction log; never fatal, and silently
    skipped until config/secrets.yaml exists."""
    secrets = email_sync.load_secrets()
    if not (profile.get("contact_sync") or {}).get("enabled") or secrets is None:
        return
    try:
        print(contact_sync.format_summary(contact_sync.sync(conn, profile, secrets=secrets)), flush=True)
    except Exception as exc:
        print(f"Contact mail sync failed: {exc}", flush=True)


def _backup(profile: dict) -> None:
    """Write the day's backup archive; never fatal, and silent when off."""
    try:
        result = backup.run(profile)
    except Exception as exc:
        print(f"Backup failed: {exc}", flush=True)
        return
    if result is not None:
        print(backup.format_result(result), flush=True)


def _pull_dependency_bump() -> None:
    """Bring in a dependency bump merged on the public repo; never fatal.

    The step lives in a private-only tool, so a copy of this repo without
    it skips the step.
    """
    try:
        import mirror_sync
    except ImportError:
        return
    try:
        mirror_sync.auto_pull()
    except Exception as exc:
        print(f"Dependency pull failed: {exc}", flush=True)


if __name__ == "__main__":
    main()
