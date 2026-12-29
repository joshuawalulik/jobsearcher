"""Sweep command: sync companies from profile.yaml, fetch boards, upsert jobs.

Run as: python -m scrapers.sweep
"""

import copy
import os
import time
from pathlib import Path

import yaml

import db
from scrapers import ashby, common, eightfold, greenhouse, lever

PROFILE_PATH = Path(__file__).parent.parent / "config" / "profile.yaml"

ADAPTERS = {mod.ATS_TYPE: mod for mod in (greenhouse, lever, ashby, eightfold)}


# libyaml's parser reads the profile about ten times faster than the pure
# Python one and builds the same values (same safe constructor).
_SafeLoader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
# path -> ((mtime_ns, size), parsed profile). The web app asks for the
# profile once or twice on every request; parsing it each time was 0.1 to
# 0.25 s of every page. A changed file (the Profile page, an editor, a
# session) has a new mtime or size and is read again.
_profile_cache: dict[str, tuple[tuple[int, int], dict]] = {}


def load_profile(path: Path = PROFILE_PATH) -> dict:
    """The parsed profile, re-read only when the file has changed.

    Every caller gets its own copy, so one that edits its dict can't
    change what the next caller sees.
    """
    stat = os.stat(path)
    stamp = (stat.st_mtime_ns, stat.st_size)
    cached = _profile_cache.get(str(path))
    if cached is None or cached[0] != stamp:
        with open(path) as f:
            cached = (stamp, yaml.load(f, Loader=_SafeLoader))  # nosec B506: a safe loader either way
        _profile_cache[str(path)] = cached
    return copy.deepcopy(cached[1])


def sync_companies(conn, companies: list[dict]) -> None:
    """Mirror the yaml watchlist into the companies table.

    Entries present in yaml are upserted and marked active; rows no longer
    in yaml are marked inactive (never deleted — their jobs age out).
    """
    for entry in companies:
        if entry.get("ats") not in ADAPTERS:
            raise ValueError(
                f"company {entry.get('name')!r}: unknown ats {entry.get('ats')!r} "
                f"(expected one of {sorted(ADAPTERS)})"
            )
    for entry in companies:
        conn.execute(
            """
            INSERT INTO companies (name, ats_type, slug) VALUES (?, ?, ?)
            ON CONFLICT (ats_type, slug) DO UPDATE SET
                name = excluded.name,
                active = 1
            """,
            (entry["name"], entry["ats"], entry["slug"]),
        )
    keys = [(entry["ats"], entry["slug"]) for entry in companies]
    for row in conn.execute("SELECT id, ats_type, slug FROM companies").fetchall():
        if (row["ats_type"], row["slug"]) not in keys:
            conn.execute("UPDATE companies SET active = 0 WHERE id = ?", (row["id"],))
    conn.commit()


def upsert_jobs(conn, company_id: int, jobs: list[dict]) -> int:
    """Insert new jobs, refresh existing ones, bump last_seen. Returns new-row count.

    Deduped by external_id (first occurrence wins) — a same-second re-upsert
    reads as new via RETURNING, so duplicates in one payload would double-count.
    """
    new = 0
    seen_ids: set[str] = set()
    for job in jobs:
        if job["external_id"] in seen_ids:
            continue
        seen_ids.add(job["external_id"])
        cursor = conn.execute(
            """
            INSERT INTO jobs (company_id, external_id, title, location, department,
                              url, description, posted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (company_id, external_id) DO UPDATE SET
                title       = excluded.title,
                location    = excluded.location,
                department  = excluded.department,
                url         = excluded.url,
                description = excluded.description,
                posted_at   = excluded.posted_at,
                last_seen   = datetime('now')
            RETURNING first_seen = last_seen AS is_new
            """,
            (
                company_id,
                job["external_id"],
                job["title"],
                job["location"],
                job["department"],
                job["url"],
                job["description"],
                job["posted_at"],
            ),
        )
        if cursor.fetchone()["is_new"]:
            new += 1
    conn.commit()
    return new


