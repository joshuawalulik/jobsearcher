"""FastAPI + HTMX UI: matches feed, dismiss, re-score, profile editor.

Rendering is read-only over what Phase 2 stored — the feed's "why
ranked here" block is the score_breakdown JSON verbatim, and the
rejected view is the stored gate_reason strings. No scoring logic here.
"""

import json
import logging
import re
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.routing import Match
from markupsafe import Markup, escape

import analytics
import contact_sync
import db
import demo
import email_sync
import external_leads
import outreach
import apply_run
import profile_io
import recommend
import recommend_run
import referral_watch
import schedule
import security
from autosweep import sweep_and_rescore
from scoring import gates
from scoring.rescore import rescore_all
from scoring.score import score_job
from scrapers import common as scraper_common
from scrapers import lookup
from scrapers.sweep import load_profile

FRONTEND_DIR = Path(__file__).parent / "frontend"
# Demo mode (JOBSEARCHER_DEMO=1) reads its own profile and never the real one.
PROFILE_PATH = demo.PROFILE_PATH if demo.ENABLED else profile_io.PROFILE_PATH
REJECTED_ROWS_PER_GATE = 100
SWEEP_TIMES = ((8 * 60 + 30, "8:30 AM"), (16 * 60 + 30, "4:30 PM"))  # launchd schedule
VIEW_DECIDE, VIEW_ALL = "decide", "all"  # Matches views; decide is the default
FEED_PAGE = 50  # rows per load; paging mechanics, not a preference
DISMISSED_ROWS = 100


# A sweep's rescore can hold the database's write lock for a minute or more.
# A worker that starts in that window (a --reload restart) must wait: if it
# exits, the reloader keeps the port open with nothing behind it, and every
# page hangs until the next code change.
STARTUP_LOCK_WAIT_SECONDS = 300
STARTUP_LOCK_RETRY_SECONDS = 2


def init_db_when_free(
    wait_seconds: float = STARTUP_LOCK_WAIT_SECONDS,
    retry_seconds: float = STARTUP_LOCK_RETRY_SECONDS,
    sleep=time.sleep,
) -> None:
    """Run init_db, waiting out a locked database instead of failing on it."""
    deadline = time.monotonic() + wait_seconds
    while True:
        conn = db.get_connection()
        try:
            db.enable_wal(conn)
            db.init_db(conn)
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or time.monotonic() >= deadline:
                raise
            print(f"Database is locked, retrying startup in {retry_seconds}s", flush=True)
        finally:
            conn.close()
        sleep(retry_seconds)


@asynccontextmanager
async def lifespan(app: FastAPI):
    if demo.ENABLED:
        demo.start_logging()
        demo.ensure_seed()  # the real database is never opened in demo mode
    else:
        init_db_when_free()
    yield


async def check_form(request: Request) -> None:
    """Size and shape limits on every submitted form, whichever route reads it."""
    if request.method in security.SAFE_METHODS:
        return
    kind = request.headers.get("content-type", "").lower()
    if not kind.startswith(("application/x-www-form-urlencoded", "multipart/form-data")):
        return
    form = await request.form()
    # The matched route's own path, so a path prefix in front of the app
    # (a proxy's root_path) can't change which limits apply.
    route = request.scope.get("route")
    path = getattr(route, "path", request.url.path)
    problem = security.form_problem(path, form.multi_items())
    if problem:
        raise HTTPException(status_code=422, detail=problem)


# No generated API pages: the pages are the interface, and Swagger's page
# loads scripts from a CDN, which the content security policy forbids.
app = FastAPI(
    title="Job Search Tool",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    dependencies=[Depends(check_form)],
)
app.mount("/static", StaticFiles(directory=FRONTEND_DIR / "static"), name="static")


@app.middleware("http")
async def revalidate_static(request: Request, call_next):
    # StaticFiles sends no Cache-Control, so browsers heuristically cache
    # style.css and serve stale styles after an edit. no-cache keeps the
    # ETag/304 flow but forces revalidation on every load.
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


def _route_path(scope) -> str | None:
    """The declared path of the route this request will reach, found the way
    the router finds it, so a path prefix in front of the app changes nothing."""
    for route in app.router.routes:
        if route.matches(scope)[0] is Match.FULL:
            return getattr(route, "path", None)
    return None


def _is_https(request: Request) -> bool:
    return request.url.scheme == "https"


def _demo_refused(request: Request, status: int, reason: str) -> Response:
    """A refusal a visitor can read: a line for HTMX's toast, a page otherwise."""
    if request.headers.get("HX-Request"):
        return PlainTextResponse(reason, status_code=status)
    return templates.TemplateResponse(
        request, "demo_notice.html", {"notice": reason}, status_code=status
    )


@app.middleware("http")
async def demo_guard(request: Request, call_next):
    """In demo mode, let a write through only to a route a sandbox can take,
    and hand a visitor the cookie for a sandbox made during the request."""
    if not demo.ENABLED:
        return await call_next(request)
    if request.method not in security.SAFE_METHODS:
        route_path = _route_path(request.scope)
        reason = demo.refusal(route_path)
        if reason is not None:
            demo.log.info("refused %s %s", request.method, route_path or "(no route)")
            response = _demo_refused(request, 403, reason)
            response.headers["Cache-Control"] = "no-store"
            return response
    demo.tidy_if_due()
    try:
        response = await call_next(request)
    except Exception:
        # The request failed outright, so its answer can't carry a cookie:
        # a sandbox made for it would be one nobody could ever reach.
        demo.reset(getattr(request.state, "new_sandbox", None))
        raise
    token = getattr(request.state, "new_sandbox", None)
    if token:
        response.set_cookie(**demo.cookie(token, _is_https(request)))
    if not request.url.path.startswith("/static/"):
        # Pages differ per visitor, so nothing between here and the browser
        # may keep one visitor's copy for the next.
        response.headers["Cache-Control"] = "no-store"
    return response


# Added last, so it runs first: nothing reaches the app or the demo guard
# unchecked, and every response leaves with the security headers.
app.add_middleware(security.Guard)


@app.exception_handler(OverflowError)
async def number_out_of_range(request: Request, exc: OverflowError):
    """An id too big for SQLite is a bad address, not a server fault."""
    return PlainTextResponse("Number out of range.", status_code=400)


@app.exception_handler(demo.Refused)
async def demo_refused(request: Request, exc: demo.Refused):
    return _demo_refused(request, exc.status, exc.reason)


@app.exception_handler(sqlite3.OperationalError)
async def database_error(request: Request, exc: sqlite3.OperationalError):
    """A demo sandbox at its size cap says so; anything else is a fault."""
    if demo.ENABLED and demo.is_full(exc):
        return _demo_refused(request, 403, demo.FULL)
    raise exc


@app.exception_handler(Exception)
async def server_error(request: Request, exc: Exception):
    """An unexpected failure. This response is sent from outside Guard, so
    it carries the headers itself; the error is still logged by the server."""
    return PlainTextResponse(
        "Internal Server Error", status_code=500, headers=security.REFUSAL_HEADERS
    )

templates = Jinja2Templates(directory=FRONTEND_DIR)
templates.env.globals["demo"] = demo
templates.env.filters["http_url"] = security.clean_url


def width_class(percent: float | None) -> str:
    """'w-37' for 37.2: bar widths as classes, because the content security
    policy allows no inline styles. style.css defines w-0 to w-100."""
    return f"w-{min(100, max(0, round(percent or 0)))}"


templates.env.filters["width_class"] = width_class

CONVERSATIONS_DIR = demo.CONVERSATIONS_DIR if demo.ENABLED else db.CONVERSATIONS_DIR
_CONVERSATION_PATH = re.compile(r"data/conversations/([\w./-]+?\.md)")
# Runs on escaped text, so stop at an entity like &#39;. A bare domain needs a
# path, which keeps words such as Node.js out.
_MESSAGE_LINK = re.compile(
    r"(?P<url>(?:https?://|\b[\w-]+\.(?:com|io|ai|org|net)/)(?:(?!&#)[^\s<])*)"
    r"|(?P<email>[\w.+-]+@[\w-]+(?:\.[\w-]+)+)"
)


