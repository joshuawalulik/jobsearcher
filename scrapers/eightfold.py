"""Eightfold careers-site adapter: search a board's JSON API, fetch each
posting's detail, and normalize to job dicts.

An Eightfold site serves two JSON endpoints under its own host:

    /api/pcsx/search            a page of 10 postings for a query + location
    /api/pcsx/position_details  one posting, with the description

Both answer 429 to a client with no session, and 200 once the request
carries the visitor cookie the careers page sets, so fetch() loads that
page first and keeps one client for the whole board. Nothing here drives
a browser.

These boards are far larger than a Greenhouse or Lever one (thousands of
postings), so a board is swept as the searches listed for it in
profile.yaml (scraper.eightfold.boards), never whole. The list call has no
description, which costs one detail call per posting; details are reused
from the previous sweep's cached payload while a posting's postedTs is
unchanged, so a steady-state sweep makes a handful of calls.
"""

import json
import re
import time

import httpx

from scrapers import common

ATS_TYPE = "eightfold"

PAGE_SIZE = 10
DEFAULT_MAX_RESULTS = 100   # per search
DEFAULT_MAX_DETAILS = 80    # new detail calls per sweep

_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+")


def board_for(slug: str, boards) -> dict:
    """The profile.yaml entry for a board, validated. Raises FetchError."""
    for board in boards or []:
        if isinstance(board, dict) and board.get("slug") == slug:
            break
    else:
        raise common.FetchError(
            f"no scraper.eightfold.boards entry for slug {slug!r} in profile.yaml"
        )
    host, domain = board.get("host"), board.get("domain")
    if not isinstance(host, str) or not _HOST.fullmatch(host):
        raise common.FetchError(f"eightfold board {slug!r}: bad host {host!r}")
    if not isinstance(domain, str) or not _HOST.fullmatch(domain):
        raise common.FetchError(f"eightfold board {slug!r}: bad domain {domain!r}")
    searches = board.get("searches")
    if not isinstance(searches, list) or not searches:
        raise common.FetchError(f"eightfold board {slug!r}: no searches listed")
    for search in searches:
        if not isinstance(search, dict) or not isinstance(search.get("query"), str):
            raise common.FetchError(f"eightfold board {slug!r}: bad search {search!r}")
    return board


def load_previous(slug: str) -> dict:
    """Detail payloads from the last sweep's cache file, keyed by posting id."""
    path = common.CACHE_DIR / f"{ATS_TYPE}_{slug}.json"
    try:
        details = json.loads(path.read_text()).get("details")
    except (OSError, ValueError, AttributeError):
        return {}
    return details if isinstance(details, dict) else {}


def _get_json(client, url: str, params: dict):
    try:
        response = client.get(url, params=params)
    except httpx.HTTPError as exc:
        raise common.FetchError(f"request failed: {exc}") from exc
    if response.status_code == 404:
        raise common.BoardNotFound(f"404 from {url}")
    if response.status_code != 200:
        raise common.FetchError(f"HTTP {response.status_code} from {url}")
    try:
        body = response.json()
    except ValueError as exc:
        raise common.FetchError(f"malformed JSON from {url}: {exc}") from exc
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        raise common.FetchError(f"unexpected Eightfold payload from {url}: {body!r:.120}")
    return data


def _search(client, base: str, domain: str, search: dict, max_results: int, delay: float):
    """Every posting one search returns, newest first, up to max_results."""
    found: list[dict] = []
    start = 0
    while start < max_results:
        params = {
            "domain": domain,
            "query": search["query"],
            "start": start,
            "sort_by": "timestamp",
        }
        if search.get("location"):
            params["location"] = search["location"]
        time.sleep(delay)
        page = _get_json(client, f"{base}/api/pcsx/search", params).get("positions")
        if not isinstance(page, list) or not page:
            break
        found.extend(p for p in page if isinstance(p, dict))
        if len(page) < PAGE_SIZE:
            break
        start += PAGE_SIZE
    return found[:max_results]


_DETAIL_KEYS = ("jobDescription", "publicUrl")


def _slim(detail: dict, position: dict) -> dict:
    """The parts of a detail payload worth caching (it also carries videos,
    blog posts and other page furniture). postedTs is the list entry's, so
    the next sweep's reuse check compares like with like."""
    kept = {k: detail[k] for k in _DETAIL_KEYS if k in detail}
    kept.update({k: v for k, v in detail.items() if k.startswith("efcustomText")})
    kept["postedTs"] = position.get("postedTs")
    return kept


