from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from email.utils import format_datetime
import json

import httpx
import pytest

from jobagent.cli import main
from jobagent.db import (
    SCHEMA_VERSION, connect_db, database_counts, initialize_db, read_stored_jobs,
    save_hiringcafe_job, save_job_score, save_jobs,
)
from jobagent.pipeline.fetch import ingest_hiringcafe
from jobagent.pipeline.filters import filter_database, load_filter_policy
from jobagent.pipeline.locations import location_identity
from jobagent.pipeline.normalize import Job, normalize_job, normalize_posting
from jobagent.pipeline.titles import title_alternatives
from jobagent.sources.boards import Board
from jobagent.sources.common import BoardFetchError, RawPosting
from jobagent.sources.hiringcafe_mcp import (
    ENDPOINT, MAX_DETAILS_PER_DAY, MAX_REQUESTS_PER_DAY, HiringCafeClient, HiringCafeFeed, Search, detail_posting,
    search_hits, searches_for,
)


DAY = date(2026, 12, 10)
SEARCH = Search(DAY, "da", "data analyst", True, 30, 50, 5)
BODY = "Use SQL to analyze experiments.\n\n## Requirements\nDocument experimental results."


def content(body):
    return {"content": [{"type": "text", "text": body}]}


def search_page(*ids):
    sections = [
        f"### [Data Analyst](https://hiringcafe.com/job/{key})\n**Employer**\n- **Job ID:** {key}\n\nSnippet."
        for key in ids
    ]
    return content(f"## HiringCafe job results (showing {len(ids)} of 1,025+ matches)\n\n" + "\n\n---\n".join(sections))


def detail(key, *, title="Data Analyst", company="Example", location="United States",
           workplace="Remote", apply=None, body=BODY):
    link = f"https://hiringcafe.com/job/{key}?utm_source=claude"
    return content(f"# [{title}]({link})\n**{company}**\n\n- **Location:** {location}\n"
                   f"- **Workplace:** {workplace}\n- **Posted:** 2026-12-09\n- **Job ID:** {key}\n"
                   f"- **View & apply:** {apply or link}\n\n## Requirements summary\nShort summary.\n\n"
                   f"## Full description\n{body}")


class Server:
    def __init__(self, tool):
        self.tool = tool
        self.methods = []
        self.calls = []

    def respond(self, request):
        assert str(request.url) == ENDPOINT and request.method == "POST"
        assert "authorization" not in request.headers
        assert "jobagent" in request.headers["User-Agent"] and "application/json" in request.headers["Accept"]
        rpc = json.loads(request.content)
        method = rpc["method"]
        assert rpc["jsonrpc"] == "2.0"
        self.methods.append(method)
        if method == "initialize":
            assert rpc["id"] == 1 and rpc["params"]["capabilities"] == {}
            result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}}
        else:
            assert request.headers["Mcp-Session-Id"] == "test-session"
            assert request.headers["MCP-Protocol-Version"] == "2025-06-18"
            if method == "notifications/initialized":
                assert "id" not in rpc
                return httpx.Response(202)
            assert method == "tools/call"
            name, args = rpc["params"]["name"], rpc["params"]["arguments"]
            assert name in {"search_jobs", "get_job_details"}
            self.calls.append((name, args))
            result = self.tool(name, args)
            if isinstance(result, httpx.Response):
                return result
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": rpc["id"], "result": result},
                              headers={"Mcp-Session-Id": "test-session"})


def ingest_search(db, search, client):
    return ingest_hiringcafe(db, HiringCafeFeed((search,)), client)


def request_count(db):
    with connect_db(db, read_only=True) as conn:
        return conn.execute("SELECT COALESCE(SUM(requests), 0) FROM hiringcafe_runs").fetchone()[0]


