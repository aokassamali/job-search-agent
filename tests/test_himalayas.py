import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
import json
from zoneinfo import ZoneInfo

import httpx
import pytest

from jobagent.cli import main
from jobagent.db import connect_db, database_counts, read_stored_jobs, save_job_score, save_jobs
from jobagent.pipeline import availability
from jobagent.pipeline.fetch import FetchResult
from jobagent.pipeline.filters import filter_database, load_filter_policy
from jobagent.pipeline.normalize import normalize_posting
from jobagent.pipeline.selection import read_daily_picks, select_daily
from jobagent.scheduler import Pipeline
from jobagent.sources.boards import Board
from jobagent.sources.common import PublicBoardClient, RawPosting
from jobagent.sources.himalayas import DAILY_REQUESTS, HimalayasFeed, _parse_job, _store_page, collect, feeds_for, next_page


PROBE = availability.probe
DAY = date(2026, 12, 10)
ZONE = ZoneInfo("America/Los_Angeles")
FEED = HimalayasFeed(DAY, ZONE, ("data analyst",))


def posting(i, **changes):
    return {"guid": f"https://himalayas.app/companies/example/jobs/role-{i}", "title": "Data Analyst",
            "companyName": f"Company {i}", "description": "<p>Analyze experiments in SQL.</p>",
            "pubDate": int(datetime(2026, 12, 9, tzinfo=UTC).timestamp()), "expiryDate": None,
            "locationRestrictions": ["United States"], "timezoneRestrictions": [-8], **changes}


def page(number, items, total=1000):
    return {"limit":20, "offset": (number-1)*20, "totalCount":total, "jobs":items}


def listed(i, **changes):
    item = posting(i)
    item["applicationLink"] = item["guid"] + "?utm_source=api"
    return {**item, **changes}


def test_himalayas_country_codes_are_not_us_states(sample_data):
    policy = load_filter_policy(sample_data.parent / "config.yaml")
    _, job = _parse_job(posting(1, locationRestrictions=["CA"], description="US employees receive USD $96,000."))
    assert policy.location_status(job.location, job.raw_text) == "outside"


def test_guid_deduplicates_without_stripping_source_attribution(database):
    item = listed(1)
    assert _store_page(database, str(DAY), "analytics", 1, page(1, [item])) == (1, 1)
    assert _store_page(database, str(DAY), "data", 1, page(1, [item])) == (1, 0)
    with connect_db(database) as db:
        assert db.execute("SELECT guid,url FROM himalayas_listings JOIN jobs ON jobs.id=job_id").fetchall() == [
            (item["guid"], item["applicationLink"])
        ]


@pytest.mark.parametrize(("code", "body", "expected"), [
    (200, {"job": listed(1)}, "active"),
    (200, {"job": listed(2)}, "unverified"),
    (200, {"job": listed(1, title="Account Executive")}, "unverified"),
    (200, {"job": listed(1, applicationLink="https://other.example/apply")}, "unverified"),
    (200, {"job": listed(1, applicationLink=listed(2)["applicationLink"])}, "unverified"),
    (200, {"job": posting(1)}, "unverified"),
    (200, {"job": listed(1, expiryDate=20)}, "closed"),
    (200, {"job": listed(1, expiryDate="tomorrow")}, "unverified"),
    (200, {"job": listed(1, pubDate=4102444800)}, "unverified"),
    (200, {"job": None}, "unverified"),
    (200, "<h1>Data Analyst</h1><button>Apply</button>", "unverified"),
    (410, {}, "closed"),
    (404, {}, "unverified"),
    (403, {}, "unverified"),
    (429, {}, "unverified"),
    (503, {}, "unverified"),
])
def test_single_job_api_matches_exact_identity_deadline_and_application_link(code, body, expected):
    log = []
    def get(url):
        log.append(url)
        return code, {"retry-after": "7200"}, body if isinstance(body, str) else json.dumps(body)

    stamp = datetime(2026, 12, 10, tzinfo=UTC).timestamp()
    result = PROBE(listed(1)["applicationLink"], "Data Analyst", stamp, fetch=get)
    assert log == ["https://himalayas.app/jobs/api/companies/example/jobs/role-1"]
    assert result.status == expected
    if code == 429:
        assert result.retry_after > datetime.now(UTC).timestamp() + 7100
    if expected == "active":
        assert result.destination == listed(1)["applicationLink"]


