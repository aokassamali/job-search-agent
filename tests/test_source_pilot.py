from datetime import UTC, datetime, timedelta
import json
from pathlib import Path


import httpx
import pytest

from jobagent.db import connect_db, save_jobs
from jobagent.pipeline.filters import load_filter_policy
from jobagent.pipeline.source_pilot import HEADCOUNT_CAP, SCHEMA, run_pilot, stamp, store_records
from jobagent.pipeline.source_report import benchmark
from jobagent.sources.pilot_feeds import freehire_record, headcount_record, priority_search, search_pairs


NOW = datetime(2026, 12, 10, 20, tzinfo=UTC)
BASE = Path(__file__).resolve().parents[1] / "config.yaml"


def known(value):
    return {"state": "known", "value": value}


@pytest.fixture
def config(tmp_path):
    data = json.loads(BASE.read_text())
    for track in data["tracks"].values():
        track["title_query"] = '"data analyst"'
    path = tmp_path / "config.yaml"
    path.write_text(json.dumps(data))
    return path


def fh(i="1", **fields):
    return {"public_slug": str(i), "source": "greenhouse", "external_id": f"acme:{i}",
            "title": "Data Analyst", "company": "Acme", "location": "Chicago, IL",
            "posted_at": stamp(NOW), "created_at": stamp(NOW),
            "apply_url": f"https://freehire.me/api/v1/go/acme-{i}", "description": "We analyze data.",
            **fields}


def hc(i="1", **fields):
    return {"job_id": str(i), "title": known("Data Analyst"), "employer_name": known("Acme"),
            "job_first_seen_at": stamp(NOW), "description": known("We analyze data."),
            "locations": [known({"city": "Chicago", "region": "US-IL", "country": "US"})],
            "postings": [{"posting_status": "listed", "source": "greenhouse", "source_posting_id": str(i),
                          "application_url": known(f"https://boards.greenhouse.io/acme/jobs/{i}"),
                          "source_posted_at": stamp(NOW), "pay": known({"min": 70_000, "max": 100_000,
                                                                       "currency": "USD", "interval": "year"})}],
            **fields}


def run(path, config, callback, source="headcount", key="test-key", now=NOW, **kw):
    return run_pilot(path, config, [], [source], key, clock=lambda: now, pace=False,
                     client=httpx.Client(transport=httpx.MockTransport(callback)), **kw)


def cnt(n=1, used=0, water=NOW):
    return httpx.Response(200, json={"count": n, "snapshot_watermark": stamp(water)},
                          headers={} if used is None else {"X-Data-Records-Used": str(used)})


def headpage(rows, cursor=None, used=None):
    return httpx.Response(200, json={"data": rows, "next_cursor": cursor},
                          headers={} if used is None else {"X-Data-Records-Used": str(used),
                                                           "X-Data-Records-Charged": str(len(rows))})


def test_all_title_branches_fit_both_languages():
    pairs = search_pairs(BASE)
    assert len(pairs) > 4
    for p in pairs:
        assert len(p.headcount) <= 200
        assert p.freehire.count("title:") <= 5
    assert any('"software engineer" AND "machine learning"' in p.headcount for p in pairs)
    assert any('title:"software engineer machine learning"' in p.freehire for p in pairs)
    assert all("corporate development" not in p.freehire + p.headcount for p in pairs)


def test_count_only_never_fetches_and_credentials_are_origin_scoped(tmp_path, config):
    calls = []
    def respond(r):
        calls.append(r.url.path)
        if r.url.host == "freehire.me":
            assert "authorization" not in r.headers
            return httpx.Response(200, json={"data": {"total": 95}})
        assert r.headers["authorization"] == "Bearer test-key"
        assert "limit" not in r.url.params and "cursor" not in r.url.params
        return cnt(120, used=None)
    result = run_pilot(tmp_path / "pilot.db", config, [], ["freehire", "headcount"], "test-key",
                       count_only=True, client=httpx.Client(transport=httpx.MockTransport(respond)),
                       clock=lambda: NOW, pace=False)
    assert calls == ["/api/v1/jobs/facets", "/v1/jobs/count"]
    assert result["run"]["headcount"]["batches"][0]["count"] == 120
    assert result["benchmark"]["sources"] == {}