def test_search_plan_covers_both_scopes_for_each_phrase_and_respects_policy(sample_data, tmp_path):
    config = json.loads((sample_data.parent / "config.yaml").read_text())
    path = tmp_path / "config.yaml"
    config["selection"]["posting_max_age_days"] = 21
    config["selection"]["maximum_required_experience_years"] = 4
    config["location"] = {"radius_miles": 45}  # A legacy config still supports the Fremont radius.
    config["hiringcafe"]["results_per_search"] = 25
    path.write_text(json.dumps(config))
    coverage = defaultdict(set)
    for offset in range(90):
        batch = searches_for(path, DAY + timedelta(days=offset))
        assert 0 < len(batch) <= 8 and len(batch) == 2 * len({s.phrase for s in batch})
        for s in batch:
            scope = {"location": "United States", "workplace_types": ["Remote"]} if s.remote else {
                "location": "Fremont, CA", "radius_miles": 45,
            }
            experience = {"max_years_experience": 4} if s.maximum_required_years is not None else {}
            assert s.arguments() == {"search": s.phrase, **scope, "posted_within_days": 21, "limit": 25, **experience}
            coverage[s.phrase].add(s.remote)
    assert all(scopes == {False, True} for scopes in coverage.values())
    assert {"business analyst", "bi analyst", "business intelligence analyst", "operations research analyst",
            "quantitative analyst", "business operations", "corporate strategy",
            "strategy & operations", "strategy and operations", "model evaluation", "software engineer deep learning",
            "software engineer ai/ml", "risk analyst", "forecasting scientist", "fp&a", "machine learning scientist"} <= coverage.keys()
    assert not {"ai", "deep learning", "software engineer", "corporate development"} & coverage.keys()
    assert all(" OR " not in p.upper() and " AND (" not in p.upper() for p in coverage)
    config["hiringcafe"]["results_per_search"] = 26
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="results_per_search"):
        searches_for(path)
    del config["hiringcafe"]
    path.write_text(json.dumps(config))
    assert searches_for(path) == []


def test_missing_experience_searches_rotate_without_displacing_targeted_queries_or_details(sample_data):
    config = sample_data.parent / "config.yaml"
    variants = defaultdict(set)
    for offset in range(300):
        plan = searches_for(config, DAY + timedelta(days=offset))
        assert len({s.cache_key for s in plan}) == len(plan)
        assert len(plan) + MAX_DETAILS_PER_DAY + 2 <= MAX_REQUESTS_PER_DAY == 20
        for s in plan:
            variants[(s.phrase, s.remote)].add(s.maximum_required_years)
    phrases = set()
    for rule in json.loads(config.read_text())["tracks"].values():
        phrases.update(phrase.casefold() for phrase in rule["discovery_phrases"])
        phrases.update(" ".join(terms).casefold() for terms in title_alternatives(rule["title_query"]))
    phrases.discard("corporate development")
    assert set(variants) == {(phrase, remote) for phrase in phrases for remote in (False, True)}
    assert all(v == {None, 5} for v in variants.values())


def test_experience_filtered_search_and_cached_broad_search_share_job_ids(database, sample_data):
    def tool(name, args):
        if name == "search_jobs":
            if args.get("max_years_experience") == 5:
                return search_page("shared", "targeted")
            return search_page("shared", "unknown", "senior")
        key = args["job_id"]
        body = {"senior": "Requires 7 years of analytics experience.",
                "targeted": "Requires 5 years of analytics experience."}.get(key, BODY)
        return detail(key, company=key, body=body)

    server = Server(tool)
    feed = HiringCafeFeed((replace(SEARCH, maximum_required_years=5), SEARCH))
    with httpx.Client(transport=httpx.MockTransport(server.respond)) as http:
        client = HiringCafeClient(http, database, DAY, interval=0)
        client.search(SEARCH)  # Same-day cache written without an experience filter.
        first = ingest_hiringcafe(database, feed, client)
        assert (first.hits, first.distinct_ids, first.inserted) == (5, 4, 4)
        before = list(server.calls)
        second = ingest_hiringcafe(database, feed, HiringCafeClient(http, database, DAY, interval=0))
        assert second.inserted == 0 and server.calls == before
    assert sum(name == "search_jobs" for name, _ in server.calls) == 2
    decisions = filter_database(database, load_filter_policy(sample_data.parent / "config.yaml"),
                                now=datetime(2026, 12, 10, 12, tzinfo=UTC))
    assert {d.job.posting.company for d in decisions if d.eligible} == {"shared", "unknown", "targeted"}


