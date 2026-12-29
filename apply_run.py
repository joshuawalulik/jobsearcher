"""Batch application runs: stage top matches, then mark them applied.

Run as:
    python -m apply_run list [N]          # top N untracked matches (default 5)
    python -m apply_run start JOB_ID ...  # track + create application folders
    python -m apply_run ready APP_ID ...  # resume built, not yet submitted
    python -m apply_run applied APP_ID ...# move to applied after submitting
    python -m apply_run skip APP_ID ...   # Stage 2 Skip verdict: move to skipped

`start` tracks each job (considering lane, normal event logging) and
stages <workflow.home>/Applications/<company>/<role>/ — the existing
per-company-then-role layout of the user's job-search folder (e.g.
acme/"backend engineer"; workflow.home in profile.yaml). The company
folder is matched against existing directories by normalized name so
near-name variants are reused rather than duplicated; the role
folder is the job title. job_<app_id>.md (posting link, score
breakdown, full JD) is the input the /apply skill tailors a resume
against, and `start` also reports the next free resume version for the
company (scanning the whole company tree, so historical versions keep
the counter honest). `applied` is the "I submitted it" step: first move
into applied stamps applied_at (db.set_application_lane).

Deterministic staging only — tailoring happens in the skill, not here.
"""

import argparse
import json
import re
import sys
from pathlib import Path

import db


def applications_dir(profile: dict | None = None) -> Path:
    """<workflow.home>/Applications from profile.yaml, repo-local fallback."""
    if profile is None:
        from scrapers.sweep import load_profile  # late: keeps import-time deps thin
        profile = load_profile()
    home = (profile.get("workflow") or {}).get("home")
    root = Path(home) if home else Path(__file__).parent / "ResumesAndJobSearch"
    return root / "Applications"


def top_untracked(conn, n: int) -> list[dict]:
    """Best-scored gate-passing, non-dismissed, untracked matches."""
    rows = [dict(r) for r in db.fetch_matches(conn) if r["tracked"] is None]
    return rows[:n]


def _safe_name(name: str) -> str:
    return re.sub(r"[^\w\- ,]", "", name).strip() or "unknown"