@pytest.mark.parametrize("used",[None,HEADCOUNT_CAP, HEADCOUNT_CAP+1])
def test_count_before_quota_checks_and_fail_closed(tmp_path, config, used):
    def request(r):
        assert r.url.path.endswith("/count")
        return cnt(1, used)
    result = run(tmp_path / "pilot.db", config, request)
    assert result["run"]["headcount"]["status"] == "partial"
    assert not result["benchmark"]["sources"]


def test_uncertain_paid_read_is_reserved_across_restarts_and_resets_next_month(tmp_path, config):
    db = tmp_path / "pilot.db"
    def request(r):
        if r.url.path.endswith("/count"):
            return cnt(1, HEADCOUNT_CAP - 1)
        raise httpx.ReadTimeout("simulated ambiguous outcome",request=r)
    assert run(db, config, request)["run"]["headcount"]["requests"] == 2
    assert run(db, config, request)["run"]["headcount"]["requests"] == 1
    with connect_db(db,read_only=True) as c:
        assert c.execute("SELECT used FROM usage").fetchone()[0] == HEADCOUNT_CAP
        assert not c.execute("SELECT * FROM streams").fetchall()
    newer = datetime(2027,1,2,tzinfo=UTC)
    def fresh(r):
        return cnt(1,0,newer) if r.url.path.endswith("/count") else headpage([hc()],used=1)
    assert run(db,config,fresh,now=newer)["run"]["headcount"]["new_ids"] == 1


def test_small_backfill_then_incremental_overlap_replays_without_duplicates(tmp_path, config):
    db = tmp_path / "pilot.db"
    calls = []
    def respond(r):
        calls.append(dict(r.url.params))
        if r.url.path.endswith("/count"):
            return cnt(1,0)
        return headpage([hc()],used=1)
    a = run(db,config,respond)
    b = run(db,config,respond,now=NOW+timedelta(days=1))
    assert a["run"]["headcount"]["new_ids"] == 1
    assert b["run"]["headcount"]["new_ids"] == 0
    assert calls[0]["first_seen_since"] == stamp(NOW - timedelta(days=30))
    assert calls[2]["first_seen_since"] == stamp(NOW - timedelta(hours=6))
    assert "posted_since" not in calls[0] and calls[0]["title_advanced"] == '"data analyst"'


def test_narrows_dense_backfill_and_resumes_older_time_without_a_snapshot_cursor(tmp_path,config):
    db = tmp_path / "pilot.db"
    ranges = []
    def respond(r):
        p = r.url.params
        if r.url.path.endswith("/count"):
            span = datetime.fromisoformat(p["first_seen_until"]) - datetime.fromisoformat(p["first_seen_since"])
            return cnt(500 if span > timedelta(days=1) else 1)
        ranges.append((p["first_seen_since"],p["first_seen_until"]))
        return headpage([hc(str(len(ranges)))])
    for _ in range(2):
        report = run(db,config,respond,page_size=5)
        assert report["run"]["headcount"]["batches"][0]["status"] == "older windows remain"
    assert ranges[1][1] == ranges[0][0]
    assert ranges[1][0] < ranges[1][1] < ranges[0][1]


def test_cursor_keeps_original_filters_and_size_on_resume_and_recovers_from_invalid_cursor(tmp_path, config):
    db = tmp_path / "pilot.db"
    params=[]
    def respond(r):
        if r.url.path.endswith("/count"):
            return cnt(1)
        params.append(dict(r.url.params))
        if len(params) == 2:
            return httpx.Response(400)
        return headpage([hc()],cursor="page-two" if len(params)==1 else None)
    for days in (0,1,2):
        run(db,config,respond,now=NOW+timedelta(days=days))
    cursor = params[1].pop("cursor")
    assert cursor == "page-two" and params[0] == params[1] == params[2]