def test_cli_fetches_both_sources_and_repeats_without_network_for_known_cafe_jobs(
    sample_data, database, monkeypatch, capsys,
):
    config = json.loads((sample_data.parent / "config.yaml").read_text())
    config["himalayas"]["enabled"] = False
    for name in config["tracks"]:
        config["tracks"][name]["discovery_phrases"] = [name]
        config["tracks"][name]["title_query"] = f'"{name}"'
    path = database.with_name("config.yaml")
    path.write_text(json.dumps(config))
    boards = database.with_name("companies.yaml")
    boards.write_text(json.dumps({"companies": [{"name": "Example", "ats": "lever", "board": "example"}]}))

    def tool(name, args):
        if name == "search_jobs":
            return search_page("shared", args["search"])
        assert set(args) == {"job_id"}
        key = args["job_id"]
        if key == "shared":
            return detail(key, location="San Francisco, California, United States", workplace="Hybrid")
        link = "https://jobs.lever.co/another/job" if key == "da" else None
        return detail(key, company=f"Employer {key}", apply=link)

    server = Server(tool)
    def respond(request):
        if request.url.host == "api.lever.co":
            return httpx.Response(200, json=[{"text": "Data Analyst", "hostedUrl": "https://jobs.lever.co/example/1",
                                              "categories": {"location": "San Francisco, CA"}, "descriptionPlain": "First copy."}])
        return server.respond(request)

    client_class = httpx.Client
    monkeypatch.setattr("jobagent.pipeline.fetch.httpx.Client",
                        lambda **kw: client_class(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr("jobagent.pipeline.fetch.HiringCafeClient", lambda *args: HiringCafeClient(*args, interval=0))
    args = ["--data-dir", str(database.parent), "fetch", "--config", str(path)]
    assert main(args) == 0
    assert "Total inserted 5, duplicates 1, failed sources 0" in capsys.readouterr().out
    with connect_db(database, read_only=True) as conn:
        rows = conn.execute("SELECT company,raw_text,ats,location,url,posted_at FROM jobs ORDER BY id").fetchall()
        assert rows[0][0:5] == ("Example", "First copy.", "lever", "San Francisco, CA", "https://jobs.lever.co/example/1")
        assert rows[0][5] == "2026-12-09"
        assert len(rows) == 5 and conn.execute("SELECT COUNT(*) FROM hiringcafe_jobs").fetchone() == (5,)
        assert all(body == BODY and loc == "Remote, United States" for _, body, _, loc, _, _ in rows[1:])
        assert {ats for _, _, ats, _, _, _ in rows[1:]} == {None, "lever"}
        assert any("utm_source=claude" in row[4] for row in rows)
    assert request_count(database) == len(server.methods) == 15  # two setup, eight searches, five descriptions
    assert main([*args, "--source", "hiringcafe"]) == 0
    assert "Total inserted 0, duplicates 0, failed sources 0" in capsys.readouterr().out
    assert request_count(database) == len(server.methods) == 15


def test_partial_detail_retry_only_requests_unfinished_job_and_keeps_other_searches(database):
    failed_once = []

    def tool(name, args):
        if name == "search_jobs":
            return search_page("good", "retry") if args["search"] == SEARCH.phrase else search_page("sibling")
        key = args["job_id"]
        if key == "retry" and not failed_once:
            failed_once.append(key)
            return content("Only an incomplete preview.")
        return detail(key, company=key)

    server = Server(tool)
    with httpx.Client(transport=httpx.MockTransport(server.respond)) as http:
        client = HiringCafeClient(http, database, DAY, interval=0)
        sibling = replace(SEARCH, track="ds", phrase="data scientist")
        feed = HiringCafeFeed((SEARCH, sibling))
        first = ingest_hiringcafe(database, feed, client)
        assert first.error and (first.inserted, first.malformed, first.pending) == (2, 1, 1)
        second = ingest_hiringcafe(database, feed, HiringCafeClient(http, database, DAY, interval=0))
        assert second.error is None and (second.inserted, second.fetched, second.pending) == (1, 1, 0)
        next_day = DAY + timedelta(days=1)
        third = ingest_search(database, replace(SEARCH, day=next_day), HiringCafeClient(http, database, next_day, interval=0))
        assert third.error is None and (third.inserted, third.distinct_ids, third.fetched) == (0, 2, 0)
        assert first.first_seen_that_day == 3 and third.first_seen_that_day == 0
    assert [a["search"] for n, a in server.calls if n == "search_jobs"] == [SEARCH.phrase, "data scientist", SEARCH.phrase]
    assert Counter(a["job_id"] for n, a in server.calls if n == "get_job_details") == {"good": 1, "retry": 2, "sibling": 1}


def test_explicitly_unavailable_id_can_reappear_later_and_does_not_hold_up_digest(database):
    def tool(name, args):
        if name == "search_jobs":
            return search_page("closed")
        if len([n for n, _ in server.calls if n == "get_job_details"]) == 1:
            return {**content('No HiringCafe job found with ID "closed". Job IDs come from search_jobs results.'), "isError": True}
        return detail("closed")

    server = Server(tool)
    with httpx.Client(transport=httpx.MockTransport(server.respond)) as http:
        for attempt in range(2):
            first = ingest_search(database, SEARCH, HiringCafeClient(http, database, DAY, interval=0))
            assert first.error is None and (first.fetched, first.unavailable, first.duplicates) == ((1, 1, 0) if not attempt else (0, 0, 0))
        assert len(server.methods) == request_count(database) == 4
        tomorrow = DAY + timedelta(days=1)
        reopened = ingest_search(database, replace(SEARCH, day=tomorrow), HiringCafeClient(http, database, tomorrow, interval=0))
        assert reopened.inserted == 1 and reopened.unavailable == 0


@pytest.mark.parametrize("failure", ["MCP error", "invalid JSON", "wrong envelope"])
def test_upstream_failures_are_reported_and_do_not_cache_a_false_empty(database, failure):
    def tool(name, args):
        if len(server.calls) > 1:
            return content("No jobs matched that search on HiringCafe.")
        if failure == "MCP error":
            return {**content("Search unavailable."), "isError": True}
        if failure == "invalid JSON":
            return httpx.Response(200, text="upstream returned HTML")
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 500, "result": {}})

    server = Server(tool)
    with httpx.Client(transport=httpx.MockTransport(server.respond)) as http:
        client = HiringCafeClient(http, database, DAY, interval=0)
        assert ingest_search(database, SEARCH, client).error
        assert ingest_search(database, SEARCH, client).error is None
        assert ingest_search(database, SEARCH, client).fetched == 0
    assert len(server.calls) == 2


