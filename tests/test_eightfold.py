"""Tests for the Eightfold adapter: normalize() against a handcrafted
fixture, and fetch() against a scripted stand-in client (no network)."""

import json
from pathlib import Path

import httpx
import pytest

from scrapers import common, eightfold, sweep

FIXTURE = Path(__file__).parent / "fixtures" / "eightfold_board.json"

BOARD = {
    "slug": "acme",
    "host": "careers.acme.example",
    "domain": "acme.example",
    "searches": [{"query": "software engineer", "location": "New York, NY, United States"}],
}


def load_fixture():
    return json.loads(FIXTURE.read_text())


# --- normalize ----------------------------------------------------------------

def test_normalize_full_posting():
    jobs = eightfold.normalize(load_fixture())
    assert jobs[0] == {
        "external_id": "1970393550000001",
        "title": "Software Engineer II",
        "location": "Seattle, WA, US; New York, NY, US",
        "department": "Software Engineering",
        "url": "https://careers.acme.example/careers/job/1970393550000001",
        "description": (
            "Req: 200000001\nWork site: 3 days / week in-office\n\n"
            "Overview\n\nBuild agent platforms.\n\n"
            "Qualifications\n\n• 2+ years of experience\n• Java or C#"
        ),
        "posted_at": "2026-07-01 12:00:00",
    }


def test_normalize_reads_remote_from_the_work_site_line():
    job = eightfold.normalize(load_fixture())[1]
    # The list entry says "onsite" for everything; the detail knows better.
    assert job["location"] == "Seattle, WA, US; Remote - US"
    assert job["description"].startswith("Work site: 0 days / week in-office")
    # No publicUrl in the detail: built from the host and the list's path.
    assert job["url"] == "https://careers.acme.example/careers/job/1970393550000002"


def test_normalize_posting_without_detail_keeps_its_row():
    job = eightfold.normalize(load_fixture())[2]
    assert job == {
        "external_id": "1970393550000003",
        "title": "Data Engineer",
        "location": None,
        "department": None,
        "url": "https://careers.acme.example/careers/job/1970393550000003",
        "description": None,
        "posted_at": None,
    }


def test_normalize_skips_posting_without_a_name():
    jobs = eightfold.normalize(load_fixture())
    assert [j["external_id"] for j in jobs] == [
        "1970393550000001", "1970393550000002", "1970393550000003",
    ]


def test_normalize_rejects_error_shaped_payload():
    with pytest.raises(common.FetchError):
        eightfold.normalize({"status": 429, "error": "Please try again later"})


# --- board config -------------------------------------------------------------

def test_board_for_finds_and_validates():
    assert eightfold.board_for("acme", [BOARD]) is BOARD
    with pytest.raises(common.FetchError, match="no scraper.eightfold.boards entry"):
        eightfold.board_for("globex", [BOARD])
    with pytest.raises(common.FetchError, match="no scraper.eightfold.boards entry"):
        eightfold.board_for("acme", None)


@pytest.mark.parametrize("change", [
    {"host": "careers.acme.example/evil?x="},
    {"host": "user@careers.acme.example"},
    {"host": None},
    {"domain": "acme.example&domain=globex.example"},
    {"searches": []},
    {"searches": [{"location": "New York"}]},
])
def test_board_for_refuses_a_malformed_entry(change):
    with pytest.raises(common.FetchError):
        eightfold.board_for("acme", [BOARD | change])


# --- fetch --------------------------------------------------------------------

class Response:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError("no JSON")
        return self._body


def position(n, posted=100):
    return {"id": n, "name": f"Engineer {n}", "postedTs": posted,
            "positionUrl": f"/careers/job/{n}"}