def test_broad_freehire_search_uses_paging_and_local_eligibility(tmp_path,config):
    db = tmp_path / "pilot.db"
    offsets=[]
    def respond(r):
        p=r.url.params
        assert p["q"] == 'title:"data analyst"' and p["countries"] == "US"
        assert "first_seen_since" not in p and "experience_years_max" not in p
        if r.url.path.endswith("facets"):
            return httpx.Response(200,json={"data":{"total":3}})
        idx=int(p["offset"]);offsets.append(idx)
        rows=([fh(),fh("2",description="Requirements: At least 8 years of relevant experience.")] if idx==0
              else [fh("3",title="Sandwich Maker",location="London, UK")])
        return httpx.Response(200,json={"data":rows,"meta":{"offset":idx,"total":3}})
    a=run(db,config,respond,"freehire",max_records=2,page_size=5)
    b=run(db,config,respond,"freehire",max_records=2,page_size=5)
    assert offsets == [0,2]
    assert a["run"]["freehire"]["rows_returned"] == 2
    stats=b["benchmark"]["sources"]["freehire"]
    assert stats["unique_eligible"] == 1 and stats["distinct_source_ids"] == 3
    assert stats["apply_links"] == {"aggregator_link":3}
    assert stats["filter_results"]["required_experience_above_limit"] == 1


def test_ignored_freehire_params_do_not_advance_window(tmp_path,config):
    def respond(r):
        if r.url.path.endswith("facets"):
            return httpx.Response(200,json={"data":{"total":1}})
        return httpx.Response(200,json={"data":[fh()],"meta":{"ignored_params":["open_within_days"]}})
    db=tmp_path / "pilot.db"
    assert run(db,config,respond,"freehire")["run"]["freehire"]["status"] == "partial"
    with connect_db(db,read_only=True) as c:
        assert c.execute("SELECT count(*) FROM streams").fetchone() == (0,)


def test_identity_overlap_and_read_only_baseline(tmp_path,config,database):
    f=freehire_record(fh())
    h=headcount_record(hc())
    save_jobs(database,[h.job])
    db=tmp_path / "pilot.db"
    with connect_db(db) as c:
        c.executescript(SCHEMA)
        store_records(c,"freehire",[f,freehire_record(fh("8",title="Risk Analyst",company="Else",
                                                          description="x",apply_url="javascript:foo"))],stamp(NOW))
        store_records(c,"headcount",[h,headcount_record(hc("9",company_id="other",title=known("Data Analyst II"),
                                             employer_name=known("Different employer")))],stamp(NOW))
        b=benchmark(c,[database],load_filter_policy(config),NOW)
    assert b["eligible_in_both_exact"] == 1
    assert b["unique_eligible_union"] == 2
    assert b["sources"]["freehire"]["also_in_baseline_exact"] == 1
    assert b["new_to_baseline_union_conservative"] == 1
    assert b["sources"]["freehire"]["apply_links"]["missing"] == 1
    assert b["baseline_rows_by_source"] == {"headcount":1}


def test_key_missing_and_source_errors_are_distinct_from_zero_results(tmp_path,config):
    def respond(r):
        assert r.url.host == "freehire.me"
        return httpx.Response(503)
    result=run_pilot(tmp_path / "pilot.db",config,[],["freehire","headcount"],None,
                     client=httpx.Client(transport=httpx.MockTransport(respond)),pace=False)
    assert result["run"]["headcount"]["status"] == "key needed"
    assert result["run"]["freehire"]["status"] == "partial"
    assert result["benchmark"]["eligible_in_both_exact"] is None


def test_completed_backfill_advances_to_the_original_high_water_mark(tmp_path, config):
    db = tmp_path / "pilot.db"
    bounds = []
    stage = [0]
    def respond(r):
        if r.url.path.endswith("/count"):
            bounds.append((r.url.params["first_seen_since"], r.url.params["first_seen_until"]))
            if stage[0] == 0 and len(bounds) == 1:
                return cnt(1000)
            return cnt(1, water=NOW - timedelta(minutes=5))
        return headpage([hc()])
    run(db, config, respond, page_size=5)
    stage[0] = 1
    assert run(db, config, respond)["run"]["headcount"]["batches"][0]["status"] == "window complete"
    run(db, config, respond, now=NOW + timedelta(hours=2))
    assert bounds[-1][0] == stamp(NOW - timedelta(hours=6, minutes=5))