@pytest.mark.parametrize("header", ["600", "http-date"])
def test_rate_limit_persists_across_clients_and_days(database, monkeypatch, header):
    clock = [datetime(2026, 12, 10, 23, 59, tzinfo=UTC).timestamp()]
    monkeypatch.setattr("jobagent.sources.hiringcafe_mcp.time.time", lambda: clock[0])
    until = datetime.fromtimestamp(clock[0] + 600, UTC)
    value = format_datetime(until, usegmt=True) if header == "http-date" else header

    def tool(name, args):
        if len(server.calls) == 1:
            return httpx.Response(429, headers={"Retry-After": value})
        return content("No jobs matched that search on HiringCafe. Try a broader search.")

    server = Server(tool)
    tomorrow = DAY + timedelta(days=1)
    with httpx.Client(transport=httpx.MockTransport(server.respond)) as http:
        assert "429" in ingest_search(database, SEARCH, HiringCafeClient(http, database, DAY, interval=0)).error
        clock[0] += 120
        assert "rate limited" in ingest_search(database, replace(SEARCH, day=tomorrow),
                                                HiringCafeClient(http, database, tomorrow, interval=0)).error
        assert request_count(database) == len(server.methods) == 3
        clock[0] = until.timestamp() + 1
        result = ingest_search(database, replace(SEARCH, day=tomorrow), HiringCafeClient(http, database, tomorrow, interval=0))
        assert result.error is None and result.fetched == 0
        assert request_count(database) == len(server.methods) == 6


