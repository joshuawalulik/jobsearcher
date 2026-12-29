"""Recommendation rules: which of a sweep's jobs are worth applying to.

Pure functions, like gates.py and score.py: no database, no network, no
clock of their own. The score ranks; these rules only decide whether a
well-scored job is put forward or held back, and every decision carries
a reason a person can read. All thresholds and phrase lists live in
config/profile.yaml under `recommend:`.

A job is checked by `judge`, which returns a Verdict:
  recommend  put forward, with any caveats worth knowing first
  hold       kept off the list, with the one reason that held it
A third decision, over_cap, comes only from `pick`: the job passed every
screen and the run's list was already full.

`pick` runs `judge` over a run's candidates, ranks what passed by score
and cuts the list to the per-run cap. Nothing here reads or writes the
score, the gates or the feed's order.
"""

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Mapping, Sequence

import outreach
from scoring.score import detect_seniority
from scoring.text import contains_keyword

RECOMMEND = "recommend"
HOLD = "hold"
OVER_CAP = "over_cap"


@dataclass(frozen=True)
class Verdict:
    decision: str            # RECOMMEND or HOLD
    reason: str              # why it is on the list, or what held it back
    caveats: list[str] = field(default_factory=list)


# --- small readers ----------------------------------------------------------


def normalize_title(title: str | None) -> str:
    """Titles compared the way a person reads them: case, spacing and
    punctuation don't make two postings different roles."""
    return " ".join(re.sub(r"[^a-z0-9+#]+", " ", (title or "").lower()).split())


_MONEY = r"\$\s?(\d{2,3})(?:,(\d{3}))?(?:\.\d+)?\s?([kK])?"
_PAY_RANGE = re.compile(
    _MONEY + r"(?:\s?(?:USD|/\s?(?:yr|year)|per year|a year|annually))?"
    # The second figure may drop its dollar sign: "$115-135K".
    r"\s?(?:-|–|—|to|and)\s?(?:USD\s?)?" + _MONEY.replace(r"\$", r"\$?", 1)
)
_PAY_MIN, _PAY_MAX = 30_000, 1_000_000


def _amount(hundreds: str, thousands: str | None, k: str | None) -> int | None:
    if thousands:
        value = int(hundreds) * 1000 + int(thousands)
    elif k:
        value = int(hundreds) * 1000
    else:
        return None
    return value if _PAY_MIN <= value <= _PAY_MAX else None


def pay_ceiling(text: str | None) -> int | None:
    """The highest top-of-range in a posting's stated pay, or None.

    Only ranges count ("$115K-$135K", "$115,000 to $135,000"): a lone
    figure is as likely a bonus, a funding round or a benefit. Several
    ranges (one per location or level) give the highest top, so a
    posting is only called under the floor when every band is.
    """
    tops = []
    for m in _PAY_RANGE.finditer(text or ""):
        low = _amount(m.group(1), m.group(2), m.group(3))
        # "$115-135K": the K belongs to both ends.
        high = _amount(m.group(4), m.group(5), m.group(6))
        if low is None and high is not None and not m.group(2):
            low = _amount(m.group(1), None, m.group(6))
        if low is not None and high is not None and high >= low:
            tops.append(high)
    return max(tops) if tops else None


_SENTENCE = re.compile(r"[^.\n;!?]+")
_OFFICE = re.compile(
    r"\b(?:in[- ](?:the[- ])?office|in[- ]person|on[- ]?site|office[- ]based|"
    r"from (?:the|our) [\w ]{0,30}office|in (?:the|our) [\w ]{0,30}office)\b",
    re.IGNORECASE,
)
_DAY_COUNT = re.compile(
    r"\b(\d|one|two|three|four|five)(?:\s?(?:-|–|to|or)\s?(\d|one|two|three|four|five))?"
    r"\+?\s?(?:x\s)?days?\b",
    re.IGNORECASE,
)
_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}


def _count(word: str) -> int:
    return _NUMBER_WORDS.get(word.lower()) or int(word)


def office_days(text: str | None) -> int | None:
    """Days a week in the office that the posting states, or None.

    Reads only sentences that talk about the office ("4 days a week in
    our NYC office", "in person five days"); a range ("2-3 days") counts
    as its top. A posting that covers several offices states several
    figures; the lowest one is returned, so a job is only called over
    the limit when every office it names is. Anything over 5 is not a
    day count.
    """
    found = []
    for sentence in _SENTENCE.findall(text or ""):
        if not _OFFICE.search(sentence):
            continue
        for m in _DAY_COUNT.finditer(sentence):
            days = max(_count(g) for g in m.groups() if g)
            if 1 <= days <= 5:
                found.append(days)
    return min(found) if found else None