def test_concurrent_reads_share_one_monthly_reservation(tmp_path, config):
    from concurrent.futures import ThreadPoolExecutor
    db = tmp_path / "pilot.db"
    pages = []
    def respond(r):
        if r.url.path.endswith("/count"):
            return cnt(1, HEADCOUNT_CAP - 1)
        pages.append(r.url.path)
        return headpage([hc()], used=HEADCOUNT_CAP)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: run(db, config, respond), range(2)))
    assert pages == ["/v1/jobs"]
    assert sorted(r["run"]["headcount"]["status"] for r in results) == ["ok", "partial"]


def test_freehire_window_ceiling_is_recorded_and_fresh_queries_resume(tmp_path, config):
    db = tmp_path / "pilot.db"
    with connect_db(db) as c:
        c.executescript(SCHEMA)
        c.execute("INSERT INTO streams VALUES (?,?,?,?,?,?,?,?)",
                  ("freehire", 'title:"data analyst"', None, stamp(NOW-timedelta(days=30)), stamp(NOW),
                   "10000", 10, 1))
    calls = []
    def respond(r):
        calls.append(r)
        if r.url.path.endswith("facets"):
            return httpx.Response(200, json={"data":{"total":12000}})
        return httpx.Response(200, json={"data":[fh()], "meta":{"offset":0,"total":1}})
    a = run(db, config, respond, "freehire")
    assert len(calls) == 1 and a["historical_gaps"] == {"freehire":1}
    b = run(db, config, respond, "freehire", now=NOW+timedelta(hours=2))
    assert b["run"]["freehire"]["new_ids"] == 1
    assert calls[-1].url.params["offset"] == "0" and calls[-1].url.params["open_within_days"] == "1"


def test_origin_redirect_does_not_receive_secret_and_no_billing_operations(tmp_path,config):
    requests=[]
    def respond(r):
        requests.append(r)
        return httpx.Response(302,headers={"Location":"https://another.example/keys"})
    report=run(tmp_path/"pilot.db",config,respond)
    assert [(r.method,r.url.host,r.url.path) for r in requests] == [("GET","api.headcountlabs.com","/v1/jobs/count")]
    assert "test-key" not in json.dumps(report)


def test_location_and_salary_preserve_unknown_and_crossing_ranges(config):
    from jobagent.db import StoredJob
    from jobagent.pipeline.filters import evaluate_job
    policy=load_filter_policy(config)
    for record, expected in [
        (freehire_record(fh(location="Remote",work_mode="remote",countries=["us"],salary={"min":70000,
                             "max":85000,"currency":"USD","period":"year"})),"eligible"),
        (freehire_record(fh(location="Remote, Canada",work_mode="remote",countries=["us","ca"])),"outside_location"),
        (freehire_record(fh(salary={"max":79000,"currency":"USD","period":"year"})),"salary_below_floor"),
        (headcount_record(hc(description={"state":"source_omitted"})),"eligible")]:
        result=evaluate_job(StoredJob(0,record.job,record.first_seen,False),policy,cutoff=NOW-timedelta(days=30))
        assert result.reason == expected


def test_empty_completed_source_is_measured_and_unknown_title_does_not_block_page(tmp_path, config):
    db = tmp_path / "pilot.db"
    def respond(r):
        if r.url.host == "freehire.me":
            return httpx.Response(200, json={"data": {"total": 0}})
        if r.url.path.endswith("/count"):
            return cnt(2)
        return headpage([hc(title={"state":"source_omitted"}), hc("2")])
    report = run_pilot(db,config,[],["freehire","headcount"],"test-key",
                       client=httpx.Client(transport=httpx.MockTransport(respond)),clock=lambda: NOW,pace=False)
    assert report["benchmark"]["sources"]["freehire"]["unique_eligible"] == 0
    assert report["benchmark"]["eligible_in_both_exact"] == 0
    assert report["benchmark"]["sources"]["headcount"]["filter_results"] == {"missing_title_or_employer":1,"eligible":1}


