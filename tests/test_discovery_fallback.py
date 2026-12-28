import asyncio
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
import json
import sqlite3
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest

from jobagent import applications
from jobagent.db import connect_db, initialize_db, save_jobs, save_job_score
from jobagent.pipeline.discovery import import_cached
from jobagent.pipeline.fetch import FetchResult
from jobagent.pipeline.source_pilot import HEADCOUNT_CAP, SCHEMA, run_pilot, store_records
from jobagent.pipeline import filters, selection, triage
from jobagent.scheduler import Night, Pipeline, read_stages, scoring_summary
from jobagent.sources.boards import Board
from jobagent.sources.pilot_feeds import freehire_record, stamp


ZONE = ZoneInfo("America/Los_Angeles")
DAY = datetime.now(ZONE).date()
NOW = datetime.combine(DAY, time(2), ZONE).astimezone(UTC)


def free_row(name, **changes):
    row = {"public_slug": name, "external_id": name, "source": "greenhouse",
           "company": name, "title": f"Data Analyst {name}", "location": "Chicago, IL",
           "apply_url": f"https://freehire.me/api/v1/go/{name}",
           "description": "Analyze product metrics and report forecasts. Two years of experience.",
           "posted_at": stamp(NOW), "created_at": stamp(NOW)}
    return {**row, **changes}


def head_row(name):
    def known(value):
        return {"state": "known", "value": value}
    return {"job_id": name, "title": known(f"Data Analyst {name}"), "employer_name": known(name),
            "description": known("Forecast product adoption with our analytics team."),
            "locations": [known({"city": "Boston", "region": "US-MA", "country": "US"})],
            "job_first_seen_at": stamp(NOW), "postings": [{"source": "greenhouse", "posting_status": "listed",
                "source_posting_id": "124", "source_posted_at": stamp(NOW),
                "application_url": known(f"https://boards.greenhouse.io/{name}/jobs/124")}]}


def score_for(company):
    return {"track": "da", "work_mode": "hybrid", "years_required": None,
            "fit": 6 if company == "weak-fit" else 8, "work_alignment": 5 if company == "weak-work" else 8,
            "reason": "Analyst experience", "evidence": ["Forecast product adoption"], "flags": []}


def save_cached(pipeline, *rows):
    with connect_db(pipeline.db.with_name("source-pilot.db")) as db:
        db.executescript(SCHEMA)
        store_records(db, "freehire", [freehire_record(row) for row in rows], stamp(NOW))


def add_local(pipeline, name, *, scored):
    job = replace(freehire_record(free_row(name)).job, source="greenhouse",
                  url=f"https://boards.greenhouse.io/{name}/jobs/100")
    save_jobs(pipeline.db, [job])
    if scored:
        with connect_db(pipeline.db, read_only=True) as db:
            job_id, = db.execute("SELECT id FROM jobs WHERE company=?", (name,)).fetchone()
        save_job_score(pipeline.db, job_id, "fixture", score_for(name))


@pytest.fixture
def agent(database, sample_data, monkeypatch):
    cfg = json.loads((sample_data.parent / "config.yaml").read_text())
    cfg["hiringcafe"] = cfg["himalayas"] = {"enabled": False}
    for track in cfg["tracks"].values():
        track["title_query"] = '"data analyst"'
    config = database.with_name("config.yaml")
    config.write_text(json.dumps(cfg))
    pipe = Pipeline(database, config, [Board("Example", "lever", "example")], sample_data / "master_resume.yaml")
    events = []
    monkeypatch.setattr("jobagent.scheduler.nemotron.worker", lambda _: nullcontext(object()))
    def assess(model, item, profile, rubrics, progress=None):
        assert profile.facts
        company = item.job.posting.company
        events.append("score " + company)
        return score_for(company)
    monkeypatch.setattr("jobagent.pipeline.triage._score_job", assess)
    def primary(db, boards):
        events.append("primary")
        return [FetchResult(b) for b in boards]
    monkeypatch.setattr("jobagent.scheduler.fetch_sources", primary)
    monkeypatch.setenv("HEADCOUNT_LABS_API_KEY", "fixture-read-key")
    return pipe, events