def test_budget_includes_handshake_and_is_atomic_before_concurrent_network_calls(database):
    with connect_db(database) as conn:
        conn.execute("INSERT INTO hiringcafe_runs(run_date,requests) VALUES (?,?)", (DAY.isoformat(), MAX_REQUESTS_PER_DAY - 3))
    server = Server(lambda *_: content("No jobs matched that search on HiringCafe."))

    def fetch(i):
        with httpx.Client(transport=httpx.MockTransport(server.respond)) as http:
            return ingest_search(database, replace(SEARCH, phrase=str(i)), HiringCafeClient(http, database, DAY, interval=0))

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(fetch, range(4)))
    assert all(result.error is None for result in results)
    assert sum(r.budget_deferred for r in results) == 3 and sum(r.searches for r in results) == 1
    assert server.methods == ["initialize", "notifications/initialized", "tools/call"]
    assert request_count(database) == MAX_REQUESTS_PER_DAY


def test_search_uses_complete_page_and_rejects_truncated_or_inconsistent_cards():
    cards = {"hiringcafe.com/job-cards": {"returned": 4, "jobs": [{"id": "a"}]}}
    result = {**search_page("a", "b", "c", "d"), "_meta": cards}
    assert list(search_hits(result, 5)) == ["a", "b", "c", "d"]
    assert list(search_hits(result, 2)) == ["a", "b"]
    assert list(search_hits(search_page("a", "a", "b"), 5)) == ["a", "b"]
    assert list(search_hits(content("## HiringCafe job results (showing 1 of 1 match)\n\n### [A](url)\n**C**\n- **Job ID:** a"), 1)) == ["a"]
    with pytest.raises(BoardFetchError, match="incomplete"):
        search_hits({"_meta": cards}, 5)
    cards["hiringcafe.com/job-cards"]["returned"] = 1
    assert list(search_hits({"_meta": cards}, 5)) == ["a"]
    with pytest.raises(BoardFetchError, match="incomplete"):
        search_hits({**content("## HiringCafe job results (showing 4 of 5 matches)"), "_meta": cards}, 5)


def test_discovery_saves_all_ids_before_details_and_resumes_newest_first_across_days(database, monkeypatch):
    monkeypatch.setattr("jobagent.sources.hiringcafe_mcp.MAX_DETAILS_PER_DAY", 1)
    def tool(name, args):
        if name == "get_job_details":
            return detail(args["job_id"], company=args["job_id"])
        if args["search"] == "tomorrow":
            return content("No jobs matched that search on HiringCafe.")
        ids = ["old", "new"] if args["search"] == "data analyst" else ["new", "middle", "expired"]
        page = search_page(*ids)
        dates = {"old": "2026-11-20", "new": "2026-12-10", "middle": "2026-12-09", "expired": "2026-10-01"}
        for i in ids:
            page["content"][0]["text"] = page["content"][0]["text"].replace(f"- **Job ID:** {i}\n",
                                                                  f"- **Posted:** {dates[i]}\n- **Job ID:** {i}\n")
        return page

    server = Server(tool)
    feed = HiringCafeFeed((SEARCH, replace(SEARCH, phrase="BI analyst")))
    with httpx.Client(transport=httpx.MockTransport(server.respond)) as http:
        first = ingest_hiringcafe(database, feed, HiringCafeClient(http, database, DAY, interval=0))
        assert [name for name, _ in server.calls] == ["search_jobs", "search_jobs", "get_job_details"]
        assert (first.hits, first.distinct_ids, first.fetched, first.pending) == (5, 4, 1, 2)
        second = ingest_hiringcafe(database, feed, HiringCafeClient(http, database, DAY, interval=0))
        assert second.fetched == 0 and second.pending == 2 and len(server.calls) == 3
        for increment in (1, 2):
            day = DAY + timedelta(days=increment)
            result = ingest_search(database, replace(SEARCH, phrase="tomorrow", day=day), HiringCafeClient(http, database, day, interval=0))
            assert result.fetched == 1 and result.pending == 2-increment
    assert [a["job_id"] for n, a in server.calls if n == "get_job_details"] == ["new", "middle", "old"]


