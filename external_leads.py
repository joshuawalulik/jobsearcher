"""Leads from job sites the sweep can't read, for the Leads page.

Run as:
    python -m external_leads save     # a search's results, as JSON on stdin
    python -m external_leads keys     # posting keys already on file, one per line
    python -m external_leads list     # leads still waiting for a decision

The sweep reads job boards through their JSON APIs and nothing else. Sites
with no such API (LinkedIn, Built In, ZipRecruiter) are searched outside
the sweep, in a Claude session, and what that search keeps is handed to
`save`. A lead is a pointer, not a job: it never enters the feed, is never
gated or ranked, and becomes a hand-added tracker card only when the user
clicks Track on the Leads page.

`save` reads one JSON object:
    {"ran":   {"sites": ["linkedin", ...], "skipped": ["ziprecruiter: human check"],
               "seen": 140},
     "leads": [{"key": "linkedin:4400000001", "site": "linkedin",
                "company": "...", "title": "...", "location": "...",
                "pay": "...", "years": "...", "url": "...", "employer_url": "...",
                "board": "ashby/acme", "why": "...", "gap": "...",
                "description": "..."}]}
A posting already on file is skipped, so a dismissed lead never returns.
"""

import argparse
import json
import re
import sys
from datetime import datetime, timezone

import db
import security

STATE_KEY = "last_external_search"
REQUIRED = ("key", "site", "company", "title")
# Longest value kept per field; a search result is a pointer, not an archive.
LIMITS = {
    "key": 200, "site": 40, "company": 200, "title": 300, "location": 200,
    "pay": 120, "years": 60, "url": 1000, "employer_url": 1000, "board": 120,
    "why": 600, "gap": 600, "description": 30000,
}
_KEY = re.compile(r"^[a-z][a-z0-9_-]*:\S+$")
MAX_LEADS = 50  # one search never files more than this


def clean_lead(raw: dict) -> tuple[str, dict]:
    """A lead as it will be stored: (key, fields). ValueError says what is
    wrong with it. Pure."""
    if not isinstance(raw, dict):
        raise ValueError("a lead must be an object")
    out = {}
    for name, limit in LIMITS.items():
        value = raw.get(name)
        if value is None:
            out[name] = None
            continue
        if not isinstance(value, (str, int, float)) or isinstance(value, bool):
            raise ValueError(f"{name} must be text")
        text = str(value).strip()
        out[name] = text[:limit] or None
    for name in REQUIRED:
        if not out[name]:
            raise ValueError(f"{name} is required")
    out["site"] = out["site"].lower()
    site_part, colon, rest = out["key"].partition(":")
    out["key"] = site_part.lower() + colon + rest  # the id keeps its case
    if not _KEY.match(out["key"]):
        raise ValueError("key must look like site:posting-id")
    for name in ("url", "employer_url"):
        # Kept only as a full http(s) address: clean_url alone would put
        # https:// in front of anything, and these are rendered as links.
        if out[name]:
            full = out[name].lower().startswith(("http://", "https://"))
            out[name] = security.clean_url(out[name]) if full else None
    key = out.pop("key")
    return key, out


def save(conn, payload: dict, now: datetime | None = None) -> dict:
    """File a search's leads and record the run. Returns the counts."""
    if not isinstance(payload, dict):
        raise ValueError("expected one JSON object with 'leads'")
    leads = payload.get("leads") or []
    if not isinstance(leads, list):
        raise ValueError("'leads' must be a list")
    if len(leads) > MAX_LEADS:
        raise ValueError(f"too many leads in one search ({len(leads)}; limit {MAX_LEADS})")
    cleaned = [clean_lead(raw) for raw in leads]  # all checked before any is stored
    added = sum(1 for key, fields in cleaned if db.save_external_lead(conn, key, fields))
    ran = payload.get("ran") if isinstance(payload.get("ran"), dict) else {}
    summary = {
        "when": (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%M:%S"),
        "sites": _texts(ran.get("sites")),
        "skipped": _texts(ran.get("skipped")),
        "seen": ran.get("seen") if isinstance(ran.get("seen"), int) else None,
        "leads": len(cleaned),
        "added": added,
    }
    db.set_state(conn, STATE_KEY, json.dumps(summary))
    return summary


def _texts(value) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item)[:200] for item in value[:10] if isinstance(item, (str, int))]


def last_search(conn) -> dict | None:
    """The latest search's summary, or None before the first one."""
    raw = db.get_state(conn, STATE_KEY)
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def track(conn, lead_id: int, scoring_cfg: dict) -> int | None:
    """Turn a waiting lead into a hand-added tracker card (considering).
    Returns the new job id, or None when the lead is unknown or decided."""
    from scoring.score import score_job  # late: keeps the CLI's imports thin

    lead = db.get_external_lead(conn, lead_id)
    if lead is None or lead["status"] != "new":
        return None
    result = score_job(
        {"title": lead["title"], "description": lead["description"]}, scoring_cfg
    )
    job_id = db.create_manual_job(
        conn,
        company=lead["company"],
        title=lead["title"],
        url=lead["employer_url"] or lead["url"],
        location=lead["location"],
        description=lead["description"],
        score=result.score,
        score_breakdown=json.dumps(result.breakdown()),
    )
    db.set_external_lead_status(conn, lead_id, "tracked", job_id)
    return job_id


def dismiss(conn, lead_id: int) -> bool:
    lead = db.get_external_lead(conn, lead_id)
    if lead is None or lead["status"] != "new":
        return False
    return db.set_external_lead_status(conn, lead_id, "dismissed")


def format_summary(summary: dict) -> str:
    line = f"Saved {summary['added']} new lead(s) of {summary['leads']} sent"
    if summary["leads"] - summary["added"]:
        line += f" ({summary['leads'] - summary['added']} already on file)"
    return line + "."


def main(argv: list[str] | None = None, db_path=None) -> int:
    """db_path is for tests; the default is the app's own database."""
    parser = argparse.ArgumentParser(prog="external_leads", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("save", help="file a search's results; JSON on stdin")
    sub.add_parser("keys", help="posting keys already on file")
    sub.add_parser("list", help="leads waiting for a decision")
    args = parser.parse_args(argv)

    conn = db.get_connection(db_path) if db_path else db.get_connection()
    db.init_db(conn)
    try:
        if args.command == "keys":
            for key in db.external_lead_keys(conn):
                print(key)
            return 0
        if args.command == "list":
            rows = db.fetch_external_leads(conn)
            if not rows:
                print("No leads waiting.")
            for row in rows:
                print(f"{row['id']:>5}  {row['found_on']}  {row['company']} — {row['title']}"
                      f"  [{row['location'] or 'no location'}]  {row['site']}")
            return 0
        try:
            payload = json.loads(sys.stdin.read())
            summary = save(conn, payload)
        except ValueError as err:
            print(f"nothing saved: {err}", file=sys.stderr)
            return 1
        print(format_summary(summary))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
