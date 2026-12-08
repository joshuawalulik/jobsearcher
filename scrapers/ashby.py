"""Ashby ATS adapter: fetch a board's postings and normalize them to job dicts."""

import re

from scrapers import common

ATS_TYPE = "ashby"


_WORDS = re.compile(r"[^\W\d_]+")


def _words(text: str) -> set[str]:
    return set(_WORDS.findall(text.lower()))


def _postal_city(address) -> tuple[str | None, str | None]:
    """(addressLocality, addressRegion) from address.postalAddress, stripped."""
    if not isinstance(address, dict):
        return None, None
    postal = address.get("postalAddress")
    if not isinstance(postal, dict):
        return None, None
    locality, region = postal.get("addressLocality"), postal.get("addressRegion")
    locality = locality.strip() if isinstance(locality, str) and locality.strip() else None
    region = region.strip() if isinstance(region, str) and region.strip() else None
    return locality, region


def _compose_location(posting: dict) -> str | None:
    """Location string for the gate and the feed UI.

    Primary label, plus any secondaryLocations labels ("; "-joined), plus the
    posting address's "locality, region" in parens when the label hides the
    real city (some boards label every job with a display name like
    "Acme HQ" while address.postalAddress says New York). Duplicates are
    skipped case-insensitively, and the address is skipped whenever its
    locality or region shares a word with the labels, so an ordinary posting
    ("New York, New York", "JP-Tokyo") keeps its exact old string.
    """
    parts: list[str] = []
    primary = posting.get("location")
    if isinstance(primary, str) and primary.strip():
        parts.append(primary.strip())
    secondaries = posting.get("secondaryLocations")
    if isinstance(secondaries, list):
        for entry in secondaries:
            label = entry.get("location") if isinstance(entry, dict) else None
            if not isinstance(label, str) or not label.strip():
                continue
            label = label.strip()
            if label.lower() not in "; ".join(parts).lower():
                parts.append(label)
    base = "; ".join(parts) if parts else None
    locality, region = _postal_city(posting.get("address"))
    if locality is None:  # a region alone is not a city the gate can use
        return base
    address = f"{locality}, {region}" if region else locality
    if base is None:
        return address
    label_words = _words(base)
    if _words(locality) & label_words or (region and _words(region) & label_words):
        return base
    return f"{base} ({address})"


def fetch(slug: str, *, user_agent: str, timeout: float = 10.0):
    """Fetch the raw job-board payload for an Ashby board ({"jobs": [...]})."""
    url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
    raw = common.fetch_json(url, user_agent=user_agent, timeout=timeout)
    # Ashby can return 200 with an error-shaped body for unknown boards.
    if isinstance(raw, dict) and "jobs" not in raw:
        raise common.BoardNotFound(f"no 'jobs' key in Ashby payload for {slug!r}")
    return raw


def normalize(raw, slug: str | None = None) -> list[dict]:  # slug unused: jobUrl is ATS-hosted
    """Pure: raw Ashby payload ({"jobs": [...]}) → list of normalized job dicts."""
    postings = raw.get("jobs") if isinstance(raw, dict) else None
    if not isinstance(postings, list):
        raise common.FetchError(
            f"unexpected Ashby payload: expected a dict with a 'jobs' list, got {raw!r:.120}"
        )
    jobs: list[dict] = []
    for posting in postings:
        if not isinstance(posting, dict):
            print(f"warning: skipping non-dict Ashby posting: {posting!r:.120}")
            continue
        if posting.get("isListed") is False:
            continue
        external_id = posting.get("id")
        title = posting.get("title")
        if not external_id or not title:
            print(f"warning: skipping Ashby posting missing id or title: {posting!r:.120}")
            continue
        jobs.append(
            {
                "external_id": external_id,
                "title": title,
                "location": _compose_location(posting),
                "department": posting.get("department"),
                "url": posting.get("jobUrl"),
                "description": posting.get("descriptionPlain")
                or common.html_to_text(posting.get("descriptionHtml")),
                "posted_at": common.iso_to_utc_string(posting.get("publishedAt")),
            }
        )
    return jobs