def test_cooldown_preserves_successful_search_counts_and_next_day_prioritizes_missed_phrases(database):
    def tool(name, args):
        if args["search"] == "b":
            return httpx.Response(429, headers={"Retry-After": "600"})
        return content("No jobs matched that search on HiringCafe.")
    server = Server(tool)
    searches = tuple(replace(SEARCH, phrase=p) for p in ("a", "b", "c"))
    with httpx.Client(transport=httpx.MockTransport(server.respond)) as http:
        for _ in range(2):
            result = ingest_hiringcafe(database, HiringCafeFeed(searches), HiringCafeClient(http, database, DAY, interval=0))
            assert result.searches == 1 and result.error
        assert [a["search"] for _, a in server.calls] == ["a", "b"]
        tomorrow = DAY + timedelta(days=1)
        changed_day = tuple(replace(s, day=tomorrow) for s in searches)
        ordered = HiringCafeClient(http, database, tomorrow, interval=0).least_recent_searches(changed_day)
        assert [s.phrase for s in ordered] == ["b", "c", "a"]


def test_schema_six_resumes_pending_ids_and_carries_request_budget(database):
    with connect_db(database) as conn:
        conn.execute("DROP TABLE hiringcafe_queue")
        conn.execute("ALTER TABLE hiringcafe_runs DROP COLUMN details")
        conn.execute("PRAGMA user_version=6")
        conn.execute("INSERT INTO hiringcafe_runs(run_date,requests,searches) VALUES (?,?,?)",
                     (DAY.isoformat(), 8, json.dumps({SEARCH.cache_key: ["pending", "gone"]})))
        conn.execute("INSERT INTO hiringcafe_unavailable VALUES (?,?)", (DAY.isoformat(), "gone"))
    initialize_db(database)
    with connect_db(database, read_only=True) as conn:
        assert conn.execute("SELECT external_id,first_seen_on FROM hiringcafe_queue").fetchall() == [("pending", DAY.isoformat())]
        assert conn.execute("SELECT requests,details FROM hiringcafe_runs").fetchone() == (8, 5)


def test_detail_requires_identity_and_full_description_and_preserves_actual_location():
    _, job = detail_posting(detail("x", location="Toronto or London", workplace="Hybrid"), "x")
    assert job.locations == ("Toronto", "London") and job.description == BODY
    current = normalize_job("hiringcafe", "Example", None, job)
    previous = normalize_job("hiringcafe", "Example", None, replace(job, workplace_type=""))
    assert current.location == "Toronto (Hybrid); London (Hybrid)"
    assert current.dedupe_key == previous.dedupe_key
    assert detail_posting(detail("x", location="", workplace="Remote"), "x")[1].locations == ("Remote",)
    for item in (detail("wrong"), detail("x", body=""), detail("x", apply="javascript:alert(1)")):
        with pytest.raises(BoardFetchError):
            detail_posting(item, "x")


