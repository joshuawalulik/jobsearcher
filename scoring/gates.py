"""Stage 1 hard gates: deterministic disqualifiers, drop-don't-score.

Pure functions: input is a job dict plus the `gates:` section of
profile.yaml, output is a GateResult. Every failure carries a
human-readable reason prefixed with its gate name ("location: ...") so
callers can both display and aggregate rejections. All failing gates are
reported, not just the first.
"""

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from scoring.text import (
    contains_keyword,
    keyword_pattern,
    matching_keywords,
    required_experience_years,
)

UTC_FORMAT = "%Y-%m-%d %H:%M:%S"  # matches SQLite datetime('now')

# The name each gate's reason opens with ("location: ..."), in the order
# check_gates runs them. Anything that groups stored reasons by gate reads
# this list, so a new gate must be added here.
GATE_NAMES = (
    "excluded-title",
    "location",
    "work-type",
    "clearance",
    "company snoozed",
    "age",
    "experience",
    "delisted",
)

# Posting work type is inferred from explicit markers in the location
# string (checked in this order; "NYC or Remote" reads as remote, the
# most permissive claim). Conflicts are asymmetric on purpose: a hybrid
# candidate can work a remote or an onsite posting (geography is the
# location gate's job), a remote-only candidate cannot work postings
# that require office presence, an onsite candidate cannot work
# remote-only postings.
_WORK_TYPE_MARKERS = [
    ("remote", ["remote", "distributed"]),
    ("hybrid", ["hybrid"]),
    ("onsite", ["onsite", "on-site", "in office", "in-office", "office-based"]),
]
_WORK_TYPE_CONFLICTS = {
    "remote": {"onsite", "hybrid"},
    "hybrid": set(),
    "onsite": {"remote"},
}


@dataclass(frozen=True)
class GateResult:
    passed: bool
    reasons: list[str] = field(default_factory=list)


def detect_work_type(location: str | None) -> str | None:
    """'remote' | 'hybrid' | 'onsite' from location markers, else None."""
    if not location:
        return None
    for work_type, markers in _WORK_TYPE_MARKERS:
        if any(contains_keyword(location, marker) for marker in markers):
            return work_type
    return None


def _excluded_title_reason(title: str, excluded: list[str]) -> str | None:
    hits = matching_keywords(title, excluded)
    if not hits:
        return None
    listed = ", ".join(f"'{kw}'" for kw in hits)
    return f"excluded-title: title contains {listed}"


def _location_reason(
    location: str | None, allowed: list[str], exact: list[str] | None = None
) -> str | None:
    """`allowed` entries match anywhere in the location; `exact` entries
    must be the whole location. The exact list is for bare labels such as
    "Remote", which as a substring would also admit "Remote - India"."""
    if not allowed:
        return None
    if not location:
        return "location: posting has no location to check against allowed_locations"
    lowered = location.lower()
    if any(part.lower() in lowered for part in allowed):
        return None
    if lowered.strip() in {entry.strip().lower() for entry in exact or []}:
        return None
    return f"location: '{location}' matches none of allowed_locations"


def _work_type_reason(location: str | None, work_cfg: dict) -> str | None:
    if not work_cfg.get("reject_conflicts"):
        return None
    posting = detect_work_type(location)
    mine = work_cfg["mine"]
    if posting in _WORK_TYPE_CONFLICTS.get(mine, set()):
        return f"work-type: posting is {posting}-marked, profile work type is {mine}"
    return None


# A clearance mention is weighed one sentence at a time, so "an active
# TS/SCI clearance is required" still rejects a posting that elsewhere says
# the company supports the process.
_CLEARANCE_SENTENCE = re.compile(r"[^.\n;!?•]+")