def sweep_company(
    conn, company, *, user_agent: str, timeout: float, scraper_cfg: dict | None = None
) -> tuple[int, int]:
    """Fetch, cache, normalize, and upsert one company's board.

    Returns (jobs_seen, jobs_new). Raises common.FetchError on failure.
    An Eightfold board also needs its entry from the profile's scraper
    section (which searches to run), passed in as scraper_cfg.
    """
    adapter = ADAPTERS[company["ats_type"]]
    extra = {}
    if adapter is eightfold:
        cfg = scraper_cfg or {}
        boards = (cfg.get("eightfold") or {}).get("boards")
        extra = {
            "board": eightfold.board_for(company["slug"], boards),
            "delay": cfg.get("delay_seconds", 1),
        }
    raw = adapter.fetch(company["slug"], user_agent=user_agent, timeout=timeout, **extra)
    common.write_cache(company["ats_type"], company["slug"], raw)
    jobs = adapter.normalize(raw, company["slug"])
    new = upsert_jobs(conn, company["id"], jobs)
    return len(jobs), new


def run(conn, profile: dict) -> dict:
    """Sweep every active watchlist board into the given connection.

    Per-company progress goes to stdout (the launchd log); the returned
    summary dict {companies, seen, new, errors} is for callers that need
    the numbers (autosweep, the UI sweep button).
    """
    scraper_cfg = profile["scraper"]
    delay = scraper_cfg["delay_seconds"]
    user_agent = scraper_cfg["user_agent"]
    timeout = scraper_cfg["timeout_seconds"]

    sync_companies(conn, profile.get("companies") or [])

    active = conn.execute(
        "SELECT id, name, ats_type, slug FROM companies WHERE active = 1 ORDER BY name"
    ).fetchall()

    total_seen = total_new = 0
    errors: list[str] = []
    waited = 0.0
    took: list[tuple[float, str]] = []  # (seconds, company) per board
    for i, company in enumerate(active):
        if i > 0:
            time.sleep(delay)
            waited += delay
        board_started = time.monotonic()
        try:
            seen, new = sweep_company(
                conn, company, user_agent=user_agent, timeout=timeout, scraper_cfg=scraper_cfg
            )
            total_seen += seen
            total_new += new
            print(f"  {company['name']}: {seen} jobs ({new} new)")
        except common.BoardNotFound:
            msg = (
                f"{company['name']}: board not found — check slug "
                f"{company['slug']!r} for ats {company['ats_type']!r}"
            )
            print(f"  {msg}")
            errors.append(msg)
        except common.FetchError as exc:
            msg = f"{company['name']}: {exc}"
            print(f"  {msg}")
            errors.append(msg)
        except Exception as exc:  # one broken company must never abort the sweep
            msg = f"{company['name']}: unexpected error: {exc}"
            print(f"  {msg}")
            errors.append(msg)
        took.append((time.monotonic() - board_started, company["name"]))

    return {
        "companies": len(active), "seen": total_seen, "new": total_new, "errors": errors,
        # Where the sweep's time went: the polite pause between boards, the
        # boards themselves, and the slowest few by name.
        "wait_seconds": round(waited, 1),
        "fetch_seconds": round(sum(seconds for seconds, _ in took), 1),
        "slowest": [(name, round(seconds, 1)) for seconds, name in sorted(took, reverse=True)[:3]],
    }


def format_timing(summary: dict) -> str:
    """One line on where a sweep's time went."""
    slowest = ", ".join(f"{name} {seconds:.1f}s" for name, seconds in summary.get("slowest") or [])
    line = (
        f"boards {summary.get('fetch_seconds', 0):.0f}s, "
        f"pauses between boards {summary.get('wait_seconds', 0):.0f}s"
    )
    return f"{line}; slowest: {slowest}" if slowest else line


def format_summary(summary: dict) -> str:
    line = (
        f"Swept {summary['companies']} companies: "
        f"{summary['seen']} jobs ({summary['new']} new)"
    )
    errors = summary["errors"]
    if errors:
        line += f", {len(errors)} error{'s' if len(errors) > 1 else ''} ({'; '.join(errors)})"
    return line


def main() -> None:
    profile = load_profile()
    conn = db.get_connection()
    db.init_db(conn)
    print(format_summary(run(conn, profile)))


if __name__ == "__main__":
    main()