@pytest.mark.parametrize("cafe_first", [True, False])
def test_both_ingest_orders_preserve_identity_scores_and_distinct_regions(database, cafe_first):
    posting = RawPosting("Data Scientist", "https://jobs.lever.co/example/2", "Original.", ("San Francisco, CA (Hybrid)",))
    board = normalize_posting(Board("Example", "lever", "example"), posting)
    company, raw = detail_posting(detail("x", title=posting.title, location="San Francisco, California, United States",
                                          workplace="Hybrid"), "x")
    cafe = normalize_job("hiringcafe", company, None, raw)
    if cafe_first:
        assert save_hiringcafe_job(database, "x", cafe)
    else:
        assert save_jobs(database, [board]) == 1
    first = next(read_stored_jobs(database))
    assert save_job_score(database, first.id, "fixture", {"track": "ds", "fit": 8, "work_alignment": 7,
                          "reason": "Supported.", "evidence": [], "flags": [], "years_required": None, "work_mode": "hybrid"})
    if cafe_first:
        assert save_jobs(database, [board]) == 0
    else:
        assert not save_hiringcafe_job(database, "x", cafe)
    matched = next(read_stored_jobs(database))
    assert matched.id == first.id and matched.already_seen and matched.first_seen_at == first.first_seen_at
    assert matched.posting.url == first.posting.url and matched.posting.ats == "lever"
    other = normalize_job("hiringcafe", company, None, replace(raw, locations=("Seattle, WA",), url="https://example.com/wa"))
    assert save_hiringcafe_job(database, "wa", other)
    assert database_counts(database)["jobs"] == 2
    assert location_identity("US; Remote") == location_identity("Remote, United States")


def test_v5_upgrade_preserves_jobs_scores_picks_feedback_and_run_history(database, postings):
    save_jobs(database, [Job(**postings[0])])
    with connect_db(database) as conn:
        conn.execute("INSERT INTO job_scores(job_id,model,track,fit,reason,evidence) VALUES (1,'fixture','da',8,'Valid','[]')")
        conn.execute("INSERT INTO picks(job_id,pick_date,track,rank,discord_message_id) VALUES (1,'2026-12-09','da',1,'99')")
        conn.execute("INSERT INTO feedback(job_id,action) VALUES (1,'applied')")
        conn.execute("INSERT INTO runs(kind,run_date,status) VALUES ('post','2026-12-09','succeeded')")
        conn.execute("DROP TABLE hiringcafe_jobs")
        conn.execute("DROP TABLE hiringcafe_unavailable")
        conn.execute("DROP TABLE hiringcafe_runs")
        conn.execute("DROP INDEX jobs_company_title")
        conn.execute("ALTER TABLE picks DROP COLUMN delivered_at")
        conn.execute("PRAGMA user_version=5")
        before = [conn.execute(f"SELECT * FROM {t}").fetchall() for t in ("jobs", "job_scores", "picks", "feedback", "runs")]
    initialize_db(database)
    with connect_db(database, read_only=True) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        # Every original field survives, with only the known delivery day appended.
        before[2] = [(*pick, "2026-12-09") for pick in before[2]]
        assert before == [conn.execute(f"SELECT * FROM {t}").fetchall() for t in ("jobs", "job_scores", "picks", "feedback", "runs")]
    assert request_count(database) == 0


def test_search_and_details_fit_daily_cap_and_cached_rerun_uses_no_requests(database, sample_data):
    feed = HiringCafeFeed(tuple(searches_for(sample_data.parent / "config.yaml", DAY)))
    def answer(name, args):
        if name == "search_jobs":
            return search_page(*(f"{args['search'].replace(' ', '-')}-{i}" for i in range(6)))
        return detail(args["job_id"], company=args["job_id"])
    server = Server(answer)
    with httpx.Client(transport=httpx.MockTransport(server.respond)) as http:
        first = ingest_hiringcafe(database, feed, HiringCafeClient(http, database, DAY, interval=0))
        repeat = ingest_hiringcafe(database, feed, HiringCafeClient(http, database, DAY, interval=0))
    assert (first.searches, first.fetched, first.requests_today, first.first_seen_that_day) == (8, 10, 20, 24)
    assert first.pending == repeat.pending == 14 and repeat.fetched == 0
    assert not repeat.error and len(server.methods) == request_count(database) == 20