class Client:
    """Scripted stand-in for httpx.Client: records calls, serves pages."""

    def __init__(self, pages, *, page_status=200, missing=(), with_cookie=True):
        self.pages = pages              # {(query, start): [positions]}
        self.page_status = page_status
        self.missing = set(missing)     # ids whose detail call fails
        self.with_cookie = with_cookie
        self.calls = []
        self.has_cookie = False

    def get(self, url, params=None):
        self.calls.append((url, params))
        if url.endswith("/careers"):
            self.has_cookie = self.with_cookie
            return Response(self.page_status)
        if not self.has_cookie:
            return Response(429, {"error": "Please try again later"})
        if url.endswith("/api/pcsx/search"):
            page = self.pages.get((params["query"], params["start"]), [])
            return Response(200, {"data": {"positions": page, "count": 99}})
        pid = params["position_id"]
        if pid in self.missing:
            return Response(404, {"status": 404})
        return Response(200, {"data": {
            "id": int(pid), "jobDescription": f"<p>Detail {pid}</p>",
            "publicUrl": f"https://careers.acme.example/careers/job/{pid}",
            "efcustomTextWorkSite": ["3 days / week in-office"],
            "positionExtraDetails": {"videos": ["page furniture"]},
        }})

    def detail_calls(self):
        return [p["position_id"] for u, p in self.calls if u.endswith("position_details")]


@pytest.fixture
def no_sleep(monkeypatch):
    sleeps = []
    monkeypatch.setattr(eightfold.time, "sleep", sleeps.append)
    return sleeps


def run_fetch(client, board=BOARD, previous=None, delay=2):
    return eightfold.fetch(
        "acme", user_agent="test-agent", timeout=5, board=board, delay=delay,
        previous={} if previous is None else previous, client=client,
    )


def test_fetch_loads_the_careers_page_first_then_pages_the_search(no_sleep):
    first = [position(n) for n in range(1, 11)]
    client = Client({("software engineer", 0): first, ("software engineer", 10): [position(11)]})
    raw = run_fetch(client)

    assert client.calls[0] == ("https://careers.acme.example/careers", None)
    searches = [p for u, p in client.calls if u.endswith("/api/pcsx/search")]
    assert [p["start"] for p in searches] == [0, 10]  # a short page ends the search
    assert searches[0] == {
        "domain": "acme.example", "query": "software engineer", "start": 0,
        "sort_by": "timestamp", "location": "New York, NY, United States",
    }
    assert len(raw["positions"]) == 11 and len(raw["details"]) == 11
    # One polite pause before every API call (2 searches + 11 details).
    assert no_sleep == [2] * 13
    # The cached detail is slimmed to what normalize reads.
    assert raw["details"]["1"] == {
        "jobDescription": "<p>Detail 1</p>",
        "publicUrl": "https://careers.acme.example/careers/job/1",
        "efcustomTextWorkSite": ["3 days / week in-office"],
        "postedTs": 100,
    }
    assert len(eightfold.normalize(raw)) == 11


def test_fetch_dedupes_across_searches(no_sleep):
    board = BOARD | {"searches": [{"query": "engineer"}, {"query": "developer"}]}
    client = Client({("engineer", 0): [position(1), position(2)],
                     ("developer", 0): [position(2), position(3)]})
    raw = run_fetch(client, board=board)
    assert [p["id"] for p in raw["positions"]] == [1, 2, 3]
    assert client.detail_calls() == ["1", "2", "3"]
    # No location on these searches: the parameter is left out, not sent empty.
    assert all("location" not in p for u, p in client.calls if u.endswith("search"))


def test_fetch_reuses_unchanged_details_and_refetches_changed_ones(no_sleep):
    client = Client({("software engineer", 0): [position(1, posted=100), position(2, posted=200)]})
    previous = {"1": {"postedTs": 100, "jobDescription": "<p>kept</p>"},
                "2": {"postedTs": 150, "jobDescription": "<p>stale</p>"}}
    raw = run_fetch(client, previous=previous)
    assert client.detail_calls() == ["2"]
    assert raw["details"]["1"]["jobDescription"] == "<p>kept</p>"
    assert raw["details"]["2"]["jobDescription"] == "<p>Detail 2</p>"


