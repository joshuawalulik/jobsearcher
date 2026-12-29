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
from datetime import date, timedelta
from typing import Mapping, Sequence

import outreach
from scoring.score import detect_seniority
from scoring.text import contains_keyword, required_experience_years, sentences_outside_preferred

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
    ranges = pay_ranges(text)
    return max(high for _, high in ranges) if ranges else None


def pay_start(text: str | None) -> int | None:
    """The lowest bottom-of-range a posting states, or None. A band
    that starts very high says the level the title doesn't."""
    ranges = pay_ranges(text)
    return min(low for low, _ in ranges) if ranges else None


def pay_ranges(text: str | None) -> list[tuple[int, int]]:
    """Every stated pay range as (low, high)."""
    found = []
    for m in _PAY_RANGE.finditer(text or ""):
        low = _amount(m.group(1), m.group(2), m.group(3))
        # "$115-135K": the K belongs to both ends.
        high = _amount(m.group(4), m.group(5), m.group(6))
        if low is None and high is not None and not m.group(2):
            low = _amount(m.group(1), None, m.group(6))
        if low is not None and high is not None and high >= low:
            found.append((low, high))
    return found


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


# A requisition number as boards print it: six or more digits standing
# alone, with Workday's leading R allowed ("R0139261"). Digits inside a
# longer word (a UUID, a slug) are not one.
_REQ = re.compile(r"(?<![A-Za-z0-9])R?(\d{6,})(?![A-Za-z0-9])")
_REQ_LINE = re.compile(r"^Req:\s*(\S+)", re.MULTILINE)


def req_tokens(job: Mapping) -> set[str]:
    """Requisition numbers a posting carries: in its link, and on the
    'Req:' line a scraper adds when the board gives one."""
    text = job.get("url") or ""
    line = _REQ_LINE.search((job.get("description") or "")[:400])
    if line:
        text += " " + line.group(1)
    return set(_REQ.findall(text))


def _same_link(a: str | None, b: str | None) -> bool:
    # The query string stays: many boards keep the posting's id there
    # ("careers/job/?gh_jid=8367902"), so dropping it merges every job.
    return bool(_clean_link(a)) and _clean_link(a) == _clean_link(b)


_CAP = re.compile(
    r"\b(?:no more than|maximum of|max of|up to|limit of)\s+(\d{1,2})\s+(?:active\s+)?"
    r"(?:applications?|roles?|positions?)\b[^.\n]{0,40}?"
    r"\b(?:in any|in a|within|per|every)\s+(?:a\s+|the\s+)?(\d{1,3})[\s-]*(day|month|year)s?",
    re.IGNORECASE,
)
_CAP_UNIT_DAYS = {"day": 1, "month": 30, "year": 365}


def stated_cap(text: str | None) -> tuple[int, int] | None:
    """An application cap the posting itself states, as (limit, days):
    'no more than 3 applications in any 90 days' is (3, 90)."""
    m = _CAP.search(text or "")
    if not m:
        return None
    limit, days = int(m.group(1)), int(m.group(2)) * _CAP_UNIT_DAYS[m.group(3).lower()]
    return (limit, days) if limit and days else None


def stack_gaps(text: str | None, cfg: Mapping) -> list[tuple[str, str]]:
    """Technologies the requirements ask for that the profile lists as
    gaps, as (term, the sentence that asks). A sentence counts when it
    sits outside the preferred section, names a gap term with requirement
    wording (cues), names no technology the user does have (a pick-one
    list they satisfy) and carries no softening wording. One sentence
    per term, in the posting's order."""
    terms = cfg.get("terms") or []
    if not text or not terms:
        return []
    have, cues = cfg.get("have") or [], [c.lower() for c in cfg.get("cues") or []]
    soft = [p.lower() for p in cfg.get("soft") or []]
    ignore = cfg.get("ignore") or []
    found: dict[str, str] = {}
    for sentence in sentences_outside_preferred(text):
        low = sentence.lower()
        if not any(c in low for c in cues) or any(p in low for p in soft):
            continue
        if any(contains_keyword(sentence, h) for h in have):
            continue
        # Words that only look like a term ("go-to", "go deep") are blanked first.
        cleaned = sentence
        for phrase in ignore:
            cleaned = re.sub(re.escape(phrase), " ", cleaned, flags=re.IGNORECASE)
        for term in terms:
            if term not in found and contains_keyword(cleaned, term):
                found[term] = " ".join(sentence.split())
    return list(found.items())