def test_legacy_403_recovers_in_preview_without_rescoring_or_consuming_a_pick(database, sample_data, monkeypatch, capsys):
    now = datetime.now(UTC)
    stamp = int(now.timestamp())
    item = listed(1, pubDate=stamp - 300, expiryDate=stamp + 600)
    guid, job = _parse_job(item)
    assert save_jobs(database, [replace(job, url=guid)]) == 1
    assert save_job_score(database, 1, "fixture", dict(track="da", fit=8, work_alignment=7, work_mode="remote",
                          years_required=None, reason="fixture", evidence=[], flags=[], assessment={"criteria_version": 2}))
    with connect_db(database) as db:
        db.execute("INSERT INTO himalayas_listings VALUES (?,1)", (guid,))
        db.execute("INSERT INTO job_availability VALUES(1,?,'unverified','HTTP 403',?,?,?,NULL)",
                   (guid, guid, stamp - 60, stamp + 3540))
        original = db.execute("SELECT * FROM job_scores").fetchall()
    calls = []
    def lookup(client, endpoint):
        calls.append(endpoint)
        return 200, {}, json.dumps({"job": {**item, "pubDate": stamp - 10}})

    monkeypatch.setattr(availability, "probe", PROBE)
    monkeypatch.setattr(availability, "_get", lookup)
    monkeypatch.setattr("jobagent.cli.triage_database", lambda *a, **k: pytest.fail("inference"))
    config = sample_data.parent / "config.yaml"
    args = ["--data-dir", str(database.parent), "verify-matches", "--config", str(config)]
    assert main(args) == main(args) == 0
    report = capsys.readouterr().out
    assert "1 job (1 unconfirmed) available" in report and "Source: Himalayas · " + item["applicationLink"] in report
    with connect_db(database) as db:
        assert db.execute("SELECT * FROM job_scores").fetchall() == original
        assert db.execute("SELECT posted_at FROM jobs").fetchone() == (job.posted_at,)
        assert db.execute("SELECT * FROM picks").fetchall() == []
        assert db.execute("SELECT * FROM shortlist_reviews").fetchall() == []
        assert db.execute("SELECT status,url,retry_after FROM job_availability").fetchone() == (
            "active", item["applicationLink"], stamp + 600)
    picks = select_daily(database, config, set(), now=now).picks
    assert len(picks) == 1 and picks[0].url == item["applicationLink"]
    assert picks[0].source == "himalayas" and "date unconfirmed" in picks[0].age_label
    assert "feed update at discovery" in report
    assert calls == ["https://himalayas.app/jobs/api/companies/example/jobs/role-1"]


def test_api_denial_is_cached_and_changed_conditions_cannot_take_a_rank(database, sample_data, monkeypatch, capsys):
    now = int(datetime.now(UTC).timestamp())
    records = [listed(i, title=f"Data Analyst {i}", pubDate=now - i) for i in range(1, 7)]
    _store_page(database, str(DAY), "analytics", 1, page(1, records))
    for i in range(1, 7):
        assert save_job_score(database, i, "fixture", dict(track="da", fit=6 if i==6 else 8, work_alignment=7,
                              work_mode="remote", years_required=None, reason="fixture", evidence=[], flags=[]))
    records[1]["locationRestrictions"] = ["Canada"]
    records[2].update(minSalary=50000, maxSalary=60000, currency="USD")
    records[3]["description"] = "Requires a PhD."
    calls = []
    def lookup(client, endpoint):
        i = int(endpoint.rsplit("-", 1)[1])
        calls.append(i)
        return (403, {}, "") if i == 1 else (200, {}, json.dumps({"job": records[i-1]}))

    monkeypatch.setattr(availability, "probe", PROBE)
    monkeypatch.setattr(availability, "_get", lookup)
    args = ["--data-dir", str(database.parent), "verify-matches", "--config", str(sample_data.parent / "config.yaml")]
    assert main(args) == main(args) == 0
    report = capsys.readouterr().out
    assert "#1 · excluded · last link check unverified (HTTP 403)" in report
    assert "Himalayas posting changed" in report
    assert "1 job (1 unconfirmed) available" in report and records[4]["applicationLink"] in report
    assert calls == [1, 2, 3, 4, 5]