def test_fetch_caps_results_and_new_detail_calls(no_sleep):
    pages = {("software engineer", s): [position(s + n) for n in range(1, 11)] for s in (0, 10, 20)}
    client = Client(pages)
    raw = run_fetch(client, board=BOARD | {"max_results": 20, "max_details": 5})
    assert len(raw["positions"]) == 20
    assert len(client.detail_calls()) == 5
    # Postings past the cap still count as seen; their detail waits a sweep.
    assert len(eightfold.normalize(raw)) == 20


def test_fetch_keeps_a_posting_whose_detail_fails(no_sleep, capsys):
    client = Client({("software engineer", 0): [position(1), position(2)]}, missing={"2"})
    raw = run_fetch(client)
    assert set(raw["details"]) == {"1"}
    jobs = eightfold.normalize(raw)
    assert [j["description"] is None for j in jobs] == [False, True]
    assert "no detail for Eightfold posting 2" in capsys.readouterr().out


def test_fetch_raises_when_the_api_refuses(no_sleep):
    client = Client({("software engineer", 0): [position(1)]}, with_cookie=False)
    with pytest.raises(common.FetchError, match="HTTP 429"):
        run_fetch(client)


def test_fetch_careers_page_404_is_board_not_found(no_sleep):
    with pytest.raises(common.BoardNotFound):
        run_fetch(Client({}, page_status=404))


def test_fetch_wraps_network_errors(no_sleep):
    class Down:
        def get(self, url, params=None):
            raise httpx.ConnectError("no route")
    with pytest.raises(common.FetchError, match="request failed"):
        run_fetch(Down())


def test_load_previous_reads_the_last_cache_file(tmp_path, monkeypatch):
    monkeypatch.setattr(common, "CACHE_DIR", tmp_path)
    assert eightfold.load_previous("acme") == {}
    common.write_cache("eightfold", "acme", {"positions": [], "details": {"1": {"postedTs": 5}}})
    assert eightfold.load_previous("acme") == {"1": {"postedTs": 5}}
    (tmp_path / "eightfold_acme.json").write_text("not json")
    assert eightfold.load_previous("acme") == {}


# --- sweep wiring -------------------------------------------------------------

def test_sweep_company_hands_the_board_entry_to_the_adapter(tmp_path, monkeypatch):
    import db

    conn = db.get_connection(tmp_path / "t.db")
    db.init_db(conn)
    sweep.sync_companies(conn, [{"name": "Acme", "ats": "eightfold", "slug": "acme"}])
    company = conn.execute("SELECT id, name, ats_type, slug FROM companies").fetchone()
    monkeypatch.setattr(common, "CACHE_DIR", tmp_path / "cache")
    seen = {}

    def fake_fetch(slug, *, user_agent, timeout, board, delay):
        seen.update(slug=slug, board=board, delay=delay)
        return load_fixture()

    monkeypatch.setattr(eightfold, "fetch", fake_fetch)
    cfg = {"delay_seconds": 3, "eightfold": {"boards": [BOARD]}}
    assert sweep.sweep_company(
        conn, company, user_agent="test-agent", timeout=5, scraper_cfg=cfg
    ) == (3, 3)
    assert seen == {"slug": "acme", "board": BOARD, "delay": 3}
    assert (tmp_path / "cache" / "eightfold_acme.json").exists()

    # A watchlist entry with no board entry is a per-company error, not a crash.
    with pytest.raises(common.FetchError, match="no scraper.eightfold.boards entry"):
        sweep.sweep_company(conn, company, user_agent="test-agent", timeout=5, scraper_cfg={})
    conn.close()


def test_normalize_leaves_out_a_req_line_that_only_repeats_the_id():
    raw = load_fixture()
    raw["positions"][0]["displayJobId"] = str(raw["positions"][0]["id"])
    assert eightfold.normalize(raw)[0]["description"].startswith("Work site:")