_YEARS_ASKED = re.compile(r"(?<![\d.$])(\d{1,2})\s*\+?\s*(?:or more\s+)?years?\b", re.IGNORECASE)


def highest_years_asked(text: str | None) -> int | None:
    """The largest 'N years' figure outside the preferred section."""
    figures = [
        int(m.group(1))
        for sentence in sentences_outside_preferred(text or "")
        for m in _YEARS_ASKED.finditer(sentence)
        if 1 <= int(m.group(1)) <= 15
    ]
    return max(figures) if figures else None


def _quote(sentence: str, limit: int = 90) -> str:
    sentence = sentence.lstrip("-*•·– ").strip()
    return sentence if len(sentence) <= limit else sentence[: limit - 1].rstrip() + "…"


# --- the screens ------------------------------------------------------------
# Each returns a reason to hold the job back, or None. `apps` is every
# tracked application as a mapping with id, company, title, lane and
# since (ISO date the application last moved: applied_at, else updated),
# plus url and applied_at where the copy and cap screens need them.


def _days_since(since: str | None, today: date) -> int | None:
    if not since:
        return None
    try:
        return (today - date.fromisoformat(since[:10])).days
    except ValueError:
        return None


def _same_role_app(job: Mapping, apps: Sequence[Mapping], aliases: Mapping) -> Mapping | None:
    title = normalize_title(job["title"])
    for app in apps:
        if app.get("job_id") == job.get("id"):
            continue
        if normalize_title(app["title"]) == title and outreach.same_company(
            job["company"], app["company"], aliases
        ):
            return app
    return None


def _copy_app(job: Mapping, apps: Sequence[Mapping]) -> tuple[Mapping, str] | None:
    """(application, how it matches) for the same posting under another row."""
    tokens = req_tokens(job)
    for app in apps:
        if app.get("job_id") == job.get("id"):
            continue
        if _same_link(job.get("url"), app.get("url")):
            return app, "the link matches"
        shared = tokens & req_tokens(app)
        if shared:
            return app, f"requisition {sorted(shared)[0]} matches"
    return None


def _same_role_text(app: Mapping) -> str:
    since = f" since {app['since'][:10]}" if app.get("since") else ""
    return (
        f"same role as application {app['id']} "
        f"({app['lane']}{since}): a repost or a second copy"
    )


def same_role_reason(job: Mapping, apps: Sequence[Mapping], aliases: Mapping) -> str | None:
    """A role already on the tracker under another posting: a repost of
    an evergreen req, or the swept copy of a job added by hand."""
    app = _same_role_app(job, apps, aliases)
    return _same_role_text(app) if app else None


def copy_reason(job: Mapping, apps: Sequence[Mapping]) -> str | None:
    """The same posting already on the tracker under another row: its
    link or its requisition number matches a tracked job's, whatever
    the company and title say (a board's copy of a job added by hand,
    or one req listed under a parent company and its brand)."""
    found = _copy_app(job, apps)
    if found is None:
        return None
    app, how = found
    return f"same posting as application {app['id']} ({app['lane']}): {how}"


def _clean_link(url: str | None) -> str:
    return (url or "").split("#")[0].strip().rstrip("/").lower()


def twin_index(apps: Sequence[Mapping], aliases: Mapping) -> dict:
    """The tracked applications keyed for lookup, so a page of feed rows
    costs one pass over them instead of one pass per row. The first
    application in the list wins a key, as it does in the screens."""
    roles: dict = {}
    links: dict = {}
    tokens: dict = {}
    for app in apps:
        company = outreach.company_key(app["company"], aliases)
        if company:
            roles.setdefault((company, normalize_title(app["title"])), app)
        link = _clean_link(app.get("url"))
        if link:
            links.setdefault(link, app)
        for token in req_tokens(app):
            tokens.setdefault(token, app)
    return {"roles": roles, "links": links, "tokens": tokens}


