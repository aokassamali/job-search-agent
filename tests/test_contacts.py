from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import json
from zoneinfo import ZoneInfo

import httpx
import pytest

from jobagent.cli import main
from jobagent.db import SCORE_REVISION, SCHEMA_VERSION, connect_db, initialize_db
from jobagent.pipeline import contacts
from jobagent.pipeline.freshness import freshness
from jobagent.providers.contacts import EMAIL, PROFILE, SEARCH, _free, _params, Unavailable


ZONE = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 12, 17, 18, tzinfo=UTC)
PERSON = "https://www.linkedin.com/in/fixture-person"
FREE = {"type": "PER_CALL", "amount": {"value": 0, "currency": "USD"}}
ENDPOINTS = [{"provider": "sft", "endpoint": e, "price": FREE} for e in (SEARCH, PROFILE, EMAIL)]
ROLE = {"name": "Fixture Person", "company": "Example, Inc.", "title": "Director of Data Science",
        "linkedinUrl": PERSON + "/?junk=1"}
WORK = {"workEmail": "fixture@example.com", "verified": True}
EXA = {"url": PERSON, "entities": [{"type": "person", "properties": {"name": "Fixture Person",
       "workHistory": [{"title": "Data Science Manager", "company": {"name": "Example"},
                        "dates": {"start": "2025-01", "end": None}}]}}]}


@pytest.mark.parametrize("hour,seconds,tier", [(0, 0, 0), (24, 0, 0), (24, 1, 1), (72, 0, 1), (72, 1, 2),
                                               (168, 0, 2), (168, 1, 3), (720, 0, 3), (0, -5, 4)])
def test_actual_elapsed_hours(hour, seconds, tier):
    posted = NOW - timedelta(hours=hour, seconds=seconds)
    age = freshness(posted.isoformat(), NOW.isoformat(), "lever", NOW, ZONE)
    assert age.tier == tier and age.outreach == (tier <= 2)


def test_dates_use_the_local_day_and_discovery_is_not_publication():
    def age(posted, source="freehire", now=NOW):
        return freshness(posted, NOW.isoformat(), source, now, ZONE)
    for value in (None, "", "invalid"):
        assert age(value).tier == 4 and not age(value).outreach
    assert age("2026-12-16").tier == 1 and "date only" in age("2026-12-16").label
    assert age("2026-12-17", now=datetime(2026, 12, 18, 4, tzinfo=UTC)).tier == 0
    assert not age("2026-12-10").outreach  # From local midnight, 7 days and 10 hours.
    assert not age(NOW.isoformat(), "himalayas").outreach
    assert age("2026-12-15", "himalayas").outreach


@pytest.fixture
def delivered(database):
    def add(i=1, *, hours=4):
        with connect_db(database) as db:
            db.execute("""INSERT INTO jobs(id,source,company,title,raw_text,url,dedupe_key,posted_at)
                       VALUES (?,'lever','Example','Sr. Data Scientist','Run experiments. PRIVATE_SENTINEL',?,?,?)""",
                       (i, f"https://example.org/{i}", str(i), (NOW - timedelta(hours=hours)).isoformat()))
            db.execute("INSERT INTO picks VALUES(?1,?2,'ds',1,?3,?4,?2)",
                       (i, f"2026-12-{i:02}", str(100+i), SCORE_REVISION))
            db.execute("INSERT INTO job_availability SELECT id,url,'active','link',url,?,? FROM jobs WHERE id=?",
                       (NOW.timestamp(), NOW.timestamp()+7200, i))
        return i
    add()
    return add


def lookup(path, handler, ids=(1,), now=NOW):
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return contacts.research(path, ids, ZONE, client=client, clock=lambda: now)