def test_shared_employer_homepage_does_not_merge_different_jobs(tmp_path,config):
    db = tmp_path / "pilot.db"
    with connect_db(db) as c:
        c.executescript(SCHEMA)
        store_records(c,"freehire",[freehire_record(fh(str(i),title=f"Data Analyst {i}",
                                    external_id=None,apply_url="https://example.com/careers")) for i in range(2)],stamp(NOW))
        b = benchmark(c,[],load_filter_policy(config),NOW)
    assert b["sources"]["freehire"]["apply_links"] == {"generic_page":2}
    assert b["unique_eligible_union"] == 2


def test_budget_uses_reported_remaining_when_used_header_is_absent(tmp_path, config):
    def respond(r):
        if r.url.path.endswith("/count"):
            return httpx.Response(200, json={"count": 1, "snapshot_watermark": stamp(NOW)},
                                  headers={"X-Data-Records-Limit":"100000", "X-Data-Records-Remaining":"10001"})
        return headpage([hc()], used=HEADCOUNT_CAP)
    db = tmp_path / "pilot.db"
    assert run(db, config, respond)["run"]["headcount"]["new_ids"] == 1
    assert run(db, config, respond)["run"]["headcount"]["status"] == "partial"


@pytest.mark.parametrize("source", ["headcount", "freehire"])
def test_scheduled_http_ceiling_survives_multiple_calls_and_replayed_rows(tmp_path, source):
    db = tmp_path / "pilot.db"
    paths = []
    def respond(r):
        paths.append(r.url.path)
        if r.url.path.endswith("/count"):
            return cnt(1)
        if r.url.path.endswith("/facets"):
            return httpx.Response(200, json={"data": {"total": 1}})
        if source == "headcount":
            return headpage([hc()], used=1)
        return httpx.Response(200, json={"meta": {"offset": 0, "total": 1}, "data": [fh()]})
    for i in range(4):
        result = run(db, BASE, respond, source, night="2026-12-10", request_limit=8)["run"][source]
        assert result["status"] == "ok" and result["requests_tonight"] == (i+1)*2
        assert result["new_ids"] == (i == 0)
    result = run(db, BASE, respond, source, night="2026-12-10", request_limit=8)["run"][source]
    assert result["deferred"] and len(paths) == 8
    if source == "headcount":
        with connect_db(db, read_only=True) as conn:
            assert conn.execute("SELECT used FROM usage").fetchone() == (4,)
    following = run(db, BASE, respond, source, night="2026-12-11", request_limit=8)["run"][source]
    assert following["requests_tonight"] == 2 and len(paths) == 10


def test_recent_groups_rotate_without_adding_unapproved_phrases():
    cfg = json.loads(BASE.read_text())
    day = NOW.date()
    first = priority_search(cfg, day, "freehire")
    other = priority_search(cfg, day, "headcount")
    assert first == 'title:"product analyst" OR title:"product analytics" OR title:"growth analyst" OR title:"decision scientist"'
    assert "pricing" not in other and len(other) <= 200
    assert first.replace("title:", "") != other
    assert first.replace("title:", "") == priority_search(cfg, day + timedelta(days=1), "headcount")
    cfg["discovery_fallback"]["priority_titles"] = [["data analyst", "unapproved example"]]
    assert priority_search(cfg, day, "headcount") == '"data analyst"'
    cfg["discovery_fallback"]["priority_titles"] = [["analyst"] * 6]
    with pytest.raises(ValueError, match="priority group"):
        priority_search(cfg, day, "headcount")