def _twin(app: Mapping, kind: str, reason: str) -> dict:
    return {
        "app_id": app["id"], "lane": app["lane"], "since": app.get("since"),
        "kind": kind, "reason": reason,
    }


def tracked_twin(
    job: Mapping, apps: Sequence[Mapping], aliases: Mapping, index: dict | None = None
) -> dict | None:
    """The tracked application this posting repeats, for the feed's flag:
    the same role (company and title) first, then the same posting (link
    or requisition number). None when it repeats nothing. The feed shows
    it and leaves the row where it ranks; only the recommendation list
    holds such a job back.

    With an index from twin_index the answer is looked up; it is only
    for a job that has no application of its own, which is every row the
    feed asks about.
    """
    if index is None:
        app = _same_role_app(job, apps, aliases)
        if app is not None:
            return _twin(app, "role", _same_role_text(app))
        found = _copy_app(job, apps)
        if found is None:
            return None
        app, how = found
    else:
        company = outreach.company_key(job["company"], aliases)
        app = index["roles"].get((company, normalize_title(job["title"]))) if company else None
        if app is not None:
            return _twin(app, "role", _same_role_text(app))
        found = _indexed_copy(job, apps, index)
        if found is None:
            return None
        app, how = found
    return _twin(app, "posting", f"same posting as application {app['id']} ({app['lane']}): {how}")


def _indexed_copy(job: Mapping, apps: Sequence[Mapping], index: dict):
    """_copy_app's answer from the index: the earliest application in the
    list that shares the link or a requisition number, link first within
    one application."""
    by_link = index["links"].get(_clean_link(job.get("url")))
    shared = {
        token: index["tokens"][token] for token in req_tokens(job) if token in index["tokens"]
    }
    if by_link is None and not shared:
        return None
    order = {id(app): position for position, app in enumerate(apps)}
    best = None
    if by_link is not None:
        best = (order[id(by_link)], 0, by_link, "the link matches")
    for app in {id(a): a for a in shared.values()}.values():
        token = sorted(t for t in req_tokens(job) & req_tokens(app))[0]
        candidate = (order[id(app)], 1, app, f"requisition {token} matches")
        if best is None or candidate[:2] < best[:2]:
            best = candidate
    return best[2], best[3]


def tracked_copies(jobs: Sequence[Mapping], apps: Sequence[Mapping]) -> list[tuple[int, str]]:
    """(job id, reason) for each job that is the same posting as a tracked
    application under another row: the link or a requisition number
    matches. Same company and title alone is not enough here, since a
    reposted role can be worth a fresh look; that one only gets a flag."""
    index = twin_index(apps, {})
    found = []
    for job in jobs:
        hit = _indexed_copy(job, apps, index)
        if hit is not None:
            app, how = hit
            found.append((job["id"], f"same posting as application {app['id']} ({app['lane']}): {how}"))
    return found


def _cap_for(job: Mapping, cfg: Mapping, aliases: Mapping) -> tuple[int, int, str] | None:
    """(limit, days, where it came from): the posting's own sentence
    first, then a cap typed into the profile for that company."""
    caps = cfg.get("application_caps") or {}
    if caps.get("read_postings"):
        stated = stated_cap(job.get("description"))
        if stated:
            return (*stated, "the posting")
    for entry in caps.get("companies") or []:
        if outreach.same_company(job["company"], entry.get("company", ""), aliases):
            if entry.get("max") and entry.get("days"):
                return (int(entry["max"]), int(entry["days"]), "your profile")
    return None