def transport(calls, *, price=FREE, results=(ROLE,), email=WORK, catalog=ENDPOINTS, company="Example"):
    def respond(request):
        body = json.loads(request.content)
        assert "PRIVATE_SENTINEL" not in str(body)
        assert "jobagent/" in request.headers["user-agent"]
        if request.url.host == "api.exa.ai":
            assert request.headers["x-api-key"] == "exa-test-key" and "authorization" not in request.headers
            assert request.url.path == "/search" and body["type"] == "lite" and body["category"] == "people"
            calls.append("exa")
            return httpx.Response(200, json={"results": [EXA]})
        assert request.url.host == "api.monid.ai" and request.headers["authorization"] == "Bearer monid-test-key"
        assert "x-api-key" not in request.headers
        path = request.url.path
        calls.append(path if path != "/v1/run" else body["endpoint"])
        if path == "/v1/discover":
            return httpx.Response(200, json={"results": catalog})
        keys = ["company", "title"] if body["endpoint"] == SEARCH else ["linkedin_url"]
        if path == "/v1/inspect":
            return httpx.Response(200, json={**body, "price": price,
                "input": {"body": {"properties": {k: {"type": "string"} for k in keys}, "required": keys}}})
        assert path == "/v1/run"
        if body["endpoint"] == SEARCH:
            assert body["input"] == {"company": company, "title": "data science"}
        else:
            assert body["input"] == {"linkedin_url": PERSON}
        output = {SEARCH: {"data": {"people": results}}, PROFILE: {"profile": ROLE}, EMAIL: email}[body["endpoint"]]
        return httpx.Response(200, json={"status": "COMPLETED", "output": output})
    return respond


def test_monid_verified_employer_email_survives_lookup(database, delivered, monkeypatch):
    monkeypatch.setenv("MONID_API_KEY", "monid-test-key")
    company = "Lantern Air Maps"
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET company=? WHERE id=1", (company,))
    reply = {"email": "ada@lantern.example", "verified": True,
             "employer": {"name": company, "domain": "lantern.example"}}
    role = dict(ROLE, name="Ada Example", company=company)
    lead, = lookup(database, transport([], company=company, results=[role], email=reply))
    assert lead.profile == PERSON and lead.email == reply["email"]


def test_private_lookup_cache_duplicate_suppression_and_status(database, delivered, monkeypatch, capsys):
    monkeypatch.setenv("MONID_API_KEY", "monid-test-key")
    monkeypatch.setenv("EXA_API_KEY", "exa-test-key")
    calls = []
    fixture = transport(calls)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(lambda _: lookup(database, fixture)[0], range(2))
    assert first == second and first.profile == PERSON and first.email == WORK["workEmail"]
    assert first.sources == "Monid + Exa" and "experimentation" in first.angle
    assert calls.count(EMAIL) == calls.count("exa") == calls.count(SEARCH) == 1
    assert not contacts.mark_contacted(database, 1, "other")
    assert contacts.mark_contacted(database, 1, PERSON)
    assert not contacts.mark_contacted(database, 1, PERSON)
    assert "already" in lookup(database, fixture)[0].note
    assert not lookup(database, fixture, [delivered(2)])[0].profile
    assert calls.count(EMAIL) == 1
    assert main(["--data-dir", str(database.parent), "contacts"]) == 0
    out = capsys.readouterr().out
    assert "Monid, Exa" in out and "contacted" in out
    assert all(value not in out for value in ("test-key", "fixture@", "Person", PERSON, "PRIVATE_SENTINEL"))
    with connect_db(database) as db:
        assert db.execute("SELECT count(*) FROM feedback").fetchone()[0] == 0


@pytest.mark.parametrize("price", [None, {}, {"type": "METERED", "amount": FREE["amount"]},
                                  {**FREE, "amount": {"value": 0.0001, "currency": "USD"}},
                                  {**FREE, "flatFee": {"value": 0.01, "currency": "USD"}}])
def test_price_must_be_declared_free_at_discovery_and_inspection(database, delivered, monkeypatch, price):
    monkeypatch.setenv("MONID_API_KEY", "monid-test-key")
    assert not _free(price)
    calls = []
    contact, = lookup(database, transport(calls, price=price))
    assert calls == ["/v1/discover", "/v1/inspect"] and "price unconfirmed" in contact.issues
    contact, = lookup(database, transport(calls, catalog=[{**ENDPOINTS[0], "price": price},
                        {**ENDPOINTS[0], "endpoint": "/paid/search"}]), [delivered(2)])
    assert len(calls) == 3 and "endpoint unavailable" in contact.issues


def test_schema_supports_lists_and_refuses_unrecognized_required_fields():
    body = {"properties": {"keywords": {"type": "array"}}}
    assert _params({"body": body}, "Acme", "finance", "") == {"keywords": ["finance Acme"]}
    with pytest.raises(Unavailable):
        _params({"body": {**body, "required": ["additional"]}}, "Acme", "finance", "")


