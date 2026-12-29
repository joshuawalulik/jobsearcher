"""Rescore command: run gates + scorer over every job in the DB.

Run as: python -m scoring.rescore

Applies the current config/profile.yaml to all jobs so profile edits take
effect instantly. Gate-rejected jobs store their reasons in gate_reason
and get a NULL score; survivors store score + JSON breakdown.
"""

import json
from collections import Counter
from datetime import datetime, timedelta, timezone

import db
from scoring.gates import UTC_FORMAT, GateResult, check_gates
from scoring.score import score_job
from scrapers.sweep import load_profile


# Jobs read per query. Descriptions are long: reading every job at once held
# about 800 MB, and one long read keeps other writers waiting on the lock.
_CHUNK = 1000


# A job the rescore may leave alone: already stored as delisted, not seen
# on its board since the cutoff, never tracked and not hand-added. Nothing
# in the profile can bring it back (the delisted gate still rejects it),
# and a sweep that sees it again bumps last_seen past the cutoff.
_SETTLED = """
    j.gate_failed = 1 AND j.gate_reason LIKE '%delisted:%'
    AND j.last_seen < :cutoff
    AND c.ats_type <> 'manual'
    AND NOT EXISTS (SELECT 1 FROM applications a WHERE a.job_id = j.id)
"""


def settled_cutoff(profile: dict, now: datetime) -> str | None:
    """The last_seen before which a delisted job is skipped, or None for
    'skip nothing'.

    Off when maintenance.rescore_skip_unseen_days is absent or 0, and off
    when the delisted gate is off (then nothing is settled). The wait is
    never shorter than the delisted gate's own, so raising that gate past
    the skip setting can't strand a job as rejected.
    """
    skip_days = (profile.get("maintenance") or {}).get("rescore_skip_unseen_days") or 0
    gate_days = (profile.get("gates") or {}).get("delisted_after_days") or 0
    if skip_days <= 0 or gate_days <= 0:
        return None
    return (now - timedelta(days=max(skip_days, gate_days) + 1)).strftime(UTC_FORMAT)


def _job_chunks(conn, cutoff: str | None = None):
    """Every job with what gates and scoring need, _CHUNK at a time by id.
    With a cutoff, settled jobs (see _SETTLED) are left out."""
    # COALESCE: a job never scored has NULL gate columns, and NOT (NULL)
    # is NULL, which would silently leave new jobs out of the rescore.
    skip = f"AND NOT COALESCE(({_SETTLED}), 0)" if cutoff else ""
    last_id = 0
    while True:
        rows = conn.execute(
            f"""
            SELECT j.id, j.title, j.location, j.description, j.posted_at, j.last_seen,
                   j.gate_failed AS old_gate_failed, j.gate_reason AS old_gate_reason,
                   j.score AS old_score, j.score_breakdown AS old_breakdown,
                   c.name AS company,
                   c.ats_type = 'manual' AS is_manual,
                   c.ats_type AS company_ats, c.slug AS company_slug,
                   EXISTS (SELECT 1 FROM applications a WHERE a.job_id = j.id)
                       AS is_tracked
            FROM jobs j JOIN companies c ON c.id = j.company_id
            WHERE j.id > :last_id {skip} ORDER BY j.id LIMIT :chunk
            """,  # nosec B608: skip is the fixed _SETTLED text, values are bound
            {"last_id": last_id, "chunk": _CHUNK, "cutoff": cutoff},
        ).fetchall()
        if not rows:
            return
        yield rows
        last_id = rows[-1]["id"]


def rescore_all(conn, profile: dict, *, now: datetime) -> dict:
    """Rescore every job. Returns summary counts.

    All the reading and scoring happens first; the results are then written
    in one short transaction, and only for jobs whose stored result differs.
    The write lock used to be held from the first job to the last (about two
    minutes of regex work), which is what a page or another session ran into
    as "database is locked".
    """
    gates_cfg = profile["gates"]
    scoring_cfg = profile["scoring"]
    # Optional per-company score multipliers from the watchlist.
    company_weights = {
        (entry["ats"], entry["slug"]): entry["weight"]
        for entry in profile.get("companies") or []
        if "weight" in entry
    }
    # Manually-added jobs (ats_type 'manual') are scored like any other
    # so profile edits keep their fit number fresh, but they skip gates:
    # gates exist to drop scraping noise, and a hand-added job is wanted
    # by definition. The feed excludes them regardless (tracker-only).
    rejections_by_gate: Counter[str] = Counter()
    total = passed = 0
    # (gate_failed, gate_reason, score, score_breakdown, id) per changed job.
    changes: list[tuple] = []
    # Long-delisted jobs keep their stored rejection and are only counted.
    cutoff = settled_cutoff(profile, now)
    skipped = 0
    if cutoff:
        skipped = conn.execute(
            f"SELECT COUNT(*) FROM jobs j JOIN companies c ON c.id = j.company_id WHERE {_SETTLED}",  # nosec B608: fixed text
            {"cutoff": cutoff},
        ).fetchone()[0]
        total += skipped
        if skipped:
            rejections_by_gate["delisted"] += skipped
    for rows in _job_chunks(conn, cutoff):
        for job in rows:
            total += 1
            job_dict = dict(job)
            stored = (
                job_dict.pop("old_gate_failed"), job_dict.pop("old_gate_reason"),
                job_dict.pop("old_score"), job_dict.pop("old_breakdown"),
            )
            is_tracked = job_dict.pop("is_tracked")
            job_dict["company_weight"] = company_weights.get(
                (job_dict.pop("company_ats"), job_dict.pop("company_slug"))
            )
            gate = (
                GateResult(passed=True)
                if job_dict.pop("is_manual")
                else check_gates(job_dict, gates_cfg, now=now)
            )
            if not gate.passed:
                for reason in gate.reasons:
                    rejections_by_gate[reason.split(":", 1)[0]] += 1
                if is_tracked:
                    # A tracked job keeps a fresh fit score even when
                    # gate-rejected — gates decide feed entry, not whether a
                    # job the user chose deserves a number.
                    result = score_job(job_dict, scoring_cfg)
                    fresh = (1, "; ".join(gate.reasons), result.score,
                             json.dumps(result.breakdown()))
                else:
                    fresh = (1, "; ".join(gate.reasons), None, None)
            else:
                passed += 1
                result = score_job(job_dict, scoring_cfg)
                fresh = (0, None, result.score, json.dumps(result.breakdown()))
            if fresh != stored:
                changes.append((*fresh, job_dict["id"]))
    conn.executemany(
        """UPDATE jobs SET gate_failed = ?, gate_reason = ?,
           score = ?, score_breakdown = ? WHERE id = ?""",
        changes,
    )
    conn.commit()
    return {
        "total": total,
        "passed": passed,
        "rejected": total - passed,
        "skipped": skipped,
        "rejections_by_gate": dict(rejections_by_gate),
    }


def main() -> None:
    profile = load_profile()
    conn = db.get_connection()
    db.init_db(conn)
    summary = rescore_all(conn, profile, now=datetime.now(timezone.utc))
    print(
        f"Rescored {summary['total']} jobs: {summary['passed']} scored, "
        f"{summary['rejected']} gate-rejected"
    )
    if summary["rejections_by_gate"]:
        print("Rejections by gate (a job can fail several):")
        for gate, count in sorted(
            summary["rejections_by_gate"].items(), key=lambda kv: -kv[1]
        ):
            print(f"  {gate}: {count}")


if __name__ == "__main__":
    main()
