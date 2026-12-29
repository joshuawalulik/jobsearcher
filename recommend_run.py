"""Recommendations: build a sweep run's list, read it back, stage from it.

Run as:
    python -m recommend_run                # the latest run's list
    python -m recommend_run build          # rebuild the latest run's list now
    python -m recommend_run stage JOB_ID ...   # track + create role folders

The rules are pure and live in recommend.py; this module gathers what
they read and stores what they decide. autosweep builds a list after
every sweep and rescore. The list draws from every undecided match, so
a job nobody acted on is listed again by the next run; `is_new` marks
the ones first seen since the run before.

Staging is always the user's click (or this command): it is apply_run's
`start`, after a check that the posting is still up.
"""

import argparse
import json
import logging
import sys
from datetime import date, datetime
from pathlib import Path

import apply_run
import db
import recommend
from scrapers import common, lookup

HISTORY_RUNS = 10  # earlier runs offered on the page; display only


log = logging.getLogger(__name__)


class Refused(ValueError):
    """Staging turned down. reason is text this module wrote for the user;
    an underlying error's own wording goes to the log, never into it."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def settings(profile: dict) -> dict:
    return profile.get("recommend") or {}


def build(conn, profile: dict, run_id: int, *, today: date | None = None) -> dict | None:
    """Judge every undecided match and store the list under this run.

    Returns counts for the summary line, or None when the feature is
    switched off. Calling it again for the same run replaces the list.
    """
    cfg = settings(profile)
    if not cfg.get("enabled"):
        return None
    today = today or date.today()
    since = db.previous_sweep_finish(conn, run_id)
    candidates = [dict(r) for r in db.fetch_recommend_candidates(conn, cfg.get("min_score", 0))]
    apps = [dict(r) for r in db.fetch_application_roles(conn)]
    entries = recommend.pick(
        candidates, apps, cfg,
        aliases=profile.get("outreach") or {},
        years_cfg=profile["scoring"]["seniority"].get("years_to_level"),
        today=today,
    )
    rows, over_cap = [], 0
    for entry in entries:
        if entry["decision"] == recommend.OVER_CAP:
            over_cap += 1  # counted, not stored: the next run judges it again
            continue
        job = entry["job"]
        rows.append({
            "job_id": job["id"], "decision": entry["decision"], "rank": entry["rank"],
            "score": job["score"], "reason": entry["reason"], "caveats": entry["caveats"],
            "is_new": since is not None and job["first_seen"] > since,
        })
    db.replace_recommendations(conn, run_id, rows)
    listed = [r for r in rows if r["decision"] == recommend.RECOMMEND]
    return {
        "run_id": run_id,
        "recommended": len(listed),
        "new": sum(r["is_new"] for r in listed),
        "held": len(rows) - len(listed),
        "over_cap": over_cap,
        "no_opinion": sum(
            1 for e in entries
            if e["decision"] == recommend.RECOMMEND and not e["job"]["fit_verdict"]
        ),
    }


def dismiss_copies(conn, profile: dict) -> int:
    """Dismiss feed jobs that are a tracked posting under another row (a
    board's copy of a job added by hand, or one req listed twice), each
    with its reason; returns how many. Off unless the profile's
    maintenance.dismiss_tracked_copies is on. Restoring one on the
    Dismissed page keeps it restored."""
    if not (profile.get("maintenance") or {}).get("dismiss_tracked_copies"):
        return 0
    apps = [dict(row) for row in db.fetch_application_roles(conn)]
    jobs = [dict(row) for row in db.fetch_copy_candidates(conn)]
    return db.auto_dismiss_jobs(conn, recommend.tracked_copies(jobs, apps))


def rebuild_latest(conn, profile: dict, *, today: date | None = None) -> dict | None:
    """Re-screen the newest run's list, e.g. after a second opinion is
    saved: a 'skip' drops its job and the next one moves up."""
    run_id = db.latest_recommendation_run(conn)
    last = db.last_sweep_run(conn)
    if last is not None and (run_id is None or last["id"] > run_id):
        run_id = last["id"]
    if run_id is None:
        return None
    return build(conn, profile, run_id, today=today)


def format_summary(summary: dict | None) -> str:
    if summary is None:
        return "Recommendations: switched off (recommend.enabled)."
    line = f"Recommended {summary['recommended']} job{'s' if summary['recommended'] != 1 else ''}"
    if summary["new"]:
        line += f" ({summary['new']} new since the last run)"
    line += f"; held back {summary['held']}"
    if summary["over_cap"]:
        line += f", {summary['over_cap']} more passed but are past the cap"
    if summary["no_opinion"]:
        line += f". {summary['no_opinion']} listed with no second opinion yet"
    return line + "."


def _status(row: dict) -> str:
    """Where a listed job stands now: staged, dismissed, gone, or open."""
    if row["tracked"]:
        return "staged"
    if row["dismissed"]:
        return "dismissed"
    if row["gate_failed"]:
        return "gone"
    return "open"


def listing(conn, run_id: int | None = None) -> dict | None:
    """One run's list for display: the run, recommended rows, held rows.
    Defaults to the newest run that has a list; None when there is none."""
    if run_id is None:
        run_id = db.latest_recommendation_run(conn)
    run = db.sweep_run(conn, run_id) if run_id is not None else None
    if run is None:
        return None
    rows = []
    for r in db.fetch_recommendations(conn, run_id):
        row = dict(r)
        row["caveats"] = json.loads(row["caveats"]) if row["caveats"] else []
        row["status"] = _status(row)
        rows.append(row)
    return {
        "run": dict(run),
        "is_latest": run_id == db.latest_recommendation_run(conn),
        "recommended": [r for r in rows if r["decision"] == recommend.RECOMMEND],
        "held": [r for r in rows if r["decision"] == recommend.HOLD],
        "runs": [dict(r) for r in db.fetch_recommendation_runs(conn, HISTORY_RUNS)],
    }


def needs_opinion(conn) -> list[dict]:
    """The latest list's open jobs with no second opinion, in list order.
    These go to the front of the /second-opinion queue."""
    latest = listing(conn)
    if latest is None:
        return []
    return [r for r in latest["recommended"] if r["status"] == "open" and not r["fit_verdict"]]


# --- staging ----------------------------------------------------------------


def _fetch_posting(job: dict, profile: dict):
    scraper = profile["scraper"]
    return lookup.fetch_posting(
        job["ats_type"], job["slug"], job["external_id"],
        user_agent=scraper["user_agent"], timeout=scraper["timeout_seconds"],
    )


def live_reason(conn, job: dict, profile: dict, *, fetch=_fetch_posting) -> str | None:
    """Why this posting can't be confirmed live, or None when it can.

    A job the newest sweep saw is live by that sweep's word. Anything
    older is asked of its board (one JSON call); a board that can't be
    asked means no staging from here. fetch=None skips the network (the
    demo), leaving only the sweep's word.
    """
    last = db.last_sweep_run(conn)
    if last is not None and job["last_seen"] >= last["started_at"]:
        return None
    unseen = "the latest sweep didn't see this posting"
    if fetch is None or job["ats_type"] not in ("greenhouse", "lever", "ashby"):
        return f"{unseen}, and its board can't be asked from here: open the posting to check"
    try:
        posting = fetch(job, profile)
    except common.FetchError as err:
        log.warning("live check failed for job %s: %s", job.get("id"), err)
        return f"{unseen}, and its board couldn't be reached to confirm"
    if posting is None:
        return f"{unseen}, and its board no longer lists it"
    return None


def stage(
    conn, profile: dict, job_id: int, *, root: Path | None, fetch=_fetch_posting
) -> dict:
    """Track one job into considering and create its role folder.

    The same thing `apply_run start` does, behind checks that the job is
    still a match and the posting is still up. root=None tracks without
    a folder (the demo, which has no Applications folder to write to).
    Returns {app_id, already, folder, basename}; raises Refused.
    """
    row = db.fetch_stage_job(conn, job_id)
    if row is None:
        raise Refused(f"no job with id {job_id}")
    job = dict(row)
    if job["app_id"]:
        return {"app_id": job["app_id"], "already": True, "folder": None, "basename": None}
    if job["dismissed"]:
        raise Refused(f"{job['company']} — {job['title']} was dismissed; restore it first")
    if job["gate_failed"]:
        raise Refused(
            f"{job['company']} — {job['title']} no longer passes the gates: {job['gate_reason']}"
        )
    if reason := live_reason(conn, job, profile, fetch=fetch):
        raise Refused(f"Not staged: {reason}.")
    if root is None:
        return {"app_id": db.create_application(conn, job_id), "already": False,
                "folder": None, "basename": None}
    try:
        info = apply_run.start_job(conn, job_id, root)
    except OSError as err:
        # start_job tracks before it writes, so the card exists by now.
        log.warning("role folder for job %s not written: %s", job_id, err)
        raise Refused(
            f"{job['company']} — {job['title']} is on the tracker, but its role folder "
            f"couldn't be written under {root}"
        ) from None
    return {"app_id": info["app_id"], "already": False,
            "folder": info["folder"], "basename": info["basename"]}


def stage_all(conn, profile: dict, *, root: Path | None, fetch=_fetch_posting) -> dict:
    """Stage every open job on the latest list. Returns {staged: [job ids],
    refused: {job id: reason}}; one refusal never stops the rest."""
    staged, refused = [], {}
    latest = listing(conn)
    for row in (latest["recommended"] if latest else []):
        if row["status"] != "open":
            continue
        try:
            stage(conn, profile, row["job_id"], root=root, fetch=fetch)
            staged.append(row["job_id"])
        except Refused as err:
            refused[row["job_id"]] = err.reason
    return {"staged": staged, "refused": refused}


def main(argv: list[str] | None = None, db_path=None) -> int:
    """db_path is for tests; the default is the app's own database."""
    from scrapers.sweep import load_profile  # late: keeps import-time deps thin

    parser = argparse.ArgumentParser(prog="recommend_run", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("list", help="the latest run's list (the default)")
    sub.add_parser("build", help="rebuild the latest run's list now")
    p_stage = sub.add_parser("stage", help="track jobs and create their role folders")
    p_stage.add_argument("job_ids", nargs="+", type=int)
    args = parser.parse_args(argv)

    profile = load_profile()
    conn = db.get_connection(db_path) if db_path else db.get_connection()
    db.init_db(conn)
    try:
        if args.command == "build":
            summary = rebuild_latest(conn, profile)
            if summary is None and settings(profile).get("enabled"):
                print("No sweep run recorded yet, so there is nothing to build a list for.")
                return 1
            print(format_summary(summary))
            return 0
        if args.command == "stage":
            root = apply_run.applications_dir(profile)
            failed = 0
            for job_id in args.job_ids:
                try:
                    info = stage(conn, profile, job_id, root=root)
                except Refused as err:
                    print(f"  job {job_id}: {err}", file=sys.stderr)
                    failed += 1
                    continue
                note = "already tracked" if info["already"] else f"folder: {info['folder']}"
                print(f"  job {job_id} -> app {info['app_id']}  {note}")
            return 1 if failed else 0
        latest = listing(conn)
        if latest is None:
            print("No recommendation list yet: it is built after the next sweep.")
            return 0
        when = datetime.fromisoformat(latest["run"]["finished_at"]).strftime("%b %-d %H:%M UTC")
        print(f"Run {latest['run']['id']} ({when}): {len(latest['recommended'])} recommended, "
              f"{len(latest['held'])} held back")
        for row in latest["recommended"]:
            tags = [t for t in ("new" if row["is_new"] else "", row["status"] if row["status"] != "open" else "",
                                f"opinion: {row['fit_verdict']}" if row["fit_verdict"] else "no opinion yet") if t]
            print(f"{row['rank']:>3}. {row['score']:5.1f}  job {row['job_id']:>6}  "
                  f"{row['company']} — {row['title']}  [{', '.join(tags)}]")
            for caveat in row["caveats"]:
                print(f"       - {caveat}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