def _clearance_reason(
    text: str,
    clearance_keywords: list[str],
    ignore_phrases: list[str] | None = None,
    obtain_phrases: list[str] | None = None,
    upgrade_phrases: list[str] | None = None,
) -> str | None:
    """Reject postings that demand a security clearance the candidate lacks.

    ignore_phrases are blanked before matching (a legal notice that names
    the Employee Polygraph Protection Act is not a polygraph demand). A
    sentence that carries one of obtain_phrases offers the clearance on the
    job ("or willingness to obtain one"), so its keywords don't count,
    unless it also carries one of upgrade_phrases: "active Top Secret with
    eligibility to obtain SCI" asks for a clearance already held. Empty or
    missing lists give the plain keyword match.
    """
    for phrase in ignore_phrases or []:
        text = keyword_pattern(phrase).sub(" ", text)
    hits = matching_keywords(text, clearance_keywords)
    if hits and obtain_phrases:
        demanded = [
            sentence
            for sentence in _CLEARANCE_SENTENCE.findall(text)
            if not matching_keywords(sentence, obtain_phrases)
            or matching_keywords(sentence, upgrade_phrases or [])
        ]
        hits = [kw for kw in hits if any(contains_keyword(s, kw) for s in demanded)]
    if not hits:
        return None
    listed = ", ".join(f"'{kw}'" for kw in hits)
    return f"clearance: posting mentions {listed}"


def _snoozed_company_reason(company: str | None, snoozed: list[str]) -> str | None:
    """Reject postings from snoozed companies (mid-interview or off-limits).

    Case-insensitive exact match on the company name. An empty or missing
    list disables the gate; un-snoozing is deleting the name and rescoring.
    """
    if not snoozed or not company:
        return None
    if company.lower() in {name.lower() for name in snoozed}:
        return f"company snoozed: {company}"
    return None


def _experience_reason(description: str, max_years: int | None) -> str | None:
    """Reject postings demanding more experience than max_years. Absent or
    zero config disables the gate; a description with no years demand passes."""
    if not max_years:
        return None
    required = required_experience_years(description)
    if required is not None and required > max_years:
        return f"experience: asks for {required} years (max {max_years})"
    return None


def _age_reason(posted_at: str | None, max_days: int | None, now: datetime) -> str | None:
    """Reject postings older than max_days. Absent or zero config disables
    the gate (the delisted gate still catches dead links). Unknown or
    unparseable dates pass — we can't verify what isn't there."""
    if not max_days or not posted_at:
        return None
    try:
        posted = datetime.strptime(posted_at, UTC_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    age_days = (now - posted).days
    if age_days > max_days:
        return f"age: posted {age_days} days ago (max {max_days})"
    return None


def _delisted_reason(
    last_seen: str | None, max_days: int | None, now: datetime
) -> str | None:
    """Reject jobs the sweep hasn't seen on their board for max_days.

    The sweep bumps last_seen on every posting still listed, so a stale
    last_seen means the company took the posting down — the link is dead
    even if the posting is recent. Absent/zero config disables the gate;
    a missing or unparseable last_seen passes (nothing to verify). If a
    posting reappears, the next sweep + rescore un-rejects it.
    """
    if not max_days or not last_seen:
        return None
    try:
        seen = datetime.strptime(last_seen, UTC_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    days = (now - seen).days
    if days > max_days:
        return f"delisted: last seen on the board {days} days ago (max {max_days})"
    return None


def check_gates(job: dict, gates_cfg: dict, *, now: datetime) -> GateResult:
    """Run every gate; a job passes only if no gate objects."""
    title = job.get("title") or ""
    location = job.get("location")
    description = job.get("description") or ""

    reasons = [
        reason
        for reason in (
            _excluded_title_reason(title, gates_cfg["excluded_title_keywords"]),
            _location_reason(
                location,
                gates_cfg["allowed_locations"] or [],
                gates_cfg.get("allowed_locations_exact") or [],
            ),
            _work_type_reason(location, gates_cfg["work_type"]),
            _clearance_reason(
                f"{title}\n{description}",
                gates_cfg["clearance_keywords"],
                gates_cfg.get("clearance_ignore_phrases") or [],
                gates_cfg.get("clearance_obtain_phrases") or [],
                gates_cfg.get("clearance_upgrade_phrases") or [],
            ),
            _snoozed_company_reason(
                job.get("company"), gates_cfg.get("snoozed_companies") or []
            ),
            _age_reason(job.get("posted_at"), gates_cfg.get("max_posting_age_days"), now),
            _experience_reason(description, gates_cfg.get("max_required_experience_years")),
            _delisted_reason(
                job.get("last_seen"), gates_cfg.get("delisted_after_days"), now
            ),
        )
        if reason
    ]
    return GateResult(passed=not reasons, reasons=reasons)