def phrase_hits(text: str | None, phrases: Sequence[str]) -> list[str]:
    """Which of the phrases appear, whole-word and case-blind, in order."""
    if not text:
        return []
    return [p for p in phrases if contains_keyword(text, p)]


# --- the screens ------------------------------------------------------------
# Each returns a reason to hold the job back, or None. `apps` is every
# tracked application as a mapping with id, company, title, lane and
# since (ISO date the application last moved: applied_at, else updated).


def _days_since(since: str | None, today: date) -> int | None:
    if not since:
        return None
    try:
        return (today - date.fromisoformat(since[:10])).days
    except ValueError:
        return None


def same_role_reason(job: Mapping, apps: Sequence[Mapping], aliases: Mapping) -> str | None:
    """A role already on the tracker under another posting: a repost of
    an evergreen req, or the swept copy of a job added by hand."""
    title = normalize_title(job["title"])
    for app in apps:
        if app.get("job_id") == job.get("id"):
            continue
        if normalize_title(app["title"]) == title and outreach.same_company(
            job["company"], app["company"], aliases
        ):
            since = f" since {app['since'][:10]}" if app.get("since") else ""
            return (
                f"same role as application {app['id']} "
                f"({app['lane']}{since}): a repost or a second copy"
            )
    return None


def company_note(
    job: Mapping, apps: Sequence[Mapping], cfg: Mapping, aliases: Mapping, today: date
) -> str | None:
    """Another application at the same company, as a thing to know.

    Never a reason to hold a job back (the user's call, Dec 29, 2026:
    second roles at one company are often worth sending). An open
    application always shows; a rejection shows while it is recent.
    """
    note = cfg.get("company_note") or {}
    open_lanes = note.get("open_lanes") or []
    rejected_days = note.get("rejected_days", 0)
    for app in apps:
        if app.get("job_id") == job.get("id"):
            continue
        if not outreach.same_company(job["company"], app["company"], aliases):
            continue
        age = _days_since(app.get("since"), today)
        if app["lane"] in open_lanes:
            return f"application {app['id']} there is open ({app['lane']}): {app['title']}"
        if app["lane"] == "rejected" and rejected_days and age is not None and age <= rejected_days:
            return f"application {app['id']} there was turned down {age} days ago: {app['title']}"
    return None


def title_reason(job: Mapping, cfg: Mapping) -> str | None:
    """Level words in the title. The scorer lets stated years outrank a
    'Senior' title; a recommendation asks for both to agree."""
    hits = phrase_hits(job["title"], cfg.get("title_hold_words") or [])
    return f"title says '{hits[0]}'" if hits else None


def snooze_reason(job: Mapping, aliases: Mapping) -> str | None:
    name = outreach.snoozed_company(job["company"], aliases)
    return f"company snoozed: {name}" if name else None


def level_reason(job: Mapping, cfg: Mapping, years_cfg: Mapping | None) -> str | None:
    """The scorer's own level reading, then words in the body that the
    title and the years line can't show."""
    level, why = detect_seniority(job["title"] or "", job["description"], years_cfg)
    levels = cfg.get("levels") or []
    if levels and level not in levels:
        return f"{level} level: {why}"
    hits = phrase_hits(job["description"], cfg.get("level_phrases") or [])
    if hits:
        return f"the description says '{hits[0]}'"
    return None


def visa_ad_reason(job: Mapping, cfg: Mapping) -> str | None:
    """Labor-certification ads are postings a company must run, not open
    reqs. One phrase can be chance; the wording comes in sets."""
    hits = phrase_hits(job["description"], cfg.get("visa_ad_phrases") or [])
    need = cfg.get("visa_ad_min_hits", 2)
    if need and len(hits) >= need:
        quoted = ", ".join(f"'{h}'" for h in hits[:3])
        return f"reads as a labor-certification ad, not an open role: {quoted}"
    return None


def office_reason(job: Mapping, cfg: Mapping) -> str | None:
    limit = cfg.get("max_office_days", 0)
    days = office_days(job["description"])
    if limit and days is not None and days > limit:
        return f"{days} days a week in the office (limit {limit})"
    return None