def cap_status(
    job: Mapping, apps: Sequence[Mapping], cfg: Mapping, aliases: Mapping, today: date
) -> tuple[str, bool] | None:
    """The company's application cap and how much of it is used, as
    (sentence, at the cap). Counts applications actually submitted
    (applied_at set) at that company inside the window."""
    cap = _cap_for(job, cfg, aliases)
    if not cap:
        return None
    limit, days, source = cap
    ages = sorted(
        age
        for app in apps
        if app.get("applied_at")
        and outreach.same_company(job["company"], app["company"], aliases)
        and (age := _days_since(app["applied_at"], today)) is not None
        and 0 <= age < days
    )
    text = f"application cap from {source}: {limit} per {days} days, {len(ages)} used"
    if len(ages) < limit:
        return text, False
    # The slot that frees first belongs to the oldest application still counted.
    frees = today + timedelta(days=days - ages[-1])
    return f"{text}; the next slot opens {frees.isoformat()}", True


def cap_reason(
    job: Mapping, apps: Sequence[Mapping], cfg: Mapping, aliases: Mapping, today: date
) -> str | None:
    status = cap_status(job, apps, cfg, aliases, today)
    return status[0] if status and status[1] else None


def senior_notes(job: Mapping, cfg: Mapping, years_cfg: Mapping | None) -> list[str]:
    """Signs of a senior role behind a mid-level title. Caveats only
    (the user's call, Dec 29, 2026): on the jobs he pursued, duty wording
    was wrong as often as right."""
    signals = cfg.get("senior_signals") or {}
    text = job.get("description")
    notes = []
    start, bar = pay_start(text), signals.get("pay_start", 0)
    if bar and start is not None and start >= bar:
        notes.append(f"pay band starts at ${start:,}: reads senior")
    hits = phrase_hits(text, signals.get("duty_phrases") or [])
    need = signals.get("duty_min_hits", 0)
    if need and len(hits) >= need:
        notes.append("senior duties: " + ", ".join(f"'{h}'" for h in hits[:3]))
    years_bar = signals.get("years", 0)
    asked, read = highest_years_asked(text), required_experience_years(text or "")
    if years_bar and asked is not None and asked >= years_bar and (read is None or read < years_bar):
        notes.append(f"asks for {asked}+ years somewhere in the requirements")
    return notes


def stack_notes(job: Mapping, cfg: Mapping) -> list[str]:
    """Must-have technologies outside paid experience. Caveats only
    (the user's call, Dec 29, 2026)."""
    gaps = cfg.get("stack_gaps") or {}
    limit = gaps.get("max_shown", 2)
    by_sentence: dict[str, list[str]] = {}
    for term, sentence in stack_gaps(job.get("description"), gaps):
        by_sentence.setdefault(sentence, []).append(term)
    return [
        f"requires {', '.join(terms)}: '{_quote(sentence)}'"
        for sentence, terms in list(by_sentence.items())[: limit or None]
    ]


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
        return f"asks for {days} days a week in the office; you allow up to {limit}"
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
    job: Mapping,
    apps: Sequence[Mapping],
    cfg: Mapping,
    aliases: Mapping,
    today: date,
    years_cfg: Mapping | None = None,
) -> list[str]:
    """Things worth knowing before applying that don't hold a job back."""
    notes = []
    if company := company_note(job, apps, cfg, aliases, today):
        notes.append(company)
    if cap := cap_status(job, apps, cfg, aliases, today):
        notes.append(cap[0])
    notes += stack_notes(job, cfg)
    notes += senior_notes(job, cfg, years_cfg)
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
        or copy_reason(job, apps)
        or snooze_reason(job, aliases)
        or visa_ad_reason(job, cfg)
        or title_reason(job, cfg)
        or level_reason(job, cfg, years_cfg)
        or office_reason(job, cfg)
        or pay_reason(job, cfg)
        or cap_reason(job, apps, cfg, aliases, today)
        or fit_reason(job, cfg)
    )
    if reason:
        return Verdict(HOLD, reason)
    score = job["score"]
    return Verdict(
        RECOMMEND,
        f"scored {score:g} (bar {cfg.get('min_score', 0):g}) and passed every screen",
        caveats_for(job, apps, cfg, aliases, today, years_cfg),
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