def link_conversations(text: str) -> Markup:
    """Notes, escaped, with saved conversation paths turned into links."""
    return Markup(  # nosec B704: the text is escaped first; only matched paths are wrapped
        _CONVERSATION_PATH.sub(
            lambda m: f'<a href="/conversations/{m[1]}">{m[0]}</a>',
            str(escape(text)),
        )
    )


def _message_link(match: re.Match) -> str:
    """One URL or email as a link, leaving sentence punctuation outside it."""
    if match["email"]:
        return f'<a href="mailto:{match["email"]}">{match["email"]}</a>'
    url = match["url"].rstrip(".,;:!?)]")
    href = url if url.startswith(("http://", "https://")) else f"https://{url}"
    tail = match["url"][len(url):]
    return f'<a href="{href}" target="_blank" rel="noopener">{url}</a>{tail}'


def render_conversation(text: str) -> Markup:
    """A saved conversation, escaped, with links, headings and speakers styled."""
    html = _MESSAGE_LINK.sub(_message_link, str(escape(text)))
    html = re.sub(r"^# (.+)$", r"<h1>\1</h1>", html, flags=re.M)
    html = re.sub(r"^## (.+)$", r"<h2>\1</h2>", html, flags=re.M)
    html = re.sub(r"^\*\*(.+?)\*\*", r"<strong>\1</strong>", html, flags=re.M)
    return Markup(html)  # nosec B704: escaped above; tags are added around matches only


templates.env.filters["link_conversations"] = link_conversations


def get_db(request: Request):
    if demo.ENABLED:
        # The shared seed, read-only, until this visitor changes something;
        # from then on their own sandbox. Never the real database.
        route = request.scope.get("route")
        conn, made = demo.connection_for(
            request.method,
            getattr(route, "path", None),
            request.cookies.get(demo.cookie_name(_is_https(request))),
            request.client.host if request.client else None,
        )
        if made:
            request.state.new_sandbox = made  # demo_guard sets the cookie
    else:
        conn = db.get_connection(check_same_thread=False)
    try:
        yield conn
    finally:
        conn.close()


def _outreach_cfg() -> dict:
    return load_profile(PROFILE_PATH).get("outreach") or {}


def _years_cfg() -> dict:
    """The scorer's level bands, so the referral watcher agrees with the feed."""
    return load_profile(PROFILE_PATH)["scoring"]["seniority"]["years_to_level"]


def _today() -> str:
    return date.today().isoformat()


def _attach_contact_badges(conn, rows: list[dict]) -> list[dict]:
    """Label job dicts that have contacts, looking up each company only once."""
    contacts = db.fetch_contacts(conn)
    if not contacts:
        return []
    cfg = _outreach_cfg()
    badges = outreach.company_badges(contacts, cfg)
    by_company: dict[str, str | None] = {}
    for row in rows:
        name = row["company"]
        if name not in by_company:
            by_company[name] = badges.get(outreach.company_key(name, cfg))
        row["contact_badge"] = by_company[name]
    return contacts


def _matches(
    conn,
    q: str | None = None,
    after: tuple[float, int] | None = None,
    view: str = VIEW_DECIDE,
) -> list[dict]:
    """One page of the feed, with its badges."""
    jobs = [
        dict(row) for row in db.fetch_matches(
            conn, q, limit=FEED_PAGE, after=after, undecided=view != VIEW_ALL
        )
    ]
    _attach_twins(conn, jobs)  # reads the description, so before it goes
    for job in jobs:
        job.pop("description")  # the report loads it on click
        breakdown = json.loads(job.pop("score_breakdown") or "null")
        job["strip"] = score_strip(breakdown)
    _attach_contact_badges(conn, jobs)
    return jobs


def _attach_twins(conn, jobs: list[dict]) -> None:
    """Flag untracked postings that repeat a tracked application: a
    repost of a role already applied to, or a board's copy of a job
    added by hand. A flag only: the row keeps its score and its place."""
    apps = index = None
    cfg = _outreach_cfg()
    for job in jobs:
        job["twin"] = None
        if job["tracked"]:
            continue  # its own lane pill already says where it stands
        if apps is None:
            apps = [dict(r) for r in db.fetch_application_roles(conn)]
            index = recommend.twin_index(apps, cfg)
        twin = recommend.tracked_twin(job, apps, cfg, index)
        if twin:
            what = "Same role" if twin["kind"] == "role" else "Same posting"
            when = f" {short_date(twin['since'])}" if twin["lane"] == "applied" and twin["since"] else ""
            job["twin"] = {
                "label": f"{what}: {twin['lane']}{when}",
                "reason": twin["reason"][0].upper() + twin["reason"][1:],
            }


# Score-strip buckets; anything negative counts as penalty whatever its category.
_STRIP_BUCKETS = {"title": "title", "required": "required", "preferred": "preferred"}


def score_strip(breakdown: dict | None) -> dict | None:
    """Points by bucket for a feed row's strip, with widths on one fixed ramp.

    The ramp is 100 points to the full track so strip length means the same
    on every row. Multipliers aren't drawn; the report lists them. Breakdowns
    from before categories existed have nothing to bucket and return None.
    """
    components = (breakdown or {}).get("components") or []
    if not components or "category" not in components[0]:
        return None
    points = {"title": 0.0, "required": 0.0, "preferred": 0.0, "penalty": 0.0}
    for component in components:
        value = component["points"]
        if value < 0:
            points["penalty"] -= value
        elif component["category"] in _STRIP_BUCKETS:
            points[_STRIP_BUCKETS[component["category"]]] += value
    scale = 100 / max(100, sum(points.values()))
    return {**points, "widths": {k: round(v * scale, 1) for k, v in points.items()}}


def next_sweep_label(now: datetime) -> str:
    """Time of the next launchd sweep (see launchd/ plist), for the feed header."""
    minutes = now.hour * 60 + now.minute
    return next((label for at, label in SWEEP_TIMES if at > minutes), SWEEP_TIMES[0][1])


def _feed_context(
    conn, q: str = "", summary: str | None = None, view: str = VIEW_DECIDE
) -> dict:
    """First page of the feed plus what its header and paging need."""
    return {
        "jobs": _matches(conn, q, view=view),
        "total": db.count_matches(conn, q),
        "to_decide": db.count_matches(conn, q, undecided=True),
        "view": view,
        "page_size": FEED_PAGE,
        "q": q,
        "summary": summary,
    }


def _recommended(conn, run_id: int | None = None, flash: dict | None = None) -> dict:
    """The recommendation block: one sweep run's list, the latest by default."""
    rec = recommend_run.listing(conn, run_id)
    if rec is not None:
        rec["when"] = _utc(rec["run"]["finished_at"]).astimezone().strftime("%a %b %-d, %-I:%M %p")
        rec["open"] = [r for r in rec["recommended"] if r["status"] == "open"]
        for run in rec["runs"]:
            run["when"] = _utc(run["finished_at"]).astimezone().strftime("%b %-d, %-I:%M %p")
    return {"rec": rec, "rec_flash": flash}


def _sweep_context(conn) -> dict:
    return {
        **_recommended(conn),
        "last_sweep": _last_sweep(conn),
        "last_run": _last_run(conn),
        "next_sweep": next_sweep_label(datetime.now()),
    }


def _rescore_summary(summary: dict) -> str:
    return (
        f"Rescored {summary['total']} jobs: {summary['passed']} passed gates, "
        f"{summary['rejected']} rejected."
    )


