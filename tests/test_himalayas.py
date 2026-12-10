import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from jobagent.cli import main
from jobagent.db import connect_db, database_counts, read_stored_jobs, save_job_score, save_jobs
from jobagent.discord_bot import _pick_embed
from jobagent.pipeline.fetch import FetchResult
from jobagent.pipeline.filters import filter_database, load_filter_policy
from jobagent.pipeline.normalize import normalize_posting
from jobagent.pipeline.selection import read_daily_picks, select_daily
from jobagent.scheduler import Pipeline
from jobagent.sources.boards import Board
from jobagent.sources.common import PublicBoardClient, RawPosting
from jobagent.sources.himalayas import DAILY_REQUESTS, HimalayasFeed, collect, feeds_for, next_page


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
    assert len(picked) == 1 and "Himalayas" in _pick_embed(picked[0],"test").description
    later = now+timedelta(hours=2)
    assert not read_daily_picks(database,cfg,now=later)[0].picks
    assert not select_daily(database,cfg,set(),now=later).picks
    assert filter_database(database,load_filter_policy(cfg),now=later,include_scored=True)[1].reason == "closed"


def test_cli_and_nightly_source_configuration(sample_data, database, monkeypatch, capsys):
    cfg = sample_data.parent / "config.yaml"
    assert all(feeds_for(cfg,DAY+timedelta(days=i))[0].phrases[0] == "data analyst" for i in range(7))
    assert len({feeds_for(cfg,DAY+timedelta(days=i))[0].phrases[1] for i in range(7)}) == 7
    calls = []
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