def _words(name: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", name.lower())


def _folder_matches(folder: str, company: str) -> bool:
    """Whether a folder name is a variant spelling of the company name.

    The shorter name has to end where a word of the longer one ends:
    "globex" serves "Globex Corp" and "acme co" serves "AcmeCo", but
    "acme" never serves "Acmeworks Analytics" (it stops inside the word
    "acmeworks", which is a different company that happens to share
    letters). One exception: a company name that is a single glued word
    ("Acmewidgets", the shape slug-derived names take) has no word ends
    to check, so a shorter folder may match any prefix of it; the
    reverse (a short company name inside a longer folder word) never
    matches.
    """
    fw, cw = _words(folder), _words(company)
    f, c = "".join(fw), "".join(cw)
    if not f or not c:
        return False
    short, long_words = (f, cw) if len(f) <= len(c) else (c, fw)
    run = ""
    for w in long_words:
        run += w
        if run == short:
            return True
        if len(run) >= len(short):
            break
    return len(f) < len(c) and len(cw) == 1 and c.startswith(f)


def company_names(conn) -> list[str]:
    """Every company the database knows, for find_company_dir's others."""
    return [row["name"] for row in conn.execute("SELECT name FROM companies")]


def find_company_dir(root: Path, company: str, others: list[str] | tuple = ()) -> Path:
    """The existing folder for a company, tolerating name variants.

    A folder matches when its name and the company's agree once case,
    spacing and punctuation are ignored, or when one is the other's
    leading words (_folder_matches has the rule). An exact match wins;
    otherwise the shortest matching name does (the oldest folders tend
    to be the informal short names). _archive and hidden folders are
    skipped. Falls back to a new folder named after the company.

    others is the names of the other known companies: a folder that is
    exactly one of theirs is never lent out as a variant, so 'Acme
    Street' gets its own folder beside an 'ACME' that is another
    company's.
    """
    norm = "".join(_words(company))
    theirs = {"".join(_words(name)) for name in others} - {norm, ""}
    exact, candidates = [], []
    if root.exists() and norm:
        for d in root.iterdir():
            if not d.is_dir() or d.name.startswith((".", "_")):
                continue
            folder_norm = "".join(_words(d.name))
            if folder_norm == norm:
                exact.append(d)
            elif folder_norm not in theirs and _folder_matches(d.name, company):
                candidates.append(d)
    if exact or candidates:
        return min(exact or candidates, key=lambda d: len(d.name))
    return root / _safe_name(company)


def next_resume_version(company_dir: Path) -> int:
    """Next free _v<N> across the whole company tree (per-company
    counter per the master bank; historical versions count)."""
    pat = re.compile(r"_v(\d+)\.[A-Za-z]+$")
    highest = 0
    if company_dir.exists():
        for f in company_dir.rglob("Joshua_Walulik_Resume*"):
            m = pat.search(f.name)
            if m:
                highest = max(highest, int(m.group(1)))
    return highest + 1


def start_job(conn, job_id: int, root: Path) -> dict:
    """Track one job and stage its company folder.

    Reuses the existing application if the job is already tracked (the
    job file is (re)written either way). Raises ValueError for unknown ids.
    """
    row = conn.execute(
        """
        SELECT j.id, j.title, j.location, j.url, j.score, j.score_breakdown,
               j.description, c.name AS company, c.ats_type, c.slug,
               (SELECT a.id FROM applications a WHERE a.job_id = j.id) AS app_id
        FROM jobs j JOIN companies c ON c.id = j.company_id WHERE j.id = ?
        """,
        (job_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"no job with id {job_id}")
    app_id = row["app_id"] or db.create_application(conn, job_id)

    # A tracked job always carries a score (same rule as the app's track
    # route); gate-failed jobs arrive unscored, so score them here.
    row = dict(row)
    if row["score"] is None:
        from scoring.score import score_job
        from scrapers.sweep import load_profile
        profile = load_profile()
        weight = next(
            (e.get("weight") for e in profile["companies"]
             if e["ats"] == row["ats_type"] and e["slug"] == row["slug"]),
            None,
        )
        result = score_job(
            {"title": row["title"], "description": row["description"],
             "company_weight": weight},
            profile["scoring"],
        )
        row["score"] = result.score
        row["score_breakdown"] = json.dumps(result.breakdown())
        conn.execute(
            "UPDATE jobs SET score = ?, score_breakdown = ? WHERE id = ?",
            (row["score"], row["score_breakdown"], job_id),
        )
        conn.commit()

    company_dir = find_company_dir(root, row["company"], company_names(conn))
    folder = company_dir / _safe_name(row["title"])
    folder.mkdir(parents=True, exist_ok=True)
    breakdown = ""
    if row["score_breakdown"]:
        breakdown = json.dumps(json.loads(row["score_breakdown"]), indent=2)
    (folder / f"job_{app_id}.md").write_text(
        f"# {row['title']} — {row['company']}\n\n"
        f"- app_id: {app_id}\n"
        f"- job_id: {row['id']}\n"
        f"- location: {row['location'] or '?'}\n"
        f"- score: {row['score']}\n"
        f"- apply here: {row['url'] or 'no url'}\n\n"
        f"## Score breakdown\n\n```json\n{breakdown}\n```\n\n"
        f"## Job description\n\n{row['description'] or '(none saved)'}\n"
    )
    compact = re.sub(r"[^A-Za-z0-9]", "", row["company"]) or "Company"
    version = next_resume_version(company_dir)
    return {"app_id": app_id, "job_id": row["id"], "company": row["company"],
            "title": row["title"], "url": row["url"], "folder": folder,
            "basename": f"Joshua_Walulik_Resume_{compact}_v{version}"}


RESUME_PREFIX = "Joshua_Walulik_Resume_"
_VERSIONED = re.compile(r"^(?P<label>.+_v(?P<n>\d+))$")


def version_label(basename: str) -> str | None:
    """'StubHub_v2' from 'Joshua_Walulik_Resume_StubHub_v2': the name an
    application's resume_version carries. None for a name with no _v<N>,
    such as the unversioned submitted marker."""
    if not basename.startswith(RESUME_PREFIX):
        return None
    m = _VERSIONED.match(basename[len(RESUME_PREFIX):])
    return m.group("label") if m else None


def role_folder(conn, app_id: int, root: Path) -> Path | None:
    """The folder start_job staged for an application: the one under its
    company's folder that holds job_<app_id>.md. None if it isn't there."""
    row = conn.execute(
        """
        SELECT c.name AS company FROM applications a
        JOIN jobs j ON j.id = a.job_id JOIN companies c ON c.id = j.company_id
        WHERE a.id = ?
        """,
        (app_id,),
    ).fetchone()
    if row is None:
        return None
    company_dir = find_company_dir(root, row["company"], company_names(conn))
    if not company_dir.is_dir():
        return None
    found = sorted(company_dir.rglob(f"job_{app_id}.md"))
    return found[0].parent if found else None


def folder_version(folder: Path) -> str | None:
    """The newest versioned resume PDF in a role folder, as a label. None
    when there is none, or when two different names share the top number
    (then only the user knows which one went out)."""
    best: dict[str, int] = {}
    for pdf in folder.glob(f"{RESUME_PREFIX}*.pdf"):
        label = version_label(pdf.stem)
        if label:
            best[label] = int(_VERSIONED.match(label).group("n"))
    if not best:
        return None
    top = max(best.values())
    labels = [label for label, n in best.items() if n == top]
    return labels[0] if len(labels) == 1 else None


def fill_resume_version(conn, app_id: int, root: Path, version: str | None = None) -> str | None:
    """Set an application's resume_version when it is submitted: the one
    given, else, only when none is recorded yet, the newest versioned PDF
    in its role folder. Returns the version now on the card, or None when
    there is none and none could be read."""
    row = conn.execute(
        "SELECT resume_version FROM applications WHERE id = ?", (app_id,)
    ).fetchone()
    if row is None:
        return None
    current = (row["resume_version"] or "").strip()
    if version is None:
        if current:
            return current
        folder = role_folder(conn, app_id, root)
        version = folder_version(folder) if folder else None
        if version is None:
            return None
    db.set_resume_version(conn, app_id, version)
    return version


def mark_ready(conn, app_ids: list[int]) -> list[int]:
    """Move each application to ready (resume rendered, not yet submitted).
    resume_build does this automatically; the command is the manual path."""
    return [a for a in app_ids if db.set_application_lane(conn, a, "ready")]


def mark_applied(conn, app_ids: list[int]) -> list[int]:
    """Move each application to applied; returns the ids that existed."""
    return [a for a in app_ids if db.set_application_lane(conn, a, "applied")]


def mark_skipped(conn, app_ids: list[int]) -> list[int]:
    """Move each application to skipped (Stage 2 Skip verdict)."""
    return [a for a in app_ids if db.set_application_lane(conn, a, "skipped")]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_list = sub.add_parser("list")
    p_list.add_argument("n", nargs="?", type=int, default=5)
    p_start = sub.add_parser("start")
    p_start.add_argument("job_ids", nargs="+", type=int)
    p_ready = sub.add_parser("ready")
    p_ready.add_argument("app_ids", nargs="+", type=int)
    p_applied = sub.add_parser("applied")
    p_applied.add_argument("app_ids", nargs="+", type=int)
    p_applied.add_argument(
        "--resume", metavar="VERSION",
        help="resume version submitted, e.g. Acme_v2 (default: the one on the card, "
             "else the newest versioned PDF in the role folder)",
    )
    p_skip = sub.add_parser("skip")
    p_skip.add_argument("app_ids", nargs="+", type=int)
    args = ap.parse_args()

    conn = db.get_connection()
    try:
        db.init_db(conn)
        if args.cmd == "list":
            for row in top_untracked(conn, args.n):
                print(f"  job {row['id']:>6}  score {row['score']:>5g}  "
                      f"{row['company']} — {row['title']}")
        elif args.cmd == "start":
            root = applications_dir()
            for job_id in args.job_ids:
                info = start_job(conn, job_id, root)
                print(f"  app {info['app_id']}: {info['company']} — {info['title']}\n"
                      f"      folder:   {info['folder']}\n"
                      f"      basename: {info['basename']}\n"
                      f"      apply:    {info['url'] or 'no url'}")
        elif args.cmd in ("ready", "applied", "skip"):
            movers = {"ready": mark_ready, "applied": mark_applied, "skip": mark_skipped}
            lane = "skipped" if args.cmd == "skip" else args.cmd
            moved = movers[args.cmd](conn, args.app_ids)
            missing = set(args.app_ids) - set(moved)
            print(f"  moved to {lane}: {moved or 'none'}")
            if args.cmd == "applied":
                root = applications_dir()
                for app_id in moved:
                    version = fill_resume_version(conn, app_id, root, args.resume)
                    print(
                        f"  app {app_id}: resume version {version}" if version else
                        f"  app {app_id}: resume version NOT set (no versioned PDF in its "
                        "role folder); pass --resume VERSION"
                    )
            if missing:
                print(f"  not found: {sorted(missing)}", file=sys.stderr)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