def short_date(value: str | None) -> str:
    """'2026-11-04...' as 'Nov 4', with the year if it isn't this one; else unchanged."""
    if not value:
        return ""
    try:
        day = date.fromisoformat(value[:10])
    except ValueError:
        return value
    if day.year != date.today().year:
        return f"{day:%b} {day.day}, {day.year}"
    return f"{day:%b} {day.day}"


templates.env.filters["short_date"] = short_date

# How a second opinion's verdict reads on a pill (db.FIT_VERDICTS).
_FIT_LABELS = {"apply": "Apply", "caveats": "Apply with caveats", "skip": "Skip"}
templates.env.filters["fit_label"] = lambda verdict: _FIT_LABELS.get(verdict, verdict)


def _utc(stamp: str) -> datetime:
    return datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def _ago(stamp: str) -> str:
    """Rough age of a stored UTC timestamp."""
    minutes = max(0, int((datetime.now(timezone.utc) - _utc(stamp)).total_seconds() // 60))
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 48 * 60:
        return f"{minutes // 60}h ago"
    return f"{minutes // (24 * 60)} days ago"


def _last_sweep(conn) -> dict | None:
    """Local time + rough age of the last sweep, for the feed header."""
    stamp = db.last_sweep_time(conn)
    if not stamp:
        return None
    swept = _utc(stamp)
    return {"local": swept.astimezone().strftime("%a %-I:%M %p"), "ago": _ago(stamp)}


def _last_run(conn) -> dict | None:
    """Most recent recorded sweep run, errors JSON parsed, for the feed header."""
    row = db.last_sweep_run(conn)
    if row is None:
        return None
    run = dict(row)
    run["errors"] = json.loads(run["errors"]) if run["errors"] else []
    return run


@app.get("/", response_class=HTMLResponse)
def matches_feed(
    request: Request, q: str = "", view: str = VIEW_DECIDE, conn=Depends(get_db)
):
    return templates.TemplateResponse(
        request,
        "index.html",
        {**_feed_context(conn, q, view=view), **_sweep_context(conn), "full_page": True},
    )


@app.get("/feed", response_class=HTMLResponse)
def feed_partial(
    request: Request, q: str = "", view: str = VIEW_DECIDE, conn=Depends(get_db)
):
    """HTMX partial for the search box (and anything else refreshing the feed)."""
    return templates.TemplateResponse(
        request, "_feed.html", _feed_context(conn, q, view=view)
    )


@app.get("/feed/more", response_class=HTMLResponse)
def feed_more(
    request: Request,
    after_score: float,
    after_id: int,
    q: str = "",
    view: str = VIEW_DECIDE,
    conn=Depends(get_db),
):
    """The next page of rows, fetched when the end of the list scrolls into view."""
    return templates.TemplateResponse(
        request,
        "_feed_rows.html",
        {
            "jobs": _matches(conn, q, after=(after_score, after_id), view=view),
            "page_size": FEED_PAGE,
            "q": q,
            "view": view,
        },
    )


@app.get("/jobs/{job_id}/detail", response_class=HTMLResponse)
def job_detail(job_id: int, request: Request, conn=Depends(get_db)):
    """The report beside the feed: full reasons and description for one job."""
    row = db.fetch_job_detail(conn, job_id)
    # A gate-rejected job has no score and never appears in the feed, so it
    # has no report either; a hand-typed id gets a 404, not a template error.
    if row is None or row["score"] is None:
        raise HTTPException(status_code=404, detail=f"no scored job with id {job_id}")
    job = dict(row)
    job["breakdown"] = json.loads(job["score_breakdown"]) if job["score_breakdown"] else None
    _attach_twins(conn, [job])
    _attach_contact_badges(conn, [job])
    return templates.TemplateResponse(request, "_job_panel.html", {"job": job})


@app.post("/jobs/{job_id}/dismiss")
def dismiss(job_id: int, conn=Depends(get_db)) -> Response:
    if not db.dismiss_job(conn, job_id):
        raise HTTPException(status_code=404, detail=f"no job with id {job_id}")
    # Empty 200: the card's hx-swap="delete" removes it from the feed. The header
    # refreshes the Contacts page when the dismiss came from its Due today list.
    return Response(status_code=200, headers=_CONTACTS_CHANGED)


@app.get("/dismissed", response_class=HTMLResponse)
def dismissed(request: Request, conn=Depends(get_db)):
    return templates.TemplateResponse(
        request,
        "dismissed.html",
        {"jobs": [dict(row) for row in db.fetch_dismissed(conn, DISMISSED_ROWS)]},
    )


@app.post("/jobs/{job_id}/restore")
def restore(job_id: int, conn=Depends(get_db)) -> Response:
    if not db.restore_job(conn, job_id):
        raise HTTPException(status_code=404, detail=f"no job with id {job_id}")
    # Empty 200: the row's hx-swap="delete" removes it from the list.
    return Response(status_code=200)


@app.post("/rescore", response_class=HTMLResponse)
def rescore(
    request: Request,
    q: str = Form(""),  # the active search and view, kept across the redraw
    view: str = Form(VIEW_DECIDE),
    conn=Depends(get_db),
):
    # A plain def, so the work runs on a worker thread and other requests
    # are still answered while it does.
    with demo.rescore_turn(conn):
        summary = rescore_all(
            conn, load_profile(PROFILE_PATH), now=datetime.now(timezone.utc)
        )
    return templates.TemplateResponse(
        request,
        "_feed.html",
        _feed_context(conn, q, _rescore_summary(summary), view),
    )


@app.post("/sweep", response_class=HTMLResponse)
async def sweep_now(request: Request, conn=Depends(get_db)):
    """The UI sweep button: fetch all boards, rescore, refresh the feed.

    Synchronous on purpose — a watchlist sweep takes a few dozen seconds
    (1s delay per company) and this is a single-user local tool; HTMX
    keeps the button disabled and shows an indicator meanwhile.
    """
    summary = sweep_and_rescore(conn, load_profile(PROFILE_PATH))
    swept = summary["sweep"]
    message = (
        f"Swept {swept['companies']} companies: "
        f"{swept['seen']} jobs ({swept['new']} new)"
    )
    if swept["errors"]:
        message += f", {len(swept['errors'])} error{'s' if len(swept['errors']) != 1 else ''}"
    message += ". " + _rescore_summary(summary["rescore"])
    form = await request.form()  # keep the active search and view
    q, view = str(form.get("q", "")), str(form.get("view", VIEW_DECIDE))
    return templates.TemplateResponse(
        request,
        "_sweep_result.html",
        {**_feed_context(conn, q, message, view),
         **_sweep_context(conn)},
    )


# --- recommendations ---------------------------------------------------------


def _stage_args() -> dict:
    """Where staging writes and whether it may ask a board. The demo has
    no Applications folder and never reaches a real board, so there a
    staged job is tracked and nothing else."""
    if demo.ENABLED:
        return {"root": None, "fetch": None}
    return {"root": apply_run.applications_dir(load_profile(PROFILE_PATH))}


def _recommended_response(request, conn, *, run=None, flash=None, staged=(), dismissed=None):
    events = {}
    if staged:
        events["jobStaged"] = list(staged)
    if dismissed is not None:
        events["jobDismissed"] = dismissed
    return templates.TemplateResponse(
        request, "_recommended.html", _recommended(conn, run, flash),
        headers={"HX-Trigger": json.dumps(events)} if events else None,
    )


@app.get("/recommended", response_class=HTMLResponse)
def recommended_block(request: Request, run: int | None = None, conn=Depends(get_db)):
    """The block for one sweep run (an earlier run's list is history)."""
    return _recommended_response(request, conn, run=run)


@app.post("/recommended/stage-all", response_class=HTMLResponse)
def recommended_stage_all(request: Request, conn=Depends(get_db)):
    """Stage every open job on the latest list; refusals are listed, not fatal."""
    result = recommend_run.stage_all(conn, load_profile(PROFILE_PATH), **_stage_args())
    count = len(result["staged"])
    flash = {
        "message": f"Staged {count} job{'s' if count != 1 else ''} into Considering.",
        "refused": list(result["refused"].values()),
    }
    return _recommended_response(request, conn, flash=flash, staged=result["staged"])


@app.post("/recommended/{job_id}/stage", response_class=HTMLResponse)
def recommended_stage(
    job_id: int, request: Request, run: int | None = None, conn=Depends(get_db)
):
    """Track one job into Considering and create its role folder."""
    try:
        recommend_run.stage(conn, load_profile(PROFILE_PATH), job_id, **_stage_args())
    except recommend_run.Refused as err:
        return PlainTextResponse(err.reason, status_code=409)
    return _recommended_response(request, conn, run=run, staged=[job_id])


@app.post("/recommended/{job_id}/dismiss", response_class=HTMLResponse)
def recommended_dismiss(
    job_id: int, request: Request, run: int | None = None, conn=Depends(get_db)
):
    """The normal job dismiss (restorable on /dismissed), from the list."""
    if not db.dismiss_job(conn, job_id):
        raise HTTPException(status_code=404, detail=f"no job with id {job_id}")
    return _recommended_response(request, conn, run=run, dismissed=job_id)


_LEADS_CHANGED = {"HX-Trigger": "leadsChanged"}
DECIDED_LEADS = 30


def _lead_view(row) -> dict:
    """A lead for the page: links checked again on the way out."""
    lead = dict(row)
    lead["site_url"] = security.clean_url(lead["url"]) if lead["url"] else None
    lead["employer_link"] = (
        security.clean_url(lead["employer_url"]) if lead["employer_url"] else None)
    lead["best_url"] = lead["employer_link"] or lead["site_url"]
    return lead


def _leads_context(conn) -> dict:
    search = external_leads.last_search(conn)
    if search and search.get("when"):
        search = {"sites": [], "skipped": [], "seen": None, "added": 0, **search,
                  "ago": _ago(search["when"])}
    else:
        search = None
    decided = [
        _lead_view(row)
        for status in ("tracked", "dismissed")
        for row in db.fetch_external_leads(conn, status, DECIDED_LEADS)
    ]
    decided.sort(key=lambda lead: (lead["found_on"], lead["id"]), reverse=True)
    return {
        "leads": [_lead_view(row) for row in db.fetch_external_leads(conn)],
        "decided": decided[:DECIDED_LEADS],
        "search": search,
    }


@app.get("/leads", response_class=HTMLResponse)
def leads_page(request: Request, conn=Depends(get_db)):
    return templates.TemplateResponse(request, "leads.html", _leads_context(conn))


@app.get("/leads/count", response_class=HTMLResponse)
def leads_count(conn=Depends(get_db)):
    """Nav badge. Empty when nothing is waiting, so CSS can hide it."""
    total = db.count_external_leads(conn)
    return HTMLResponse(str(total) if total else "")


def _leads_body(request: Request, conn) -> Response:
    """The redrawn list after a decision; the header refreshes the nav count."""
    return templates.TemplateResponse(
        request, "_leads_body.html", _leads_context(conn), headers=_LEADS_CHANGED)


@app.post("/leads/{lead_id}/track", response_class=HTMLResponse)
def lead_track(lead_id: int, request: Request, conn=Depends(get_db)) -> Response:
    job_id = external_leads.track(conn, lead_id, load_profile(PROFILE_PATH)["scoring"])
    if job_id is None:
        return PlainTextResponse("That lead is already decided or doesn't exist.", status_code=409)
    return _leads_body(request, conn)


@app.post("/leads/{lead_id}/dismiss", response_class=HTMLResponse)
def lead_dismiss(lead_id: int, request: Request, conn=Depends(get_db)) -> Response:
    if not external_leads.dismiss(conn, lead_id):
        return PlainTextResponse("That lead is already decided or doesn't exist.", status_code=409)
    return _leads_body(request, conn)


def _app_dict(row) -> dict:
    """Application row -> template dict with the breakdown JSON parsed."""
    app_row = dict(row)
    app_row["breakdown"] = (
        json.loads(app_row["score_breakdown"]) if app_row["score_breakdown"] else None
    )
    return app_row


def _sender(item: dict) -> str:
    """'Name <address>', or whichever of the two the row has."""
    name, addr = item.get("from_name"), item.get("from_addr")
    if name and addr:
        return f"{name} <{addr}>"
    return name or addr or "?"


def _ignored_mail(conn) -> dict:
    """Template context for the tracker's Ignored mail list."""
    rows = []
    for row in db.fetch_ignored_emails(conn):
        item = dict(row)
        item["gmail_url"] = email_sync.gmail_link(item["message_id"])
        item["sender"] = _sender(item)
        rows.append(item)
    return {"ignored": rows, "ignored_count": db.count_ignored_emails(conn)}


def _attach_suggestions(conn, apps: list[dict]) -> None:
    """Give each app dict its email activity: `suggestions` (pending,
    actionable box on the card) and `email_replies` (accepted history,
    shown read-only in the details section and modal)."""
    pending: dict[int, list[dict]] = {}
    replies: dict[int, list[dict]] = {}
    for row in db.fetch_email_activity(conn):
        bucket = pending if row["status"] == "pending" else replies
        item = dict(row)
        item["gmail_url"] = email_sync.gmail_link(item["message_id"])
        item["kind_label"] = email_sync.kind_label(item["kind"], item["suggested_lane"])
        item["sender"] = _sender(item)
        bucket.setdefault(item["application_id"], []).append(item)
    for app_row in apps:
        app_row["suggestions"] = pending.get(app_row["id"], [])
        app_row["email_replies"] = replies.get(app_row["id"], [])


def _lanes(conn) -> list[dict]:
    by_lane: dict[str, list[dict]] = {lane: [] for lane in db.LANES}
    all_apps = []
    for row in db.fetch_applications(conn):
        app_row = _app_dict(row)
        by_lane[row["lane"]].append(app_row)
        all_apps.append(app_row)
    _attach_suggestions(conn, all_apps)
    contacts = _attach_contact_badges(conn, all_apps)
    linked = outreach.linked_badges(contacts, db.fetch_contact_links(conn))
    for app_row in all_apps:
        app_row["contact_badge"] = outreach.stronger_badge(
            linked.get(app_row["id"]), app_row.get("contact_badge")
        )
    return [{"name": lane, "apps": apps} for lane, apps in by_lane.items()]


def _tracker_context(conn) -> dict:
    lanes = _lanes(conn)
    synced = db.get_state(conn, "last_email_sync")
    return {
        "lanes": lanes,
        "all_lanes": db.LANES,
        "pending_replies": sum(len(a["suggestions"] or []) for lane in lanes for a in lane["apps"]),
        "last_email_sync": _ago(synced) if synced else None,
    }


@app.get("/tracker", response_class=HTMLResponse)
def tracker(request: Request, conn=Depends(get_db)):
    return templates.TemplateResponse(
        request, "tracker.html",
        {**_tracker_context(conn), **_ignored_mail(conn)},
    )


@app.get("/applications/{app_id}/modal", response_class=HTMLResponse)
def application_modal(app_id: int, request: Request, conn=Depends(get_db)):
    """Full-detail modal for a tracker card: JD, breakdown, details, status."""
    row = db.get_application(conn, app_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"no application with id {app_id}")
    app_row = _app_dict(row)
    _attach_suggestions(conn, [app_row])
    return templates.TemplateResponse(
        request, "_app_modal.html", {"a": app_row, "all_lanes": db.LANES}
    )


@app.post("/jobs/lookup", response_class=HTMLResponse)
def lookup_job(request: Request, url: str = Form(""), conn=Depends(get_db)):
    """Fetch a pasted ATS posting URL and prefill the add-job form.

    If the posting is already in the database (watched company), offer to
    track the existing job instead of creating a duplicate manual copy.

    A POST although it saves nothing: it makes the app fetch from a job
    board, and a GET could be set off by a link on any other site.
    """
    def form(**ctx):
        return templates.TemplateResponse(request, "_add_job_form.html", ctx)

    parsed = lookup.parse_job_url(url.strip())
    if parsed is None:
        return form(
            lookup_error="Couldn't recognize that URL — only Greenhouse, Lever and "
            "Ashby job links can be fetched (JSON APIs only, no page scraping). "
            "Fill the form in manually."
        )
    ats_type, slug, external_id = parsed
    existing = db.find_job_by_source(conn, ats_type, slug, external_id)
    if existing is not None:
        return form(existing=dict(existing))
    scraper_cfg = load_profile(PROFILE_PATH)["scraper"]
    try:
        posting = lookup.fetch_posting(
            ats_type,
            slug,
            external_id,
            user_agent=scraper_cfg["user_agent"],
            timeout=scraper_cfg["timeout_seconds"],
        )
    except scraper_common.FetchError as exc:
        return form(lookup_error=f"Fetch failed: {exc}")
    if posting is None:
        return form(lookup_error="That board no longer lists this posting.")
    company = db.company_display_name(conn, ats_type, slug) or slug.replace("-", " ").title()
    return form(
        v={
            "company": company,
            "title": posting["title"],
            "url": posting["url"] or url.strip(),
            "location": posting["location"] or "",
            "description": posting["description"] or "",
        },
        lookup_note=f"Fetched from {ats_type} — review, then add.",
    )


@app.post("/jobs/manual")
def add_manual_job(
    company: str = Form(...),
    title: str = Form(...),
    url: str = Form(""),
    location: str = Form(""),
    description: str = Form(""),
    conn=Depends(get_db),
):
    company, title = company.strip(), title.strip()
    if not company or not title:
        raise HTTPException(status_code=422, detail="company and title are required")
    url = url.strip()
    if url:
        url = security.clean_url(url)
        if url is None:
            raise HTTPException(status_code=422, detail="url must be a web address")
    description = description.strip() or None
    # Scored like any match (no gates — a hand-added job is wanted by
    # definition); rescores keep it fresh after profile edits.
    result = score_job(
        {"title": title, "description": description}, load_profile(PROFILE_PATH)["scoring"]
    )
    db.create_manual_job(
        conn,
        company=company,
        title=title,
        url=url or None,
        location=location.strip() or None,
        description=description,
        score=result.score,
        score_breakdown=json.dumps(result.breakdown()),
    )
    # Plain form POST: land on the board with the new card in considering.
    return RedirectResponse("/tracker", status_code=303)


@app.post("/jobs/{job_id}/track", response_class=HTMLResponse)
def track(job_id: int, conn=Depends(get_db)):
    try:
        db.create_application(conn, job_id)  # None (already tracked) is fine
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=404, detail=f"no job with id {job_id}")
    # A tracked job always gets a fit score, even if gate-rejected (gates
    # decide feed entry, not whether a job you chose deserves a number).
    # Reached via the URL-lookup flow; feed cards are always scored already.
    row = conn.execute(
        """SELECT j.score, j.title, j.description, c.ats_type, c.slug
           FROM jobs j JOIN companies c ON c.id = j.company_id WHERE j.id = ?""",
        (job_id,),
    ).fetchone()
    if row["score"] is None:
        profile = load_profile(PROFILE_PATH)
        weight = next(
            (e.get("weight") for e in profile["companies"]
             if e["ats"] == row["ats_type"] and e["slug"] == row["slug"]),
            None,
        )
        job_dict = {"title": row["title"], "description": row["description"],
                    "company_weight": weight}
        result = score_job(job_dict, profile["scoring"])
        conn.execute(
            "UPDATE jobs SET score = ?, score_breakdown = ? WHERE id = ?",
            (result.score, json.dumps(result.breakdown()), job_id),
        )
        conn.commit()
    # Swaps in for the card's Track button (hx-swap="outerHTML"). New
    # applications always start in the considering lane.
    # The trigger lets the report refresh if it's showing this job.
    return HTMLResponse(
        '<a class="tracked considering" href="/tracker">considering</a>',
        headers={"HX-Trigger": json.dumps({"jobTracked": job_id})},
    )


@app.post("/applications/{app_id}/lane", response_class=HTMLResponse)
def move_lane(
    app_id: int, request: Request, lane: str = Form(...), conn=Depends(get_db)
):
    if lane not in db.LANES:
        raise HTTPException(status_code=422, detail=f"unknown lane {lane!r}")
    if not db.set_application_lane(conn, app_id, lane):
        raise HTTPException(status_code=404, detail=f"no application with id {app_id}")
    return templates.TemplateResponse(
        request, "_board.html", {"lanes": _lanes(conn), "all_lanes": db.LANES}
    )


@app.post("/applications/{app_id}/untrack", response_class=HTMLResponse)
def untrack(app_id: int, request: Request, conn=Depends(get_db)):
    try:
        found = db.untrack_application(conn, app_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if not found:
        raise HTTPException(status_code=404, detail=f"no application with id {app_id}")
    return templates.TemplateResponse(
        request, "_board.html", {"lanes": _lanes(conn), "all_lanes": db.LANES}
    )


@app.post("/applications/{app_id}", response_class=HTMLResponse)
async def save_application(app_id: int, request: Request, conn=Depends(get_db)):
    form = await request.form()
    fields = {
        key: str(form.get(key, "")).strip() or None
        for key in ("notes", "resume_version", "next_action", "next_action_due", "applied_at")
    }
    for key in ("next_action_due", "applied_at"):
        if fields[key] is not None:
            try:
                date.fromisoformat(fields[key])
            except ValueError:
                raise HTTPException(status_code=422, detail=f"{key} must be a date")
    if not db.update_application_details(conn, app_id, **fields):
        raise HTTPException(status_code=404, detail=f"no application with id {app_id}")
    app_row = _app_dict(db.get_application(conn, app_id))
    _attach_suggestions(conn, [app_row])
    return templates.TemplateResponse(
        request,
        "_app_saved.html",
        {"a": app_row, "all_lanes": db.LANES, "saved": True, "lanes": _lanes(conn)},
    )


@app.post("/email/sync", response_class=HTMLResponse)
def email_sync_now(request: Request, conn=Depends(get_db)):
    """The tracker's Sync email button. Synchronous like /sweep; on
    success the response also refreshes the board out-of-band so new
    suggestions appear on their cards."""
    profile = load_profile(PROFILE_PATH)
    cfg = profile.get("email")
    secrets = email_sync.load_secrets()
    if not cfg or not cfg.get("enabled") or secrets is None:
        return templates.TemplateResponse(
            request,
            "_email_sync_status.html",
            {"error": "Email sync isn't configured — copy "
                      "config/secrets.yaml.example to config/secrets.yaml and "
                      "fill in your Gmail address and app password.",
             "lanes": None},
        )
    try:
        summary = email_sync.sync(conn, profile, secrets=secrets)
    except Exception as exc:  # IMAP/auth errors belong in the UI, not a 500
        return templates.TemplateResponse(
            request,
            "_email_sync_status.html",
            {"error": f"Email sync failed: {exc}", "lanes": None},
        )
    return templates.TemplateResponse(
        request,
        "_email_sync_status.html",
        {"message": email_sync.format_summary(summary), "error": None,
         "lanes": _lanes(conn), "all_lanes": db.LANES, **_ignored_mail(conn)},
    )


@app.post("/email/suggestions/{sid}/accept", response_class=HTMLResponse)
def accept_suggestion(sid: int, request: Request, conn=Depends(get_db)):
    """Apply a suggestion and keep it as reply history.

    With a suggested lane this moves the application (normal event
    logging); a lane-less "reply received" is simply kept — accepted
    rows render in the card's details section and the modal."""
    row = db.get_email_suggestion(conn, sid)
    if row is None or row["status"] != "pending":
        raise HTTPException(status_code=404, detail=f"no pending suggestion {sid}")
    if row["suggested_lane"] is not None:
        db.set_application_lane(conn, row["application_id"], row["suggested_lane"])
    db.set_suggestion_status(conn, sid, "accepted")
    return templates.TemplateResponse(
        request, "_board.html", {"lanes": _lanes(conn), "all_lanes": db.LANES}
    )


@app.post("/email/suggestions/{sid}/dismiss", response_class=HTMLResponse)
def dismiss_suggestion(sid: int, request: Request, conn=Depends(get_db)):
    row = db.get_email_suggestion(conn, sid)
    if row is None or row["status"] != "pending":
        raise HTTPException(status_code=404, detail=f"no pending suggestion {sid}")
    db.set_suggestion_status(conn, sid, "dismissed")
    return templates.TemplateResponse(
        request, "_board.html", {"lanes": _lanes(conn), "all_lanes": db.LANES}
    )


# Edit-form fields, compared against the contact so only real changes are saved.
_CONTACT_FORM_FIELDS = (
    "status", "priority", "name", "company", "email", "linkedin_url",
    "kind_detail", "ask", "next_step", "date_contacted", "last_reply",
    "verify_flag", "location",
)
_CONTACTS_CHANGED = {"HX-Trigger": "contactsChanged"}


def _check_link(value: str | None) -> None:
    """Refuse a profile link that isn't a web address; it's shown as a link."""
    if value and value.strip() and security.clean_url(value) is None:
        raise ValueError("LinkedIn URL must be a web address (http or https)")


def _contact_view(row, cfg: dict, open_companies: set[str] | None = None) -> dict:
    return {**dict(row), **outreach.contact_summary(row, _today(), cfg, open_companies)}


def _open_companies(conn, cfg: dict) -> set[str]:
    """Company keys with an application still in play, for follow-up wording."""
    return outreach.open_company_keys(db.fetch_open_application_companies(conn), cfg)


def _contacts_context(conn, cfg: dict, params: dict) -> dict:
    """Everything the page body shows, for one set of filters."""
    rows = db.fetch_contacts(conn)
    today = _today()
    open_companies = _open_companies(conn, cfg)
    skipped_tab = params.get("tab") == "skipped"
    if skipped_tab:
        shown = outreach.filter_contacts(
            rows, cfg, status="Skip", track=params.get("track") or None,
            search=params.get("q") or None, location=params.get("location") or None,
        )
    else:
        shown = outreach.visible_contacts(
            rows, cfg,
            track=params.get("track") or None,
            status=params.get("status") or None,
            priority=params.get("priority") or None,
            search=params.get("q") or None,
            show_c=bool(params.get("show_c")),
            location=params.get("location") or None,
        )
    views = {c["id"]: _contact_view(c, cfg, open_companies) for c in rows}
    return {
        "tab": "skipped" if skipped_tab else "active",
        "params": params,
        "locations": outreach.contact_locations(rows),
        "groups": [
            (track, [views[c["id"]] for c in group])
            for track, group in outreach.group_by_track(shown)
        ],
        "shown_count": len(shown),
        "active_count": sum(1 for c in rows if c["status"] != "Skip"),
        "skipped_count": sum(1 for c in rows if c["status"] == "Skip"),
        "due": [views[c["id"]]
                for c, _ in outreach.follow_ups_due(rows, today, cfg, open_companies)],
        "watch": referral_watch.find_matches(conn, cfg, _years_cfg()),
        "week": outreach.weekly_summary(rows, db.fetch_interactions(conn), today, cfg),
    }


def _contact_sync_stamp(conn) -> dict | None:
    """The contact mail sync's last run, for the Contacts header: when,
    what it did or why it failed, and when it last worked."""
    record = contact_sync.last_result(conn)
    if record is None:
        return None
    return {
        "ok": record["ok"],
        "ago": _ago(record["at"]),
        "line": contact_sync.result_line(record),
        "last_ok": _ago(record["ok_at"]) if not record["ok"] and record.get("ok_at") else None,
    }


@app.get("/contacts", response_class=HTMLResponse)
def contacts_page(request: Request, conn=Depends(get_db)):
    params = dict(request.query_params)
    return templates.TemplateResponse(
        request,
        "contacts.html",
        {
            **_contacts_context(conn, _outreach_cfg(), params),
            "mail_sync": _contact_sync_stamp(conn),
            "statuses": db.CONTACT_STATUSES,
            "priorities": db.CONTACT_PRIORITIES,
            "tracks": outreach.TRACK_ORDER,
            "today": _today(),
        },
    )


@app.get("/contacts/body", response_class=HTMLResponse)
def contacts_body(request: Request, conn=Depends(get_db)):
    """HTMX partial: filters changed, or a contact was edited."""
    params = dict(request.query_params)
    return templates.TemplateResponse(
        request, "_contacts_body.html", _contacts_context(conn, _outreach_cfg(), params)
    )


@app.get("/contacts/due-count", response_class=HTMLResponse)
def contacts_due_count(conn=Depends(get_db)):
    """Nav badge. Empty when nothing is due, so CSS can hide it."""
    cfg = _outreach_cfg()
    due = outreach.follow_ups_due(
        db.fetch_contacts(conn), _today(), cfg, _open_companies(conn, cfg)
    )
    total = len(due) + len(referral_watch.find_matches(conn, cfg, _years_cfg()))
    return HTMLResponse(str(total) if total else "")


def _render_contact_modal(request, conn, contact_id, cfg, *, warnings=(), error=None,
                          headers=None):
    row = db.get_contact(conn, contact_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"no contact with id {contact_id}")
    return templates.TemplateResponse(
        request,
        "_contact_modal.html",
        {
            "c": _contact_view(row, cfg, _open_companies(conn, cfg)),
            "interactions": db.fetch_interactions(conn, contact_id),
            "template": outreach.suggest_template(row, cfg),
            "double_up": outreach.double_up_warning(row["company"], cfg),
            "warnings": warnings,
            "error": error,
            "statuses": db.CONTACT_STATUSES,
            "priorities": db.CONTACT_PRIORITIES,
            "channels": db.INTERACTION_CHANNELS,
            "today": _today(),
        },
        headers=headers,
    )


def _conversation_file(name: str) -> Path | None:
    """The saved conversation with this name, found among the .md files
    that exist under CONVERSATIONS_DIR, or None.

    The requested name is only compared with those files' names. It is
    never made into a path, so no address can reach a file anywhere else.
    """
    root = CONVERSATIONS_DIR.resolve()
    try:
        for path in root.rglob("*.md"):
            if path.relative_to(root).as_posix() != name:
                continue
            # A link placed in the folder must not lead out of it either.
            if path.is_file() and path.resolve().is_relative_to(root):
                return path
    except OSError:
        return None
    return None


@app.get("/conversations/{name:path}", response_class=HTMLResponse)
def conversation_page(name: str, request: Request):
    """One saved conversation. Only .md files under CONVERSATIONS_DIR."""
    path = _conversation_file(name)
    if path is None:
        raise HTTPException(status_code=404, detail="no such conversation")
    return templates.TemplateResponse(
        request,
        "conversation.html",
        {"body": render_conversation(path.read_text(encoding="utf-8")), "title": path.stem},
    )


@app.get("/contacts/{contact_id}/modal", response_class=HTMLResponse)
def contact_modal(contact_id: int, request: Request, conn=Depends(get_db)):
    return _render_contact_modal(request, conn, contact_id, _outreach_cfg())


@app.post("/contacts/{contact_id}", response_class=HTMLResponse)
async def contact_update(contact_id: int, request: Request, conn=Depends(get_db)):
    """Save the modal's edit form. Refusals come back inline with the reason."""
    cfg = _outreach_cfg()
    row = db.get_contact(conn, contact_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"no contact with id {contact_id}")
    form = await request.form()
    changes = {}
    for field in _CONTACT_FORM_FIELDS:
        if field in form:
            value = form[field].strip() or None
            if value != row[field]:
                changes[field] = value
    if "standing_referral" in form:
        if form["standing_referral"] not in ("0", "1"):
            raise HTTPException(status_code=422, detail="standing_referral must be 0 or 1")
        wanted = int(form["standing_referral"])
        if wanted != row["standing_referral"]:
            changes["standing_referral"] = wanted
    if form.get("notes", "").strip():
        changes["notes"] = form["notes"]
    try:
        _check_link(changes.get("linkedin_url"))
        fields, warnings = outreach.plan_update(row, changes, _today(), cfg)
        if "email" in fields:
            others = [c for c in db.fetch_contacts(conn) if c["id"] != contact_id]
            duplicate = outreach.find_duplicate(fields["email"], others)
            if duplicate:
                raise ValueError(f"Email already used by contact {duplicate['id']}")
    except ValueError as exc:
        return _render_contact_modal(request, conn, contact_id, cfg, error=str(exc))
    db.update_contact(conn, contact_id, **fields)
    return _render_contact_modal(
        request, conn, contact_id, cfg, warnings=warnings, headers=_CONTACTS_CHANGED
    )


@app.post("/contacts/{contact_id}/interactions", response_class=HTMLResponse)
def contact_log_interaction(
    contact_id: int,
    request: Request,
    channel: str = Form(...),
    direction: str = Form(...),
    summary: str = Form(""),
    on_date: str = Form(""),
    conn=Depends(get_db),
):
    cfg = _outreach_cfg()
    row = db.get_contact(conn, contact_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"no contact with id {contact_id}")
    try:
        outreach.check_interaction(channel, direction, summary)
        day = outreach.iso_date(on_date.strip() or _today())
        # Worked out first, so a refused interaction leaves no log entry.
        fields = outreach.apply_interaction(row, direction, day, cfg)
    except ValueError as exc:
        return _render_contact_modal(request, conn, contact_id, cfg, error=str(exc))
    db.add_interaction(conn, contact_id, day, channel, direction, summary.strip())
    db.update_contact(conn, contact_id, **fields)
    return _render_contact_modal(request, conn, contact_id, cfg, headers=_CONTACTS_CHANGED)


@app.post("/contacts/{contact_id}/seen")
def contact_seen(contact_id: int, conn=Depends(get_db)):
    """Dismiss a new-message flag from Due today."""
    if not db.update_contact(conn, contact_id, new_message=None):
        raise HTTPException(status_code=404, detail=f"no contact with id {contact_id}")
    return Response(status_code=200, headers=_CONTACTS_CHANGED)


@app.post("/contacts/{contact_id}/replied")
def contact_replied(contact_id: int, conn=Depends(get_db)) -> Response:
    """Due today's "I replied": log an answer the mail sync can't see."""
    row = db.get_contact(conn, contact_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"no contact with id {contact_id}")
    cfg = _outreach_cfg()
    # The refusal's wording is chosen here, never taken from an exception.
    refusal = None
    if not outreach.awaiting_your_reply(row):
        refusal = "Nothing from them is waiting on a reply"
    else:
        refusal = outreach.block_reason(row["company"], row["email"], cfg)
    inbound = [i["channel"] for i in db.fetch_interactions(conn, contact_id)
               if i["direction"] == "in"]
    if refusal is None:
        try:
            entry, fields = outreach.plan_quick_reply(
                row, _today(), cfg, inbound[-1] if inbound else None
            )
        except ValueError:
            logging.getLogger(__name__).exception("quick reply refused for contact %s", contact_id)
            refusal = "This reply could not be logged; log it from the contact instead"
    if refusal is not None:
        return PlainTextResponse(refusal, status_code=409, headers=_CONTACTS_CHANGED)
    db.add_interaction(
        conn, contact_id, entry["date"], entry["channel"], entry["direction"], entry["summary"]
    )
    db.update_contact(conn, contact_id, **fields)
    return Response(status_code=200, headers=_CONTACTS_CHANGED)


@app.post("/contacts/{contact_id}/restore")
def contact_restore(contact_id: int, conn=Depends(get_db)) -> Response:
    row = db.get_contact(conn, contact_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"no contact with id {contact_id}")
    try:
        fields = outreach.restore_fields(row, _outreach_cfg())
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    db.update_contact(conn, contact_id, **fields)
    return Response(status_code=200, headers=_CONTACTS_CHANGED)


@app.post("/contacts/{contact_id}/remove")
def contact_remove(contact_id: int, conn=Depends(get_db)) -> Response:
    """Soft removal, so it's allowed for Skip and do-not-contact people too:
    taking someone off the list isn't contacting them."""
    if not db.remove_contact(conn, contact_id):
        raise HTTPException(status_code=404, detail=f"no contact with id {contact_id}")
    return Response(status_code=200, headers=_CONTACTS_CHANGED)


@app.post("/contacts", response_class=HTMLResponse)
def contact_add(
    request: Request,
    track: str = Form(...),
    source: str = Form("linkedin"),
    name: str = Form(""),
    company: str = Form(""),
    email: str = Form(""),
    linkedin_url: str = Form(""),
    kind_detail: str = Form(""),
    priority: str = Form(""),
    next_step: str = Form(""),
    notes: str = Form(""),
    location: str = Form(""),
    conn=Depends(get_db),
):
    cfg = _outreach_cfg()
    existing = db.fetch_contacts(conn)
    duplicate = outreach.find_duplicate(email, existing)
    if duplicate:
        return templates.TemplateResponse(
            request,
            "_contact_flash.html",
            {"error": f"Already saved: {duplicate['name'] or duplicate['company']}."},
        )
    submitted = {
        "track": track, "source": source, "name": name, "company": company,
        "email": email, "linkedin_url": linkedin_url, "kind_detail": kind_detail,
        "priority": priority, "next_step": next_step, "notes": notes,
        "location": location,
    }
    try:
        _check_link(linkedin_url)
        fields, warnings = outreach.plan_new_contact(
            {k: v.strip() or None for k, v in submitted.items()}, existing, cfg
        )
    except ValueError as exc:
        return templates.TemplateResponse(
            request, "_contact_flash.html", {"error": str(exc)}
        )
    db.insert_contact(conn, **fields)
    return templates.TemplateResponse(
        request,
        "_contact_flash.html",
        {"saved": name.strip() or company.strip(), "warnings": warnings},
        headers=_CONTACTS_CHANGED,
    )


@app.get("/analytics", response_class=HTMLResponse)
def analytics_page(request: Request, conn=Depends(get_db)):
    """Read-only aggregation over applications/events; no LLM, no writes."""
    profile = load_profile(PROFILE_PATH)
    cfg = profile["analytics"]
    scoring_cfg = profile["scoring"]
    data = analytics.build(
        [dict(row) for row in db.fetch_analytics_applications(conn)],
        [dict(row) for row in db.fetch_lane_changes(conn)],
        lanes=db.LANES,
        keywords=scoring_cfg["required_keywords"] + scoring_cfg["preferred_keywords"],
        band_edges=cfg["score_band_edges"],
        fast_hours=cfg["fast_apply_hours"],
    )
    return templates.TemplateResponse(request, "analytics.html", data)


def _schedule_cfg() -> dict:
    return load_profile(PROFILE_PATH)["schedule"]


def _parse_day(value: str | None) -> date:
    if not value:
        return date.today()
    try:
        day = date.fromisoformat(value)
    except ValueError:
        raise HTTPException(400, "day must be an ISO date")
    # The week around a day at either end of the calendar can't be computed.
    if not 2000 <= day.year <= 2100:
        raise HTTPException(400, "day is out of range")
    return day


def _schedule_context(conn, day: date) -> dict:
    """The plan for one day plus its week, against the DB's records of the week."""
    cfg = _schedule_cfg()
    now = datetime.now()
    monday, sunday = schedule.week_bounds(day)
    start, end = monday.isoformat(), sunday.isoformat()
    activity = db.fetch_schedule_activity(conn, start, end)
    logs = [dict(r) for r in db.fetch_day_logs(conn, start, end)]
    excuses = db.fetch_excused(conn, start, end)
    today = schedule.build_day(cfg, day, activity, logs, now, excuses.get(day.isoformat()))
    return {
        "today": today,
        "week": schedule.build_week(cfg, day, activity, logs, now, excuses),
        "up_next": schedule.next_block(today["blocks"]),
        "day_label": day.strftime("%A, %b %-d") + ("" if day.year == now.year else f", {day.year}"),
        "prev_day": (day - timedelta(days=1)).isoformat(),
        "next_day": (day + timedelta(days=1)).isoformat(),
        "is_today": day == now.date(),
        "clock": now.strftime("%-I:%M %p"),
    }


@app.get("/schedule", response_class=HTMLResponse)
def schedule_page(request: Request, day: str | None = None, conn=Depends(get_db)):
    return templates.TemplateResponse(
        request, "schedule.html", _schedule_context(conn, _parse_day(day))
    )


@app.get("/schedule/body", response_class=HTMLResponse)
def schedule_body(request: Request, day: str | None = None, conn=Depends(get_db)):
    return templates.TemplateResponse(
        request, "_schedule_body.html", _schedule_context(conn, _parse_day(day))
    )


def _known_block(key: str, day: date) -> None:
    if key not in schedule.block_keys(_schedule_cfg(), day):
        raise HTTPException(404, f"no block {key!r}")


@app.post("/schedule/log", response_class=HTMLResponse)
def schedule_log(
    request: Request,
    day: str = Form(...),
    key: str = Form(...),
    note: str = Form(""),
    conn=Depends(get_db),
):
    """Mark a block done by hand. Any block, auto ones included."""
    when = _parse_day(day)
    _known_block(key, when)
    db.log_block(conn, when.isoformat(), key, note.strip() or None, "ui")
    return templates.TemplateResponse(
        request, "_schedule_body.html", _schedule_context(conn, when)
    )


@app.post("/schedule/clear", response_class=HTMLResponse)
def schedule_clear(
    request: Request, day: str = Form(...), key: str = Form(...), conn=Depends(get_db)
):
    when = _parse_day(day)
    db.clear_block(conn, when.isoformat(), key)
    return templates.TemplateResponse(
        request, "_schedule_body.html", _schedule_context(conn, when)
    )


@app.post("/schedule/excuse", response_class=HTMLResponse)
def schedule_excuse(
    request: Request, day: str = Form(...), reason: str = Form(""), conn=Depends(get_db)
):
    """Take a whole day off the clock (travel, sick): shown, never scored."""
    when = _parse_day(day)
    try:
        db.excuse_day(conn, when.isoformat(), reason, "ui")
    except ValueError as err:
        raise HTTPException(422, str(err))
    return templates.TemplateResponse(
        request, "_schedule_body.html", _schedule_context(conn, when)
    )


@app.post("/schedule/unexcuse", response_class=HTMLResponse)
def schedule_unexcuse(request: Request, day: str = Form(...), conn=Depends(get_db)):
    when = _parse_day(day)
    db.clear_excuse(conn, when.isoformat())
    return templates.TemplateResponse(
        request, "_schedule_body.html", _schedule_context(conn, when)
    )


@app.get("/profile", response_class=HTMLResponse)
def profile_editor(request: Request):
    return templates.TemplateResponse(
        request, "profile.html", {"v": _editor_values(), "message": None, "error": None}
    )


@app.post("/profile", response_class=HTMLResponse)
async def profile_save(request: Request, conn=Depends(get_db)):
    form = {key: str(value) for key, value in (await request.form()).items()}
    try:
        edits = profile_io.parse_form(form)
    except ValueError as exc:
        return templates.TemplateResponse(
            request,
            "profile.html",
            {"v": _editor_values(), "message": None, "error": str(exc)},
            status_code=422,
        )
    doc = profile_io.load_round_trip(PROFILE_PATH)
    profile_io.apply_edits(doc, edits)
    profile_io.save_round_trip(doc, PROFILE_PATH)
    summary = rescore_all(
        conn, load_profile(PROFILE_PATH), now=datetime.now(timezone.utc)
    )
    return templates.TemplateResponse(
        request,
        "profile.html",
        {
            "v": _editor_values(),
            "message": f"Saved. {_rescore_summary(summary)}",
            "error": None,
        },
    )


def _editor_values() -> dict[str, object]:
    """Current profile values keyed by dotted path; lists as textarea text."""
    doc = profile_io.load_round_trip(PROFILE_PATH)
    values: dict[str, object] = {}
    for path, kind in profile_io.FIELDS.items():
        value = profile_io.get_value(doc, path)
        if kind == "list":
            values[path] = "\n".join(value)
        elif kind == "companies":
            values[path] = "\n".join(
                f"{e['name']} | {e['ats']} | {e['slug']}"
                + (f" | {e['weight']:g}" if "weight" in e else "")
                for e in value
            )
        else:
            values[path] = value
    return values


_GATE_OPENERS = tuple(f"{name}: " for name in gates.GATE_NAMES)


def _reason_for(gate_reason: str, gate: str) -> str:
    """One gate's reason out of a stored "gate: ...; gate: ..." string.

    Reasons are joined with "; ", but a location value can itself contain
    "; ", so only a fragment that opens with a gate name starts a new reason.
    """
    reasons: list[str] = []
    for fragment in gate_reason.split("; "):
        if fragment.startswith(_GATE_OPENERS) or not reasons:
            reasons.append(fragment)
        else:
            reasons[-1] += "; " + fragment
    opener = f"{gate}: "
    return next((r for r in reasons if r.startswith(opener)), gate_reason)


def _rejected_groups(conn, q: str) -> list[dict]:
    # A job failing several gates appears under each — this is a per-gate
    # audit of reasons, not a partition of jobs.
    groups = db.fetch_rejected_groups(
        conn, gates.GATE_NAMES, q or None, REJECTED_ROWS_PER_GATE
    )
    for group in groups:
        group["rows"] = [
            {**dict(row), "reason": _reason_for(row["gate_reason"] or "", group["gate"])}
            for row in group["rows"]
        ]
    return groups


@app.get("/rejected", response_class=HTMLResponse)
def rejected(request: Request, q: str = "", conn=Depends(get_db)):
    return templates.TemplateResponse(
        request, "rejected.html", {"groups": _rejected_groups(conn, q), "q": q}
    )


@app.get("/rejected/groups", response_class=HTMLResponse)
def rejected_groups_partial(request: Request, q: str = "", conn=Depends(get_db)):
    """HTMX partial for the company filter box."""
    return templates.TemplateResponse(
        request, "_rejected_groups.html", {"groups": _rejected_groups(conn, q), "q": q}
    )


@app.post(demo.RESET_PATH)
def demo_reset(request: Request):
    """Throw away the visitor's sandbox: back to the demo as it started."""
    if not demo.ENABLED:
        raise HTTPException(status_code=404)
    https = _is_https(request)
    name = demo.cookie_name(https)
    demo.reset(request.cookies.get(name))
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(name, path="/", secure=https, httponly=True, samesite="lax")
    return response


@app.get("/health")
def health(conn=Depends(get_db)) -> dict:
    if demo.ENABLED:
        # Says only what a deploy check needs: it is the demo, and which build.
        return {"status": "ok", "demo": True, "sha": demo.git_sha()}
    return {"status": "ok", "tables": db.table_names(conn)}