def test_catchup_cannot_reuse_yesterdays_request_allowance(database):
    yesterday = DAY - timedelta(days=1)
    with connect_db(database) as conn:
        conn.execute("INSERT INTO hiringcafe_runs(run_date,requests) VALUES (?,212)", (DAY.isoformat(),))
    class CatchupClient(HiringCafeClient):
        @property
        def request_day(self):
            return DAY.isoformat()
    server = Server(lambda *_: pytest.fail("already over today's reduced limit"))
    with httpx.Client(transport=httpx.MockTransport(server.respond)) as http:
        result = ingest_search(database, replace(SEARCH, day=yesterday), CatchupClient(http, database, yesterday, interval=0))
    assert result.budget_deferred and result.error is None and result.requests_today == 212
    assert not server.methods


def test_upgrade_recovers_first_seen_from_older_searches(database):
    with connect_db(database) as conn:
        conn.execute("DROP TABLE hiringcafe_seen")
        conn.executemany("INSERT INTO hiringcafe_runs(run_date,searches) VALUES (?,?)", [
            ("2026-12-08", json.dumps({SEARCH.cache_key: ["x"]})),
            ("2026-12-09", json.dumps({SEARCH.cache_key: ["x", "y"]})),
        ])
        conn.execute("PRAGMA user_version=7")
    initialize_db(database)
    with connect_db(database, read_only=True) as conn:
        assert dict(conn.execute("SELECT * FROM hiringcafe_seen")) == {"x":"2026-12-08","y":"2026-12-09"}


def test_priority_uses_same_day_card_metadata_without_dropping_ids_or_changing_recency(database, sample_data):
    def card(key, title, location="Chicago, IL", years="2+", posted="2026-12-09"):
        return (f"### [{title}](https://hiringcafe.com/job/{key})\n**Employer**\n- **Job ID:** {key}\n"
                f"- **Location:** {location}\n- **Experience:** {years}\n- **Posted:** {posted}\n\nSnippet.")
    body = "## HiringCafe job results (showing 6 of 100 matches)\n\n" + "\n\n".join([
        card("a", "Data Analyst", "Toronto, Canada"), card("b", "Data Scientist", years="9+ years"),
        card("c", "Senior Data Analyst"), card("d", "Product Analyst", years="6+ preferred"),
        card("e", "Applied AI Engineer"), card("f", "Senior Data Analyst", posted="2026-12-10"),
    ])
    server = Server(lambda name, args: content(body))
    policy = load_filter_policy(sample_data.parent / "config.yaml")
    with httpx.Client(transport=httpx.MockTransport(server.respond)) as http:
        client = HiringCafeClient(http, database, DAY, interval=0)
        assert len(client.search(replace(SEARCH, limit=6))) == 6
        resumed = HiringCafeClient(http, database, DAY, interval=0)
        assert resumed.pending_details(30, policy) == ["f", "d", "e", "c", "a", "b"]
        assert len(server.calls) == 1


def test_v15_queue_migration_keeps_ids_without_card_metadata(database):
    with connect_db(database) as conn:
        conn.execute("ALTER TABLE hiringcafe_queue DROP COLUMN preview")
        conn.execute("INSERT INTO hiringcafe_queue VALUES('existing', NULL, ?)", (DAY.isoformat(),))
        conn.execute("PRAGMA user_version=15")
    initialize_db(database)
    with connect_db(database, read_only=True) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
        assert conn.execute("SELECT external_id,preview FROM hiringcafe_queue").fetchall() == [("existing", None)]