def test_thousand_results_resume_after_restart_and_a_cached_replay_is_free(database, sample_data, capsys):
    calls = []
    def respond(request):
        q = request.url.params
        p = int(q["page"])
        assert q["q"] == "data analyst" and q["country"] == "US" and q["sort"] == "recent"
        assert "jobagent/" in request.headers["User-Agent"]
        calls.append(p)
        start = (p-1)*20
        return httpx.Response(200, json=page(p, [posting(i) for i in range(start, min(1000, start+20))]))

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        for offset in range(50):
            day = DAY + timedelta(days=offset)
            feed = replace(FEED, day=day)
            client = PublicBoardClient(http, interval_seconds=0)
            result = collect(database, feed, client, request_day=day)
            assert result.error is None and result.pages == 2
            assert result.inserted == (40 if offset == 0 else 0 if offset == 49 else 20)
            repeat = collect(database, feed, client, request_day=day)
            assert repeat.fetched == repeat.pages == 0
        assert calls == [p for backfill in range(2,52) for p in (1,backfill)]
    with connect_db(database, read_only=True) as conn:
        assert next_page(conn, FEED.phrases[0], day.isoformat()) == 2
        assert conn.execute("SELECT COUNT(*) FROM himalayas_hits").fetchone()[0] == 1000
        assert conn.execute("SELECT MAX(requests) FROM himalayas_usage").fetchone()[0] == 2
    assert database_counts(database)["jobs"] == 1000
    assert main(["--data-dir",str(database.parent),"coverage","--config",str(sample_data.parent/"config.yaml"),
                 "--phrase","Data Analyst"]) == 0
    shown = capsys.readouterr().out
    assert "pages 1, 51 · 0 new IDs, 20 repeats" in shown and "1000 distinct IDs" in shown
    assert "reached an empty page" in shown


def test_shift_short_pages_and_failed_checkpoint_do_not_lose_seen_jobs(database, sample_data, capsys):
    day = DAY
    calls = []
    def respond(req):
        p = int(req.url.params["page"])
        calls.append(p)
        if day == DAY and p == 2 and calls.count(2) == 1:
            return httpx.Response(200, json=page(2,[posting(2),posting(3,description="")], total=1))
        ids = ({1:[0,1],2:[2,3]} if day == DAY else {1:[5,0],3:[3,4]})[p]
        return httpx.Response(200, json=page(p,[posting(i) for i in ids],total=1))
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        client = PublicBoardClient(http, interval_seconds=0)
        fail = collect(database, FEED, client, request_day=day)
        assert fail.error and database_counts(database)["jobs"] == 2
        with connect_db(database, read_only=True) as conn:
            assert next_page(conn, "data analyst", day.isoformat()) == 2
        assert collect(database, FEED, client, request_day=day).inserted == 2
        day += timedelta(days=1)
        result = collect(database, replace(FEED, day=day), client, request_day=day)
        assert (result.fetched,result.inserted,result.pages) == (4,2,2)
    assert calls == [1,2,2,1,3]
    assert main(["--data-dir",str(database.parent),"coverage","--config",str(sample_data.parent/"config.yaml")]) == 0
    assert "pages 1, 3 · 2 new IDs, 2 repeats · next backfill page 4" in capsys.readouterr().out


