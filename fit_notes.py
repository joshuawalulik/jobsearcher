"""Second opinions on fit: queue, read and save, for the /second-opinion skill.

Run as:
    python -m fit_notes list [N]               # top undecided matches with no opinion yet
    python -m fit_notes list --recommended     # only the latest sweep's recommended jobs
    python -m fit_notes show JOB_ID            # posting link, score reasons and full description
    python -m fit_notes save JOB_ID VERDICT    # verdict: apply | caveats | skip; reason on stdin

The score ranks the feed and stays deterministic. A second opinion is a
written judgment on one posting (must-haves met or missed, level, domain)
that the scorer can't read from keywords. It is stored on the job and
shown beside the score; nothing in gates, scoring or the feed's order
reads it. Writing the opinion happens in the skill, not here.

The latest sweep's recommended jobs go to the front of the queue, and
saving an opinion re-screens that list: a "skip" drops its job from the
recommendations and the next one moves up (recommend.hold_skip_verdicts).
"""

import argparse
import json
import sys

import db
import recommend_run


def _settings(profile: dict | None = None) -> dict:
    if profile is None:
        from scrapers.sweep import load_profile  # late: keeps import-time deps thin
        profile = load_profile()
    return profile.get("second_opinion") or {}


def queue(
    conn, n: int | None = None, profile: dict | None = None, *, recommended_only: bool = False
) -> list[dict]:
    """The next jobs to read: the latest sweep's recommended jobs first,
    then best score first; all undecided with no opinion yet."""
    cfg = _settings(profile)
    limit = n if n is not None else cfg.get("batch_size", 10)
    first = [
        {"id": r["job_id"], "title": r["title"], "location": r["location"], "url": r["url"],
         "score": r["score"], "company": r["company"], "recommended": True}
        for r in recommend_run.needs_opinion(conn)
    ]
    if recommended_only:
        return first if n is None else first[:n]
    listed = {r["id"] for r in first}
    rest = [
        dict(r) for r in db.fetch_fit_queue(conn, limit + len(listed), cfg.get("min_score", 0))
        if r["id"] not in listed
    ]
    return (first + rest)[:limit]


def job_text(conn, job_id: int) -> str | None:
    """Everything the opinion is written from, as plain text."""
    row = db.fetch_job_detail(conn, job_id)
    if row is None:
        return None
    lines = [
        f"{row['company']} — {row['title']} (job {row['id']})",
        f"Location: {row['location'] or 'not stated'}",
        f"Posting: {row['url'] or 'no link'}",
        f"Score: {row['score'] if row['score'] is not None else 'not scored'}",
    ]
    if row["fit_verdict"]:
        lines.append(f"Existing second opinion ({row['fit_at']}): {row['fit_verdict']}")
    if row["score_breakdown"]:
        breakdown = json.loads(row["score_breakdown"])
        lines.append("")
        lines.append("Score reasons:")
        for part in breakdown.get("components", []):
            lines.append(f"  {part['points']:+g}  {part['reason']}")
        for part in breakdown.get("multipliers", []):
            lines.append(f"  {part['reason']}")
    lines += ["", "Description:", row["description"] or "(none stored)"]
    return "\n".join(lines)


def _rescreen(conn, profile: dict | None) -> str | None:
    """Rebuild the latest recommendation list after an opinion; never fatal."""
    try:
        if profile is None:
            from scrapers.sweep import load_profile
            profile = load_profile()
        summary = recommend_run.rebuild_latest(conn, profile)
    except Exception as exc:
        return f"recommendation list not refreshed: {exc}"
    return recommend_run.format_summary(summary) if summary else None


def main(argv: list[str] | None = None, db_path=None, profile: dict | None = None) -> int:
    """db_path and profile are for tests; the defaults are the app's own."""
    parser = argparse.ArgumentParser(prog="fit_notes", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p_list = sub.add_parser("list", help="top undecided matches with no opinion yet")
    p_list.add_argument("n", nargs="?", type=int, default=None)
    p_list.add_argument("--recommended", action="store_true",
                        help="only the latest sweep's recommended jobs")
    p_show = sub.add_parser("show", help="one job's reasons and description")
    p_show.add_argument("job_id", type=int)
    p_save = sub.add_parser("save", help="store an opinion; the reason is read from stdin")
    p_save.add_argument("job_id", type=int)
    p_save.add_argument("verdict", choices=db.FIT_VERDICTS)
    args = parser.parse_args(argv)

    conn = db.get_connection(db_path) if db_path else db.get_connection()
    db.init_db(conn)
    try:
        if args.command == "list":
            rows = queue(conn, args.n, profile, recommended_only=args.recommended)
            if not rows and args.recommended:
                print("Nothing waiting: every job on the latest recommendation list has an opinion.")
            elif not rows:
                print("Nothing waiting: every undecided match above the floor has an opinion.")
            for row in rows:
                print(f"{row['id']:>6}  {row['score']:5.1f}  {row['company']} — {row['title']}"
                      f"  [{row['location'] or 'no location'}]"
                      f"{'  (recommended)' if row.get('recommended') else ''}")
            return 0
        if args.command == "show":
            text = job_text(conn, args.job_id)
            if text is None:
                print(f"no job with id {args.job_id}", file=sys.stderr)
                return 1
            print(text)
            return 0
        note = sys.stdin.read()
        try:
            saved = db.save_fit_note(conn, args.job_id, args.verdict, note)
        except ValueError as err:
            print(str(err), file=sys.stderr)
            return 1
        if not saved:
            print(f"no job with id {args.job_id}", file=sys.stderr)
            return 1
        print(f"saved: job {args.job_id} -> {args.verdict}")
        if line := _rescreen(conn, profile):
            print(line)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