def test_private_profile_enrichment_and_email_requires_identity(database, delivered, monkeypatch):
    monkeypatch.setenv("MONID_API_KEY", "monid-test-key")
    calls = []
    contact, = lookup(database, transport(calls, results=[{"url": PERSON}]))
    assert PROFILE in calls and contact.email == WORK["workEmail"]
    for data in ({**WORK, "verified": False}, {**WORK, "workEmail": "fixture@gmail.com"},
                 {**WORK, "workEmail": "fixture@example-pay.com"}, {**WORK, "linkedinUrl": PERSON+"2"}):
        assert not contacts._work_email(data, PERSON, "Example")


@pytest.mark.parametrize("change", [{"company": "Example Sales"}, {"title": "Director of HR"},
                                    {"url": "https://linkedin.com.evil.example/in/person", "linkedinUrl": ""},
                                    {"title": "Former Director of Data Science"}, {"title": "Data Scientist"}])
def test_reject_wrong_company_wrong_role_unsafe_link_and_unconfirmed_person(database, delivered, monkeypatch, change):
    monkeypatch.setenv("MONID_API_KEY", "monid-test-key")
    calls = []
    contact, = lookup(database, transport(calls, results=[{**ROLE, **change}]))
    assert not contact.profile and EMAIL not in calls


def test_exa_reject_ended_role_and_enforce_cap_even_on_failure(database, delivered, monkeypatch):
    monkeypatch.setenv("EXA_API_KEY", "exa-test-key")
    calls = []
    def fail(request):
        calls.append(1)
        return httpx.Response(500, text="DO_NOT_LOG")
    for i in range(1, 5):
        contact, = lookup(database, fail, [delivered(i) if i > 1 else 1])
        assert ("HTTP 500" if i < 4 else "daily limit") in contact.issues and "DO_NOT_LOG" not in contact.issues
    assert len(calls) == 3
    ended = json.loads(json.dumps(EXA))
    ended["entities"][0]["properties"]["workHistory"][0]["dates"]["end"] = "2025-07"
    def expired_profile(request):
        return httpx.Response(200, json={"results": [ended]})
    lead, = lookup(database, expired_profile, [delivered(5)], now=NOW + timedelta(days=1))
    assert not lead.profile and not lead.issues


def test_failover_free_service_and_preserve_keys(database, delivered, monkeypatch):
    monkeypatch.setenv("MONID_API_KEY", "monid-test-key")
    monkeypatch.setenv("EXA_API_KEY", "exa-test-key")
    calls = []
    def limit(request):
        if request.url.host == "api.monid.ai":
            calls.append("429")
            return httpx.Response(429, text="NEVER_PRINT")
        return transport(calls)(request)
    contact, = lookup(database, limit)
    assert calls == ["429", "exa"] and contact.profile == PERSON and not contact.email
    assert "HTTP 429" in contact.issues and "NEVER_PRINT" not in contact.issues


def test_no_request_for_skipped_unverified_or_missing_receipt(database, delivered, monkeypatch):
    monkeypatch.setenv("MONID_API_KEY", "monid-test-key")
    for i in range(3, 8):
        delivered(i)
    with connect_db(database) as db:
        db.execute("INSERT INTO feedback(job_id,action) VALUES(3,'skip')")
        db.execute("UPDATE job_availability SET status='unverified' WHERE job_id=4")
        db.execute("UPDATE picks SET score_revision=0 WHERE job_id=5")
        db.execute("UPDATE jobs SET expires_at=? WHERE id=6", (NOW.timestamp()-1,))
        db.execute("UPDATE picks SET delivered_at=NULL WHERE job_id=7")
    for job_id in range(3, 9):
        assert not lookup(database, lambda _: pytest.fail("network"), [job_id])[0].profile
    with connect_db(database) as db:
        assert not db.execute("SELECT * FROM contact_usage").fetchall()


def test_cached_pick_still_available_after_seven_days(database, delivered, monkeypatch):
    monkeypatch.setenv("EXA_API_KEY", "exa-test-key")
    mid = delivered(2, hours=168)
    assert lookup(database, transport([]), [mid])[0].profile == PERSON
    assert lookup(database, lambda _: pytest.fail("cache miss"), [mid], now=NOW+timedelta(seconds=1))[0].profile == PERSON