def wire_sources(monkeypatch, events, free, head, *, used=0, free_error=None):
    def http(request):
        path = request.url.path
        if request.url.host == "freehire.me":
            assert "Authorization" not in request.headers
            assert "title:" in request.url.params["q"]
            events.append("freehire " + path.rsplit("/", 1)[-1])
            if free_error:
                return httpx.Response(free_error)
            if path.endswith("/facets"):
                return httpx.Response(200, json={"data": {"total": len(free)}})
            return httpx.Response(200, json={"data": free, "meta": {"offset": 0, "total": len(free)}})
        assert request.url.host == "api.headcountlabs.com" and request.headers["Authorization"] == "Bearer fixture-read-key"
        assert request.url.params["title_advanced"] == '"data analyst"' and "first_seen_since" in request.url.params
        events.append("headcount " + path.rsplit("/", 1)[-1])
        if path.endswith("/count"):
            return httpx.Response(200, json={"count": len(head), "snapshot_watermark": stamp(NOW)},
                                  headers={"X-Data-Records-Used": str(used)})
        return httpx.Response(200, json={"data": head,"next_cursor": None},
                              headers={"X-Data-Records-Charged":str(len(head)), "X-Data-Records-Used":str(used + len(head))})
    def collect(*args, **kwargs):
        return run_pilot(*args, **kwargs, client=httpx.Client(transport=httpx.MockTransport(http)),
                         clock=lambda: NOW, pace=False)
    monkeypatch.setattr("jobagent.pipeline.discovery.run_pilot", collect)


def tick(pipe, when=NOW, deliver=None):
    return asyncio.run(pipe.tick(deliver or AsyncMock(return_value=0), clock=lambda: when))


def test_empty_minutes_reuse_only_this_ticks_posting_checks(agent, monkeypatch):
    pipe, events = agent
    wire_sources(monkeypatch, events, [], [])
    for name in ("Skip", "Apply", "Expire", "Block", "Stay"):
        add_local(pipe, name, scored=True)
    with connect_db(pipe.db) as db:
        db.execute("UPDATE job_scores SET fit=5")
    assert tick(pipe)
    calls, blocks = [], []
    content, block = filters._check_content, selection.selection_block

    def screen(posting, *args):
        calls.append(posting.company)
        return content(posting, *args)

    def credential(*args):
        blocks.append(1)
        return block(*args)

    monkeypatch.setattr(filters, "_check_content", screen)
    monkeypatch.setattr(selection, "selection_block", credential)
    for minute in (1, 2):
        calls.clear()
        blocks.clear()
        assert tick(pipe, NOW + timedelta(minutes=minute))
        assert sorted(calls) == ["Apply", "Block", "Expire", "Skip", "Stay"]
        assert len(blocks) == 1  # All five have identical text and assessments.

    with connect_db(pipe.db) as db:
        db.execute("INSERT INTO feedback(job_id,action) VALUES(1,'skip')")
        db.execute("UPDATE jobs SET expires_at=? WHERE id=3", (NOW.timestamp()+150,))
        db.execute("UPDATE job_scores SET fit=8 WHERE job_id!=5")
    applications.log_links(pipe.db, "https://boards.greenhouse.io/Apply/jobs/100", now=NOW)
    pipe.db.with_name("excluded_employers.json").write_text(json.dumps({"groups": [
        dict(name="Test", names=["Block"], contains=[], phrases=[])]}))
    add_local(pipe, "New", scored=True)
    calls.clear()
    assert tick(pipe, NOW + timedelta(minutes=3))
    assert sorted(calls) == ["New", "Stay"]
    with connect_db(pipe.db) as db:
        assert db.execute("SELECT job_id FROM picks").fetchall() == [(6,)]