def test_per_calendar_day_cap_applies_to_retries_and_catchup(database):
    calls = []
    def respond(req):
        calls.append(req)
        return httpx.Response(503)
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        client = PublicBoardClient(http, interval_seconds=0)
        for i in range(6):
            feed = replace(FEED, day=DAY - timedelta(days=i), phrases=("data analyst","data scientist"))
            result = collect(database, feed, client, request_day=DAY)
        assert result.deferred and len(calls) == DAILY_REQUESTS == 4
    with connect_db(database, read_only=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM himalayas_pages").fetchone() == (0,)


def test_rate_limit_and_wrong_page_preserve_cursor(database):
    issued = []
    def respond(req):
        p = int(req.url.params["page"])
        issued.append(p)
        if issued == [1,2,2]:
            return httpx.Response(429, headers={"Retry-After":"3600"})
        return httpx.Response(200, json=page(1,[posting(1)]))
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        client = PublicBoardClient(http, interval_seconds=0)
        assert "offset" in collect(database, FEED, client, request_day=DAY).error
        assert "429" in collect(database, FEED, client, request_day=DAY).error
        assert "rate limited" in collect(database, replace(FEED,day=DAY+timedelta(days=1)), client, request_day=DAY).error
    assert issued == [1,2,2]


def test_ids_survive_overlapping_terms_and_title_collisions_expiry_and_attribution(database, sample_data):
    now = datetime.now(ZONE).replace(hour=10, minute=0, second=0, microsecond=0).astimezone(UTC)
    expiry = int((now+timedelta(hours=1)).timestamp())
    def respond(req):
        p = int(req.url.params["page"])
        common = dict(title="Data Analyst", companyName="Same co", pubDate=int(now.timestamp()))
        jobs = [posting(1, **common), posting(2, **common, expiryDate=expiry),
                posting(3, **common, timezoneRestrictions=[-5]), posting(4, **common, locationRestrictions=["Canada"])]
        return httpx.Response(200, json=page(p, jobs if p==1 else []))
    board = normalize_posting(Board("Same co","ashby","same"),RawPosting("Data Analyst","https://jobs.ashbyhq.com/same/a",
             "Analyze experiments in SQL.",("Remote, United States",), now.isoformat()))
    assert save_jobs(database,[board]) == 1
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        feed = replace(FEED, phrases=("data analyst","data science"))
        assert collect(database, feed, PublicBoardClient(http,interval_seconds=0),request_day=DAY).inserted == 3
    assert [r.posting.company for r in read_stored_jobs(database)] == ["Same co"] * 4
    cfg = sample_data.parent / "config.yaml"
    decisions = filter_database(database, load_filter_policy(cfg), now=now)
    assert {d.job.id for d in decisions if d.eligible} == {1,2}
    assert save_job_score(database,2,"fixture",{"track":"da","fit":9,"work_alignment":7,"work_mode":"remote",
                         "years_required":None,"reason":"Analytics.","evidence":[],"flags":[]})
    picked = select_daily(database,cfg,set(),now=now).picks
    assert len(picked) == 1 and picked[0].source == "himalayas"
    later = now+timedelta(hours=2)
    assert not read_daily_picks(database,cfg,now=later)[0].picks
    assert not select_daily(database,cfg,set(),now=later).picks
    assert filter_database(database,load_filter_policy(cfg),now=later,include_scored=True)[1].reason == "closed"


def test_cli_and_nightly_source_configuration(sample_data, database, monkeypatch, capsys):
    cfg = sample_data.parent / "config.yaml"
    assert all(feeds_for(cfg,DAY+timedelta(days=i))[0].phrases[0] == "data analyst" for i in range(7))
    assert len({feeds_for(cfg,DAY+timedelta(days=i))[0].phrases[1] for i in range(7)}) == 7
    calls = []
    elapsed = 0
    def sleep(seconds):
        nonlocal elapsed
        elapsed += seconds
    monkeypatch.setattr("jobagent.sources.common.time.monotonic", lambda: elapsed)
    monkeypatch.setattr("jobagent.sources.common.time.sleep", sleep)
    def respond(req):
        calls.append(req)
        assert req.url.host == "himalayas.app"
        return httpx.Response(200,json=page(1,[]))
    original = httpx.Client
    monkeypatch.setattr("jobagent.pipeline.fetch.httpx.Client",
                        lambda **kw: original(transport=httpx.MockTransport(respond), **kw))
    args = ["--data-dir", str(database.parent), "fetch","--source","himalayas","--config",str(cfg)]
    assert main(args) == main(args) == 0
    assert len(calls) == 2 and "downloaded 0 pages" in capsys.readouterr().out
    assert elapsed == 1


def test_scheduled_run_reports_completed_manual_pages(database, sample_data, monkeypatch):
    config = sample_data.parent / "config.yaml"
    feed = feeds_for(config, DAY)[0]
    def respond(req):
        page_number = int(req.url.params["page"])
        items = [posting(req.url.params["q"].replace(" ", "-"))] if page_number == 1 else []
        return httpx.Response(200, json=page(page_number, items))
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        counts = collect(database, feed, PublicBoardClient(http, interval_seconds=0), request_day=DAY)
        assert counts.pages == 4 and counts.inserted == 2
    monkeypatch.setattr("jobagent.scheduler.fetch_sources", lambda db, feeds: [FetchResult(f) for f in feeds])
    pipeline = Pipeline(database, config, [], sample_data / "master_resume.yaml")
    result = asyncio.run(pipeline.fetch({}, DAY))
    source = result.counts["sources"][feed.key]
    assert (source["pages"], source["fetched"], source["inserted"]) == (4, 2, 2)


def test_known_older_opening_overrules_recent_update_and_active_cache(database, sample_data, monkeypatch, capsys):
    now = datetime.now(UTC)
    old = (now - timedelta(days=104)).date().isoformat()
    stamp = int(now.timestamp())
    items = [listed(i, title=f"Data Analyst {i}", pubDate=stamp - i * 300, expiryDate=stamp + 3600) for i in (1, 2)]
    _store_page(database, str(DAY), "analyst", 1, page(1, items))
    for i in (1, 2):
        assert save_job_score(database, i, "fixture", dict(track="da", fit=8, work_alignment=7, work_mode="remote",
                              years_required=None, reason="fixture", evidence=[], flags=[]))
    with connect_db(database) as db:
        db.execute("INSERT INTO job_availability SELECT id,url,'active','fixture',url,?,?,NULL FROM jobs",
                   (stamp - 60, stamp + 600))
        scores = db.execute("SELECT * FROM job_scores").fetchall()
    monkeypatch.setattr(availability, "probe", lambda *a: pytest.fail("unexpected network request"))
    args = ["--data-dir", str(database.parent)]
    preview = args + ["verify-matches", "--config", str(sample_data.parent / "config.yaml")]
    assert main(preview) == 0
    assert "2 jobs (2 unconfirmed)" in capsys.readouterr().out
    correct = args + ["record-opening"]
    assert main(correct + [items[0]["guid"], old]) == 0
    assert main(correct + [items[0]["applicationLink"], old]) == 0
    assert main(correct + [items[0]["guid"], now.date().isoformat()]) == 1
    assert main(correct + [listed(3)["guid"], old]) == 1
    assert main(correct + ["https://example.org/jobs/role-1", old]) == 1
    # A feed refresh cannot undo the correction or consume a slot for the old listing.
    _store_page(database, str(DAY), "analytics", 1, page(1, [{**items[0], "pubDate": stamp}]))
    capsys.readouterr()
    assert main(preview) == 0
    report = capsys.readouterr().out
    assert "1 job (1 unconfirmed) available" in report and items[1]["applicationLink"] in report
    assert items[0]["applicationLink"] not in report
    with connect_db(database) as db:
        assert db.execute("SELECT posted_at FROM jobs WHERE id=1").fetchone() == (old,)
        assert db.execute("SELECT * FROM job_scores").fetchall() == scores
        assert db.execute("SELECT * FROM picks").fetchall() == []
        assert db.execute("SELECT * FROM feedback").fetchall() == []
        assert db.execute("SELECT status FROM job_availability WHERE job_id=1").fetchone() == ("active",)