def test_migration_preserves_application_data_and_receipts(database, delivered):
    with connect_db(database) as db:
        db.executescript("DROP TABLE contact_cache; DROP TABLE contact_usage; PRAGMA user_version=18;")
        db.execute("INSERT INTO feedback(job_id,action) VALUES(1,'applied')")
    initialize_db(database)
    with connect_db(database) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert db.execute("SELECT action,discord_message_id FROM feedback JOIN picks USING(job_id)").fetchone() == ("applied", "101")
        assert not db.execute("SELECT * FROM contact_cache").fetchall()


def test_sft_search_and_profile_contract_without_email_endpoint(database, delivered, monkeypatch):
    monkeypatch.setenv("MONID_API_KEY", "monid-test-key")
    steps = []
    def respond(request):
        body = json.loads(request.content)
        if request.url.path.endswith("/discover"):
            return httpx.Response(200, json={"results": ENDPOINTS[:2]})
        assert body["provider"] == "sft" and body["endpoint"] in {SEARCH, PROFILE}
        is_search = body["endpoint"] == SEARCH
        if request.url.path.endswith("/inspect"):
            keys = ["title", "company", "location", "keywords", "limit"] if is_search else ["url"]
            schema = {"properties": {k: {"type": "integer" if k == "limit" else "string"} for k in keys},
                      "required": None if is_search else ["url"]}
            return httpx.Response(200, json={**body, "price": FREE, "input": {"body": schema}})
        steps.append(body["input"])
        output = ({"people": [{"linkedin_url": PERSON}]} if is_search else
                  {"full_name": "Fixture Person", "headline": "Head of Data Science at Example"})
        return httpx.Response(200, json={"status": "COMPLETED", "output": output})
    lead, = lookup(database, respond)
    assert steps == [{"title": "data science", "company": "Example", "limit": 10}, {"url": PERSON}]
    assert lead.profile == PERSON and lead.name == "Fixture Person" and not lead.email
    assert "email free endpoint unavailable" in lead.issues


def test_stale_availability_needs_a_live_check_even_with_cached_contact(database, delivered, monkeypatch):
    from jobagent.pipeline import availability

    monkeypatch.setenv("EXA_API_KEY", "exa-test-key")
    assert lookup(database, transport([]))[0].profile == PERSON
    monkeypatch.setattr(availability, "probe", lambda url, *a: availability.Availability("closed", "fixture", url))
    result, = lookup(database, lambda _: pytest.fail("no provider calls"), now=NOW+timedelta(hours=3))
    assert not result.profile
    with connect_db(database) as db:
        assert db.execute("SELECT status FROM job_availability").fetchone()[0] == "closed"


def test_warm_researches_all_delivered_main_picks(database, delivered, monkeypatch):
    monkeypatch.setenv("MONID_API_KEY", "monid-test-key")
    delivered(2, hours=250)
    delivered(3)
    with connect_db(database) as db:
        db.execute("UPDATE picks SET pick_date='2026-12-17',rank=job_id,discord_message_id=NULL")
        db.execute("UPDATE picks SET delivered_at=NULL WHERE job_id=3")
    seen = []
    monkeypatch.setattr(contacts, "research", lambda db, jobs, zone: seen.extend(jobs))
    contacts.warm(database, NOW, ZONE)
    assert seen == [1, 2]


def test_prune_personal_fields_while_retaining_contacted_profile(database, delivered):
    delivered(2)
    with connect_db(database) as db:
        for i in (1, 2):
            db.execute("INSERT INTO contact_cache VALUES(?,0,1,?,?,?)",
                       (i, json.dumps({"name": "Old lead", "email": WORK["workEmail"]}), PERSON+str(i), i if i==1 else None))
    contacts.warm(database, NOW, ZONE)
    with connect_db(database) as db:
        assert db.execute("SELECT profile,result,contacted_at FROM contact_cache").fetchall() == [
            (PERSON+"1", '{"note":"Contact recorded."}', 1)]