def test_one_server_for_local_and_multiple_pages_released_before_board_fetch(agent, monkeypatch):
    pipe, events = agent
    @contextmanager
    def server(_):
        events.append("start")
        try:
            yield object()
        finally:
            events.append("stop")
    monkeypatch.setattr("jobagent.scheduler.nemotron.worker", server)
    add_local(pipe, "weak-fit", scored=False)
    wire_sources(monkeypatch, events, [free_row("weak-work")], [head_row("match")])
    assert tick(pipe)
    assert events == ["start", "score weak-fit", "freehire facets", "freehire search", "score weak-work",
                      "headcount count", "headcount jobs", "score match", "stop", "primary"]
    stages = read_stages(pipe.db, DAY)
    assert stages["fallback"].counts["calls"] == 4
    assert stages["fallback"].counts["scoring_ms"] >= 0 and stages["local"].counts["scoring_ms"] >= 0


def test_finish_entire_fresh_tier_even_with_three_passes(agent, monkeypatch):
    pipe, events = agent
    for name in ("slow", "weak-fit", "third", "fourth", "excess"):
        add_local(pipe, name, scored=False)
    monkeypatch.setattr("jobagent.scheduler.fetch_one_page", lambda *a: pytest.fail("unnecessary request"))
    assert tick(pipe)
    assert sorted(events) == ["primary", "score excess", "score fourth", "score slow", "score third", "score weak-fit"]
    assert read_stages(pipe.db, DAY)["select"].counts["picks"] == 3


def test_nightly_page_reaches_suitable_roles_after_first_ten_rows(agent, monkeypatch):
    pipe, events = agent
    rows = [free_row(f"outside-{n}", location="Toronto, Canada") for n in range(10)]
    rows.extend(free_row(f"match-{n}") for n in range(3))
    wire_sources(monkeypatch, events, rows, [])
    assert tick(pipe)
    assert events[:2] == ["freehire facets", "freehire search"]
    assert sorted(events[2:]) == ["primary", "score match-0", "score match-1", "score match-2"]
    stages = read_stages(pipe.db, DAY)
    assert stages["select"].counts["picks"] == 3
    assert stages["fallback"].counts["providers"]["freehire"]["rows"] == 13
    assert "13 rows" in stages["health"].counts["summary"]


def test_default_recent_search_reports_eligible_yield_and_stops_early(agent, monkeypatch, sample_data):
    pipe, events = agent
    config = json.loads(pipe.config.read_text())
    config["tracks"] = json.loads((sample_data.parent / "config.yaml").read_text())["tracks"]
    pipe.config.write_text(json.dumps(config))
    pipe = Pipeline(pipe.db, pipe.config, [Board("Example", "lever", "example")], sample_data / "master_resume.yaml")
    rows = [free_row("outside", location="Toronto, Canada")] + [free_row(f"pass-{n}") for n in range(3)]
    wire_sources(monkeypatch, events, rows, [])
    assert tick(pipe)
    stages = read_stages(pipe.db, DAY)
    entry = stages["fallback"].counts["providers"]["freehire"]
    assert (entry["requests"], entry["recent_rows"], entry["recent_imported"]) == (2, 4, 3)
    assert "recent search contributed 3 from 4" in stages["health"].counts["summary"]
    assert stages["select"].counts["picks"] == 3 and all("headcount" not in e for e in events)