@pytest.mark.parametrize("source", ["headcount", "freehire"])
def test_recent_sample_is_bounded_resumable_and_independent_of_regular_pagination(tmp_path, source):
    db = tmp_path / "pilot.db"
    priority = priority_search(json.loads(BASE.read_text()), NOW.date(), source)
    params = []
    def respond(r):
        query = r.url.params
        params.append(query)
        if query.get("q", query.get("title_advanced")) != priority:
            return cnt(0) if source == "headcount" else httpx.Response(200, json={"data": {"total": 0}})
        if r.url.path.endswith("/count"):
            return cnt(200)
        if r.url.path.endswith("/facets"):
            return httpx.Response(200, json={"data": {"total": 200}})
        assert query["limit"] == "100"
        if source == "headcount":
            assert "cursor" not in query
            return headpage([hc(i) for i in range(100)], cursor="another", used=100)
        assert query["offset"] == "0"
        return httpx.Response(200, json={"meta": {"offset": 0, "total": 200}, "data": [fh(i) for i in range(100)]})

    def page(now=NOW):
        return run(db, BASE, respond, source, now=now, night=now.date().isoformat(),
                   request_limit=4, page_size=100, max_records=100, priority=priority)["run"][source]

    first = page()
    assert first["requests_tonight"] == 2 and first["new_ids"] == 100
    sample = first["batches"][0]
    assert sample["status"] == "recent sample" and sample["truncated"]
    assert sample["first_seen_from"] == stamp(NOW - timedelta(days=3))
    assert params[0].get("q", params[0].get("title_advanced")) == priority
    second = page()
    assert second["requests_tonight"] == 3 and second["batches"][0]["query"] != priority
    assert page()["deferred"] and len(params) == 3
    with connect_db(db, read_only=True) as c:
        assert c.execute("SELECT query FROM streams").fetchall() == [(second["batches"][0]["query"],)]
    later = page(NOW + timedelta(days=2))
    assert later["batches"][0]["first_seen_from"] == stamp(NOW - timedelta(hours=6))
    assert later["new_ids"] == 0 and later["requests_tonight"] == 2


def test_larger_recent_pages_still_reserve_before_fetching(tmp_path):
    def respond(r):
        assert r.url.path.endswith("/count")
        return cnt(300, used=HEADCOUNT_CAP - 99)
    data = run(tmp_path / "pilot.db", BASE, respond, night=NOW.date().isoformat(), page_size=100,
               priority=priority_search(json.loads(BASE.read_text()), NOW.date(), "headcount"))["run"]["headcount"]
    assert data["requests_tonight"] == 1 and data["deferred"] and data["new_ids"] == 0


@pytest.mark.parametrize("source", ["freehire", "headcount"])
def test_upgrading_a_live_ten_row_stream_preserves_position_and_request_budget(tmp_path, config, source):
    path = tmp_path / "pilot.db"
    first = stamp(NOW - timedelta(days=7))
    until = stamp(NOW - timedelta(days=1))
    cursor = "10" if source == "freehire" else "saved-page"
    with connect_db(path) as c:
        c.executescript(SCHEMA)
        c.execute("DROP TABLE recent_samples")
        c.execute("INSERT INTO streams VALUES(?,?,NULL,?,?,?,10,1)",
                  (source, getattr(search_pairs(config)[0], source), first, until, cursor))
        c.execute("INSERT INTO nightly_usage VALUES(?,?,6,0)", (NOW.date().isoformat(), source))
    def respond(r):
        p = r.url.params
        if source == "headcount":
            assert (p["first_seen_since"], p["first_seen_until"]) == (first, until)
            if r.url.path.endswith("/count"):
                return cnt(120)
            assert p["cursor"] == cursor and p["limit"] == "10"
            return headpage([hc()], used=1)
        if r.url.path.endswith("/facets"):
            return httpx.Response(200, json={"data": {"total": 11}})
        assert p["offset"] == cursor and p["limit"] == "100"
        return httpx.Response(200, json={"meta": {"offset": 10, "total": 11}, "data": [fh()]})
    stats = run(path, config, respond, source, night=NOW.date().isoformat(), page_size=100)["run"][source]
    assert stats["requests_tonight"] == 8 and stats["new_ids"] == 1
    assert stats["batches"][0]["status"] == "window complete"