def test_exa_person_with_dated_history_and_private_alias(database, delivered, monkeypatch):
    monkeypatch.setenv("EXA_API_KEY", "fixture")
    (database.parent / "master_resume.yaml").write_text(json.dumps({
        "education": [{"school": "UC Berkeley", "degree": "BA"}],
        "employment": [{"organization": "Lantern Maps", "role": "Analyst", "aliases": ["Lantern Maps Group"]}],
    }))
    properties = {"name": "Ada Example", "location": "Oakland", "workHistory": [
        {"title": "Manager, Data Science", "company": {"id": "c1", "name": "Example"},
         "dates": {"from": "2026-01-01", "to": None}},
        {"title": "Analyst", "company": {"id": "c2", "name": "Lantern Maps Group"},
         "dates": {"from": "2021-09-01", "to": "2026-03-01"}}],
        "educationHistory": [{"degree": "BA", "dates": {"from": "2013-01-01", "to": "2017-01-01"},
                              "institution": {"id": "s1", "name": "University of California, Berkeley"}}]}

    def respond(request):
        assert "Lantern" not in request.content.decode() and "Berkeley" not in request.content.decode()
        result = {"url": PERSON, "entities": [{"type": "person", "properties": properties}]}
        return httpx.Response(200, json={"results": [result]})

    lead, = lookup(database, respond)
    assert lead.profile == PERSON and lead.role == "Manager, Data Science"
    assert lead.shared == ["UC Berkeley", "Lantern Maps"]
    evidence, = [x for x in lead.evidence if x["kind"] == "past employer"]
    assert evidence["institution"] == "Lantern Maps" and evidence["excerpt"] == "Analyst · Lantern Maps Group"


@pytest.mark.parametrize("posted", [None, (NOW - timedelta(days=15)).isoformat()])
def test_old_or_undated_pick_but_not_paste_or_stretch(database, delivered, monkeypatch, posted):
    from jobagent import applications, tracking

    monkeypatch.setenv("EXA_API_KEY", "exa-test-key")
    delivered(2)
    delivered(3)
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET posted_at=?", (posted,))
        db.execute("DELETE FROM picks WHERE job_id IN (2,3)")
        db.execute("INSERT INTO stretch_picks VALUES(3,'2026-12-17',1,NULL,?)", (NOW.isoformat(),))
        db.execute("INSERT INTO feedback(job_id,action,created_at) VALUES(1,'applied',?)", (NOW.isoformat(),))
        applications.index_link(db, 2, "https://example.org/2")
    applications.log_links(database, "https://example.org/2", now=NOW)
    jobs = {j["ref"]: j for j in tracking.snapshot(database, NOW, ZONE)["jobs"]}
    assert jobs["1"]["method"] == "pick" and not jobs["1"]["eligibleAtApplication"]
    assert jobs["2"]["pasted"] and jobs["2"]["applied"] and not jobs["2"]["method"]
    assert not jobs["3"]["method"]
    with httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail("unexpected lookup"))) as client:
        assert not contacts.manual(database, 2, ZONE, client=client, clock=lambda: NOW).profile
        assert not contacts.research(database, [3], ZONE, client=client, clock=lambda: NOW)[0].profile
    assert lookup(database, transport([]))[0].profile == PERSON
    with connect_db(database) as db:
        db.execute("UPDATE job_availability SET status='unverified' WHERE job_id=1")
    assert not next(j for j in tracking.snapshot(database, NOW, ZONE)["jobs"] if j["ref"] == "1")["method"]


def test_only_weak_contact_survives_storage_and_both_cards(database, delivered, monkeypatch, sample_data):
    from jobagent import discord_bot, today
    from jobagent.pipeline.filters import load_filter_policy

    monkeypatch.setenv("MONID_API_KEY", "monid-test-key")
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET location='Atlanta, GA'")
        db.execute("UPDATE picks SET pick_date='2026-12-17'")
    row = dict(ROLE, title="VP and General Manager of Data Science", location="Private Place, MN")
    lead, = lookup(database, transport([], results=[row]))
    saved, = lookup(database, lambda _: pytest.fail("cache miss"))
    assert saved == lead and lead.category == "senior leader"
    policy = load_filter_policy(sample_data.parent / "config.yaml")
    detail = today.respond(database, policy, dict(action="detail", id=1), now=NOW)
    for note in (detail["people"][0]["note"], discord_bot._contact_text(saved)):
        assert "May be too senior for this role." in note and "Based in Minnesota. The job is in Georgia." in note
        assert "Private Place" not in note
