"""Second opinions on fit: queue, read and save, for the /second-opinion skill.

Run as:
    python -m fit_notes list [N]               # top undecided matches with no opinion yet
    python -m fit_notes show JOB_ID            # posting link, score reasons and full description
    python -m fit_notes save JOB_ID VERDICT    # verdict: apply | caveats | skip; reason on stdin

The score ranks the feed and stays deterministic. A second opinion is a
written judgment on one posting (must-haves met or missed, level, domain)
that the scorer can't read from keywords. It is stored on the job and
shown beside the score; nothing in gates, scoring or the feed's order
reads it. Writing the opinion happens in the skill, not here.
"""

import argparse
import json
import sys

import db


def _settings(profile: dict | None = None) -> dict:
    if profile is None:
        from scrapers.sweep import load_profile  # late: keeps import-time deps thin
        profile = load_profile()
    return profile.get("second_opinion") or {}


def queue(conn, n: int | None = None, profile: dict | None = None) -> list[dict]:
    """The next jobs to read: best score first, undecided, no opinion yet."""
    cfg = _settings(profile)
    limit = n if n is not None else cfg.get("batch_size", 10)
    return [dict(r) for r in db.fetch_fit_queue(conn, limit, cfg.get("min_score", 0))]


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


def main(argv: list[str] | None = None, db_path=None) -> int:
    """db_path is for tests; the default is the app's own database."""
    parser = argparse.ArgumentParser(prog="fit_notes", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p_list = sub.add_parser("list", help="top undecided matches with no opinion yet")
    p_list.add_argument("n", nargs="?", type=int, default=None)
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
            rows = queue(conn, args.n)
            if not rows:
                print("Nothing waiting: every undecided match above the floor has an opinion.")
            for row in rows:
                print(f"{row['id']:>6}  {row['score']:5.1f}  {row['company']} — {row['title']}"
                      f"  [{row['location'] or 'no location'}]")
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
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