def test_three_local_including_pilot_cache_skip_fallback_and_post_once(agent, monkeypatch):
    pipe, events = agent
    add_local(pipe, "cached-one", scored=True)
    add_local(pipe, "cached-two", scored=True)
    save_cached(pipe, free_row("from-manual-pilot"), free_row("denied", description="Minimum 8 years of experience required."),
                free_row("Integration Sandbox"), free_row("missing-text", description=""))
    monkeypatch.setattr("jobagent.scheduler.fetch_one_page", lambda *a: pytest.fail("contacted an API with three local matches"))
    deliver = AsyncMock(return_value=3)
    assert tick(pipe, deliver=deliver)
    assert tick(pipe, NOW + timedelta(hours=5), deliver)
    assert tick(pipe, NOW + timedelta(hours=6), deliver)
    assert events == ["score from-manual-pilot", "primary"]
    deliver.assert_awaited_once()
    stages = read_stages(pipe.db, DAY)
    assert stages["select"].counts["picks"] == 3 and "1/1 scheduled sources" in stages["health"].counts["summary"]
    with connect_db(pipe.db, read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM jobs").fetchone() == (3,)


def test_revision_five_score_stays_on_file_but_needs_a_new_rating(agent):
    pipe, events = agent
    add_local(pipe, "weak-fit", scored=True)
    legacy = {"checks": [{"gap": "other", "requirement": "Originally posted on ExampleJobs"}]}
    with connect_db(pipe.db) as connection:
        connection.execute("UPDATE job_scores SET score_revision=5,assessment=?", (json.dumps(legacy),))
    night = Night(pipe.db, DAY, lambda: NOW)
    result = asyncio.run(pipe.triage(night, {}, 0, 0, NOW, "local"))
    assert events == ["score weak-fit"]
    assert result.counts["scored"] == 1
    assert result.counts["outcomes"] == {"saved": 1, "rechecked": 0, "work": 1, "both": 0}


@pytest.mark.parametrize("free_pass", [True, False])
def test_fallback_stops_at_three_and_checks_both_cutoffs(agent, monkeypatch, free_pass):
    pipe, events = agent
    add_local(pipe, "existing", scored=True)
    add_local(pipe, "unscored", scored=False)
    free_name = "third" if free_pass else "weak-fit"
    wire_sources(monkeypatch, events, [free_row(free_name), free_row("outside", location="Toronto, Canada"),
                                       free_row("expired", posted_at=stamp(NOW-timedelta(days=50)))],
                 [head_row("third-from-headcount")])
    assert tick(pipe)
    expected = ["score unscored", "freehire facets", "freehire search", "score " + free_name]
    if not free_pass:
        expected += ["headcount count", "headcount jobs", "score third-from-headcount"]
    expected.append("primary")
    assert events == expected
    with connect_db(pipe.db, read_only=True) as db:
        assert db.execute("SELECT count(*) FROM picks").fetchone() == (3,)
        assert db.execute("SELECT count(*) FROM jobs WHERE company IN ('outside','expired')").fetchone() == (0,)
    assert tick(pipe)
    assert events == expected
    saved = 2 if free_pass else 3
    assert scoring_summary(read_stages(pipe.db, DAY)) == (
        f"{saved} scores saved (0 rechecked) · {saved} cleared work · 2 cleared both cutoffs"
    )


def test_optional_source_failure_does_not_block_other_provider_or_spend_more_after_full(agent,monkeypatch):
    pipe, events = agent
    for name in ("one","two"):
        add_local(pipe,name,scored=True)
    wire_sources(monkeypatch, events, [], [head_row("third")], free_error=503)
    assert tick(pipe)
    assert events == ["freehire facets", "headcount count", "headcount jobs", "score third", "primary"]
    assert "HTTP 503" in read_stages(pipe.db,DAY)["health"].counts["summary"]
    assert tick(pipe, NOW+timedelta(hours=5))
    assert len(events) == 5


def test_budget_persists_across_restarts_and_monthly_cap_is_shared_with_manual_pilot(agent,monkeypatch):
    pipe,events = agent
    pipe.request_limit = 2
    save_cached(pipe)
    with connect_db(pipe.db.with_name("source-pilot.db")) as db:
        db.execute("INSERT INTO usage VALUES (?,?)",(NOW.strftime("%Y-%m"),HEADCOUNT_CAP))
    wire_sources(monkeypatch,events,[],[head_row("over-budget")],free_error=503)
    assert not tick(pipe)
    restart = Pipeline(pipe.db,pipe.config,pipe.boards,pipe.profile)
    restart.request_limit = 2
    assert tick(restart,NOW+timedelta(minutes=16))
    assert events.count("freehire facets") == 1 and events.count("headcount count") == 1
    assert "headcount jobs" not in events
    with connect_db(pipe.db.with_name("source-pilot.db"),read_only=True) as db:
        assert dict(db.execute("SELECT source,requests FROM nightly_usage")) == {"headcount":1,"freehire":1}
        assert db.execute("SELECT used FROM usage").fetchone() == (HEADCOUNT_CAP,)
    assert tick(restart,NOW+timedelta(hours=5))
    assert len(events) == 3


def test_model_outage_still_fetches_boards_without_discovery_pages(agent,monkeypatch):
    pipe,events=agent
    add_local(pipe,"pending",scored=False)
    def unavailable(*args):
        raise OSError("fixture model offline")
    monkeypatch.setattr("jobagent.scheduler.nemotron.worker",unavailable)
    monkeypatch.setattr("jobagent.scheduler.fetch_one_page",lambda *a: pytest.fail("searched during model outage"))
    deliver = AsyncMock(return_value="fixture")
    assert not tick(pipe, NOW, deliver)
    assert events == ["primary"] and not deliver.await_count
    assert tick(pipe, NOW+timedelta(hours=6), deliver)
    assert events == ["primary"]
    deliver.assert_awaited_once()
    assert "Nemotron server could not start" in read_stages(pipe.db, DAY)["health"].counts["summary"]


def test_twice_slow_local_job_cannot_block_later_stages(agent, monkeypatch):
    pipe, events = agent
    add_local(pipe, "Slow", scored=False)
    wire_sources(monkeypatch, events, [free_row("Available")], [])
    grade = triage._score_job
    def score(model, decision, *args):
        if decision.job.id == 1:
            events.append("timeout")
            raise triage.CompletionTimeout("slow")
        return grade(model, decision, *args)
    monkeypatch.setattr(triage, "_score_job", score)
    assert not tick(pipe)
    assert events == ["timeout", "timeout", "primary"]
    assert tick(pipe, NOW + timedelta(minutes=15))
    assert events.count("timeout") == 2 and "score Available" in events
    assert read_stages(pipe.db, DAY)["select"].counts["picks"] == 1


def test_deferred_score_survives_interrupted_discovery_and_is_eligible_next_night(agent, monkeypatch):
    pipe, events = agent
    add_local(pipe, "retry-tomorrow", scored=False)
    grade = triage._score_job

    def timeout(*args):
        events.append("timeout")
        raise triage.LocalModelError("timeout")

    def interrupted(*args):
        raise OSError("offline")

    monkeypatch.setattr(triage, "_score_job", timeout)
    monkeypatch.setattr("jobagent.scheduler.fetch_one_page", interrupted)
    assert not tick(pipe)
    assert read_stages(pipe.db, DAY)["fallback"].status == "failed"
    restart = Pipeline(pipe.db, pipe.config, pipe.boards, pipe.profile)
    monkeypatch.setattr(triage, "_score_job", grade)
    monkeypatch.setattr("jobagent.scheduler.fetch_one_page", lambda *args: {"status": "ok", "batches": []})
    assert tick(restart, NOW + timedelta(minutes=16))
    assert events == ["timeout", "primary"]
    assert tick(restart, NOW + timedelta(days=1))
    assert events.count("score retry-tomorrow") == 1


def test_server_connection_loss_still_retries_before_spending_discovery_budget(agent, monkeypatch):
    pipe, events = agent
    add_local(pipe, "recover", scored=False)
    grade = triage._score_job

    def offline(*args):
        raise triage.nemotron.Unavailable("the local server stopped")

    monkeypatch.setattr(triage, "_score_job", offline)
    monkeypatch.setattr("jobagent.scheduler.fetch_one_page", lambda *args: pytest.fail("discovery while offline"))
    assert not tick(pipe)
    assert not tick(pipe, NOW + timedelta(minutes=14))
    stage = read_stages(pipe.db, DAY)["local"]
    assert stage.status == "failed" and stage.counts["startup_error"]
    monkeypatch.setattr(triage, "_score_job", grade)
    monkeypatch.setattr("jobagent.scheduler.fetch_one_page", lambda *args: {"status": "ok", "batches": []})
    assert tick(pipe, NOW + timedelta(minutes=15))
    assert events == ["primary", "score recover"]


def test_existing_db_migration_maps_board_and_fallback_ids_in_both_orders(agent):
    pipe,_ = agent
    add_local(pipe,"prior-board",scored=True)
    with connect_db(pipe.db) as db:
        db.execute("DROP TABLE job_aliases")
        db.execute("PRAGMA user_version=10")
    initialize_db(pipe.db)
    save_cached(pipe, free_row("prior-board",external_id="company:100",location="Chicago, Illinois"),
                free_row("new-board",external_id="company:204",posted_at=None,
                         created_at=stamp(NOW-timedelta(days=4))))
    assert import_cached(pipe.db,pipe.config,NOW) == 1
    assert import_cached(pipe.db,pipe.config,NOW) == 0
    direct = replace(freehire_record(free_row("new-board")).job,source="greenhouse",
                     url="https://job-boards.greenhouse.io/new-board/jobs/204", location="Chicago, Illinois")
    assert save_jobs(pipe.db,[direct]) == 0
    with connect_db(pipe.db,read_only=True) as db:
        assert db.execute("SELECT count(*) FROM jobs").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM job_scores").fetchone() == (1,)
        assert db.execute("SELECT first_seen_at FROM jobs WHERE company='new-board'").fetchone() == (stamp(NOW-timedelta(days=4)),)


def test_fetch_storage_error_retries_and_delivers_ready_local_pick(agent, monkeypatch):
    pipe, events = agent
    add_local(pipe, "Ready", scored=True)
    wire_sources(monkeypatch, events, [], [])
    deliver = AsyncMock(return_value=1)

    def fail(db, boards):
        events.append("fetch")
        raise sqlite3.OperationalError("write failed")

    monkeypatch.setattr("jobagent.scheduler.fetch_sources", fail)
    morning = NOW + timedelta(hours=5)
    for when in (NOW, morning):
        assert not tick(pipe, when, deliver)
        stages = read_stages(pipe.db, DAY)
        assert stages["fetch"].status == "failed" and stages["fetch"].error == "write failed"
        assert "fetch failed" in stages["health"].counts["summary"]
        if when == NOW:
            deliver.assert_not_awaited()
    assert events.count("fetch") == 2
    assert stages["post"].counts["picks"] == 1
    deliver.assert_awaited_once_with(morning)


def test_primary_sources_pick_up_remaining_vacancies_after_supplemental_queues_finish(agent, monkeypatch):
    pipe, events = agent
    wire_sources(monkeypatch, events, [free_row("weak-work")], [])
    def primary(db, boards):
        events.append("primary")
        add_local(pipe, "from-board", scored=False)
        return [FetchResult(b, 1, 1) for b in boards]
    monkeypatch.setattr("jobagent.scheduler.fetch_sources", primary)
    assert tick(pipe)
    assert events == ["freehire facets", "freehire search", "score weak-work",
                      "headcount count", "primary", "score from-board"]
    with connect_db(pipe.db, read_only=True) as db:
        assert db.execute("SELECT company FROM jobs JOIN picks ON jobs.id=picks.job_id").fetchall() == [("from-board",)]
    assert tick(pipe, NOW + timedelta(hours=5))
    assert len(events) == 6


def test_missing_headcount_key_leaves_freehire_and_the_existing_sources_available(agent, monkeypatch):
    pipe, events = agent
    monkeypatch.delenv("HEADCOUNT_LABS_API_KEY")
    wire_sources(monkeypatch, events, [free_row("one")], [])
    assert tick(pipe)
    assert events == ["freehire facets", "freehire search", "score one", "primary"]
    assert "HEADCOUNT_LABS_API_KEY missing" in read_stages(pipe.db, DAY)["health"].counts["summary"]


def test_committed_source_page_survives_interruption_before_inventory_import(agent, monkeypatch):
    pipe, events = agent
    for name in ("prior-one", "prior-two"):
        add_local(pipe, name, scored=True)
    wire_sources(monkeypatch, events, [free_row("new")], [])
    import jobagent.scheduler as scheduler
    fetch = scheduler.fetch_one_page
    def interrupted(*args):
        fetch(*args)
        raise RuntimeError("fixture interruption after saving page")
    monkeypatch.setattr(scheduler, "fetch_one_page", interrupted)
    assert not tick(pipe)
    assert events == ["freehire facets", "freehire search", "primary"]
    with connect_db(pipe.db, read_only=True) as db:
        assert db.execute("SELECT count(*) FROM jobs").fetchone() == (2,)
    monkeypatch.setattr(scheduler, "fetch_one_page", fetch)
    assert tick(pipe, NOW + timedelta(minutes=16))
    assert events == ["freehire facets", "freehire search", "primary", "score new"]
    assert read_stages(pipe.db, DAY)["select"].counts["picks"] == 3


def test_cached_qualified_picks_survive_model_outage_on_a_newer_local_job(agent, monkeypatch):
    pipe, events = agent
    for name in ("a", "b", "c"):
        add_local(pipe, name, scored=True)
    with connect_db(pipe.db) as db:
        db.execute("UPDATE jobs SET posted_at=?", (stamp(NOW-timedelta(days=2)),))
    add_local(pipe, "new-unscored", scored=False)
    def unavailable(*args):
        raise OSError("model offline")
    monkeypatch.setattr("jobagent.scheduler.nemotron.worker", unavailable)
    monkeypatch.setattr("jobagent.scheduler.fetch_one_page", lambda *a: pytest.fail("unnecessary API request"))
    deliver = AsyncMock(return_value=3)
    tick(pipe, NOW+timedelta(hours=5), deliver)
    deliver.assert_awaited_once()
    assert events == ["primary"] and read_stages(pipe.db, DAY)["select"].counts["picks"] == 3


def test_older_inventory_does_not_cancel_fresh_search_and_fills_remaining_slots(agent, monkeypatch):
    pipe, events = agent
    for name in ("old1", "old2", "old3"):
        add_local(pipe, name, scored=True)
    with connect_db(pipe.db) as db:
        db.execute("UPDATE jobs SET posted_at=?", (stamp(NOW - timedelta(days=10)),))
    wire_sources(monkeypatch, events, [free_row("today")], [])
    assert tick(pipe)
    assert "score today" in events and "primary" in events
    with connect_db(pipe.db) as db:
        picks = db.execute("SELECT company FROM jobs JOIN picks ON jobs.id=picks.job_id ORDER BY rank").fetchall()
    assert picks == [("today",), ("old1",), ("old2",)]


def test_unconfirmed_seats_stop_fallback_and_respect_retry_after(agent, monkeypatch):
    from jobagent.pipeline import availability

    pipe, events = agent
    for name in ("Cedar", "Spruce", "Fir"):
        add_local(pipe, name, scored=True)
    with connect_db(pipe.db) as db:
        db.execute("""UPDATE job_scores SET assessment='{"match":0.8}'""")

    def check(url, title, stamp):
        events.append(title)
        return availability.Availability("unverified", "HTTP 429", url, stamp + 6 * 3600)

    monkeypatch.setattr(availability, "probe", check)
    monkeypatch.setattr("jobagent.scheduler.fetch_one_page", lambda *a: pytest.fail("extra search"))
    assert tick(pipe)
    assert tick(pipe, NOW + timedelta(hours=5))
    assert events == ["Data Analyst Cedar", "Data Analyst Spruce", "Data Analyst Fir", "primary"]
    stages = read_stages(pipe.db, DAY)
    assert stages["local"].counts["shortlist_full"] and "fallback" not in stages and stages["fetch"].status == "succeeded"
    assert stages["select"].counts["picks"] == stages["post"].counts["picks"] == 3