def fetch(
    slug: str,
    *,
    user_agent: str,
    timeout: float = 10.0,
    board: dict,
    delay: float = 1.0,
    previous: dict | None = None,
    client=None,
):
    """Fetch a board's configured searches plus each posting's detail.

    Returns {"host", "positions": [...], "details": {id: detail}}. A posting
    whose detail call fails keeps its list entry with no detail, so it still
    counts as seen and the description is retried at the next sweep.
    `previous` is the last sweep's details (default: read from the cache);
    `client` is an httpx.Client stand-in for tests.
    """
    host, domain = board["host"], board["domain"]
    base = f"https://{host}"
    max_results = int(board.get("max_results") or DEFAULT_MAX_RESULTS)
    max_details = int(board.get("max_details") or DEFAULT_MAX_DETAILS)
    if previous is None:
        previous = load_previous(slug)

    own_client = client is None
    if own_client:
        client = httpx.Client(
            headers={"User-Agent": user_agent}, timeout=timeout, follow_redirects=True
        )
    try:
        # The careers page sets the visitor cookie the API insists on.
        try:
            page = client.get(f"{base}/careers")
        except httpx.HTTPError as exc:
            raise common.FetchError(f"request failed: {exc}") from exc
        if page.status_code == 404:
            raise common.BoardNotFound(f"404 from {base}/careers")
        if page.status_code != 200:
            raise common.FetchError(f"HTTP {page.status_code} from {base}/careers")

        positions: dict[str, dict] = {}
        for search in board["searches"]:
            for position in _search(client, base, domain, search, max_results, delay):
                if position.get("id") is not None:
                    positions.setdefault(str(position["id"]), position)

        details: dict[str, dict] = {}
        fetched = 0
        for pid, position in positions.items():
            old = previous.get(pid)
            if isinstance(old, dict) and old.get("postedTs") == position.get("postedTs"):
                details[pid] = old
                continue
            if fetched >= max_details:
                continue
            fetched += 1
            time.sleep(delay)
            try:
                detail = _get_json(
                    client,
                    f"{base}/api/pcsx/position_details",
                    {"position_id": pid, "domain": domain, "hl": "en"},
                )
                details[pid] = _slim(detail, position)
            except common.FetchError as exc:
                print(f"warning: no detail for Eightfold posting {pid}: {exc}")
    finally:
        if own_client:
            client.close()
    return {"host": host, "positions": list(positions.values()), "details": details}


def _first(value) -> str | None:
    """Eightfold custom fields arrive as one-item lists."""
    if isinstance(value, list):
        value = value[0] if value else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def _location(position: dict, work_site: str | None) -> str | None:
    """Every listed location, "; "-joined, plus a remote tag the gate can read.

    The list's own workLocationOption says "onsite" for every posting, so
    remote is read from the detail's work-site line ("0 days / week
    in-office – remote").
    """
    places = position.get("standardizedLocations") or position.get("locations")
    parts = [p.strip() for p in places if isinstance(p, str) and p.strip()] if isinstance(places, list) else []
    if work_site and "remote" in work_site.lower():
        if any(p.endswith(", US") or p.startswith("United States") for p in parts):
            parts.append("Remote - US")
        else:
            parts.append("Remote")
    return "; ".join(parts) or None


def normalize(raw, slug: str | None = None) -> list[dict]:  # slug unused: URLs come from the payload
    """Pure: fetch()'s payload → list of normalized job dicts."""
    positions = raw.get("positions") if isinstance(raw, dict) else None
    if not isinstance(positions, list):
        raise common.FetchError(
            f"unexpected Eightfold payload: expected a dict with a 'positions' list, got {raw!r:.120}"
        )
    details = raw.get("details") if isinstance(raw.get("details"), dict) else {}
    host = raw.get("host")
    jobs: list[dict] = []
    for position in positions:
        if not isinstance(position, dict):
            print(f"warning: skipping non-dict Eightfold posting: {position!r:.120}")
            continue
        external_id, title = position.get("id"), position.get("name")
        if external_id is None or not title:
            print(f"warning: skipping Eightfold posting missing id or name: {position!r:.120}")
            continue
        external_id = str(external_id)
        detail = details.get(external_id)
        detail = detail if isinstance(detail, dict) else {}
        work_site = _first(detail.get("efcustomTextWorkSite"))
        description = common.html_to_text(detail.get("jobDescription"))
        if description and work_site:
            description = f"Work site: {work_site}\n\n{description}"
        # The board's own requisition number ("R0139261"), which its link
        # never shows. Kept as a line so a posting can be matched to a
        # job tracked from the employer's other site.
        req = position.get("displayJobId")
        if description and isinstance(req, str) and req.strip() and req.strip() != external_id:
            description = f"Req: {req.strip()}\n{description}"
        url = detail.get("publicUrl")
        if not url and host and isinstance(position.get("positionUrl"), str):
            url = f"https://{host}{position['positionUrl']}"
        posted = position.get("postedTs")
        jobs.append(
            {
                "external_id": external_id,
                "title": title,
                "location": _location(position, work_site),
                "department": position.get("department"),
                "url": url,
                "description": description,
                "posted_at": common.epoch_ms_to_utc_string(posted * 1000)
                if isinstance(posted, (int, float)) and not isinstance(posted, bool)
                else None,
            }
        )
    return jobs