def pay_reason(job: Mapping, cfg: Mapping) -> str | None:
    floor = cfg.get("pay_floor", 0)
    top = pay_ceiling(job["description"])
    if floor and top is not None and top < floor:
        return f"pay tops out at ${top:,}, under the ${floor:,} floor"
    return None


def fit_reason(job: Mapping, cfg: Mapping) -> str | None:
    """A saved second opinion of 'skip'. The opinion is written by hand
    in a Claude session, so it only ever holds a job back here; it never
    ranks one or puts one forward."""
    if cfg.get("hold_skip_verdicts") and job.get("fit_verdict") == "skip":
        return "second opinion on file says skip"
    return None


def caveats_for(
    job: Mapping, apps: Sequence[Mapping], cfg: Mapping, aliases: Mapping, today: date
) -> list[str]:
    """Things worth knowing before applying that don't hold a job back."""
    notes = []
    if company := company_note(job, apps, cfg, aliases, today):
        notes.append(company)
    for label, phrases in (cfg.get("caveat_phrases") or {}).items():
        hits = phrase_hits(job["description"], phrases)
        if hits:
            notes.append(f"{label.replace('_', ' ')}: '{hits[0]}'")
    days = office_days(job["description"])
    if days is not None:
        notes.append(f"{days} days a week in the office")
    top = pay_ceiling(job["description"])
    if top is None:
        notes.append("no pay range in the posting")
    if job.get("fit_verdict") == "skip":
        notes.append("second opinion on file says skip")
    return notes


# --- the decision -----------------------------------------------------------


def judge(
    job: Mapping,
    apps: Sequence[Mapping],
    cfg: Mapping,
    *,
    aliases: Mapping,
    years_cfg: Mapping | None,
    today: date,
) -> Verdict:
    """One job's verdict. The first screen that objects decides, in an
    order that puts the plainest reason first."""
    reason = (
        same_role_reason(job, apps, aliases)
        or snooze_reason(job, aliases)
        or visa_ad_reason(job, cfg)
        or title_reason(job, cfg)
        or level_reason(job, cfg, years_cfg)
        or office_reason(job, cfg)
        or pay_reason(job, cfg)
        or fit_reason(job, cfg)
    )
    if reason:
        return Verdict(HOLD, reason)
    score = job["score"]
    return Verdict(
        RECOMMEND,
        f"scored {score:g} (bar {cfg.get('min_score', 0):g}) and passed every screen",
        caveats_for(job, apps, cfg, aliases, today),
    )


def pick(
    candidates: Sequence[Mapping],
    apps: Sequence[Mapping],
    cfg: Mapping,
    *,
    aliases: Mapping,
    years_cfg: Mapping | None,
    today: date,
) -> list[dict]:
    """Judge a run's candidates and rank what passed.

    Returns one dict per candidate at or above the score bar:
    {job, decision, reason, caveats, rank}. Recommended jobs come first,
    best score first (job id breaks ties), ranked 1..N; past the per-run
    cap a job comes back as over_cap, so nothing is dropped without a
    line saying why. Two postings of one role at one company
    in the same run count once: the better-scored one stands.
    """
    floor = cfg.get("min_score", 0)
    cap = cfg.get("max_per_run", 0)
    ordered = sorted(
        (c for c in candidates if c["score"] is not None and c["score"] >= floor),
        key=lambda c: (-c["score"], c["id"]),
    )
    picked, held, seen_roles = [], [], {}
    for job in ordered:
        verdict = judge(job, apps, cfg, aliases=aliases, years_cfg=years_cfg, today=today)
        role = (outreach.company_key(job["company"], aliases), normalize_title(job["title"]))
        if verdict.decision == RECOMMEND and role in seen_roles:
            verdict = Verdict(HOLD, f"second posting of a role already listed (job {seen_roles[role]})")
        elif verdict.decision == RECOMMEND and cap and len(picked) >= cap:
            verdict = Verdict(
                OVER_CAP, f"passed every screen; the run's list is capped at {cap}", verdict.caveats
            )
        entry = {"job": job, "decision": verdict.decision, "reason": verdict.reason,
                 "caveats": verdict.caveats, "rank": None}
        if verdict.decision == RECOMMEND:
            seen_roles[role] = job["id"]
            picked.append(entry)
            entry["rank"] = len(picked)
        else:
            held.append(entry)
    return picked + held
