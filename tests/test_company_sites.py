"""All public pages and companies here are fictional."""
from dataclasses import replace
from datetime import timedelta
import json
import sqlite3
import time

import httpx
import pytest

from jobagent import today
from jobagent.db import connect_db, initialize_db
from jobagent.pipeline import availability, company_sites as sites, hiring_systems as systems
from jobagent.pipeline.availability import probe
from jobagent.pipeline.filters import load_filter_policy
from jobagent.pipeline.selection import delivery_picks, save_delivery, select_daily
from jobagent.release import release_undecided
from test_selection import NOW, _record_review_gap, add_score


DAY = "2026-12-09"
NAME = "Cedarloom"
TITLE = "Data Analyst"
PLACE = "San Francisco, CA"
BODY = "Analyze activation funnels and product metrics."
WD = "https://cedarloom.wd504.myworkdayjobs.com"
PATH = "/job/California/Analyst_REQ1"
GUID = "8fe51331-bc03-4c4d-a57f-7449b856f444"
GH = "https://job-boards.greenhouse.io/cedarloom"
PAY = "https://recruiting.paylocity.com"
ALL = f"{PAY}/Recruiting/Jobs/All/{GUID}/Cedarloom"
ORA = "https://cedarloom.fa.us2.oraclecloud.com"
URLS = {
    "workday": WD + "/en-US/Careers" + PATH,
    "greenhouse": GH + "/jobs/45",
    "lever": "https://jobs.lever.co/cedarloom/" + GUID,
    "ashby": "https://jobs.ashbyhq.com/cedarloom/" + GUID,
    "paylocity": PAY + "/Recruiting/Jobs/Details/45",
    "oracle": ORA + "/hcmUI/CandidateExperience/en/sites/CX_1/job/45",
}


def detail(title=TITLE, description=BODY):
    return dict(hiringOrganization=dict(name=NAME), jobPostingInfo=dict(
        title=title, jobDescription="<p>" + description + "</p>", location=PLACE,
        canApply=True, posted=True, externalUrl=URLS["workday"]))


def wd(i=1, title=TITLE):
    return dict(title=title, locationsText="2 Locations", externalPath=PATH.replace("REQ1", f"REQ{i}"))


def payload(kind, title=TITLE):
    if kind == "greenhouse":
        return dict(meta=dict(total=1), jobs=[dict(id=45, title=title, location=dict(name=PLACE),
                                                    absolute_url=URLS[kind])])
    if kind == "workday":
        return dict(total=1, jobPostings=[wd(title=title)])
    if kind == "lever":
        return [dict(text=title, categories=dict(location=PLACE), descriptionPlain=BODY, hostedUrl=URLS[kind])]
    if kind == "ashby":
        return dict(jobs=[dict(title=title, location=PLACE, descriptionHtml=BODY, jobUrl=URLS[kind])])
    if kind == "oracle":
        return dict(items=[dict(TotalJobsCount=1, requisitionList=[dict(Id=45, Title=title, PrimaryLocation=PLACE)])])
    return dict(Jobs=[dict(JobId=45, JobTitle=title, JobLocation=dict(City="San Francisco", State="CA"),
                           LocationName=PLACE, IsRemote=False)])


def ok(value):
    return 200, {}, json.dumps(value) if not isinstance(value, str) else value


def mock_list(monkeypatch, kind, state="open"):
    calls = []

    def request(url, stop, **kwargs):
        calls.append(url)
        if url == "https://boards-api.greenhouse.io/v1/boards/cedarloom":
            return ok({"name": NAME})
        if url == URLS["paylocity"]:
            return ok(f'<a href="{ALL}">All jobs</a>')
        if url.endswith(PATH):
            return ok(detail())
        if state == "blocked":
            return 403, {}, ""
        if state == "oversized":
            return ok("x" * (8_000_001 if kwargs.get("large") else 1_500_001))
        data = payload(kind, "Carpenter" if state == "missing" else TITLE)
        if state == "malformed":
            data = [None] if kind == "lever" else {}
        body = json.dumps(data)
        if kind == "paylocity":
            body = "<script>window.pageData = " + body + ";</script>"
        return ok(body[:-2] if state == "truncated" else body)
    monkeypatch.setattr(sites, "_request", request)
    return calls


@pytest.fixture
def job(database, add_score):
    key = add_score(TITLE, company=NAME)
    with connect_db(database) as db:
        db.row_factory = sqlite3.Row
        return dict(db.execute("SELECT * FROM jobs WHERE id=?", (key,)).fetchone())


def lookup(db, job):
    return sites.lookup(db, job, DAY, NOW.timestamp())


@pytest.mark.parametrize("kind", URLS)
@pytest.mark.parametrize("state", ["open", "missing", "blocked", "malformed", "truncated", "oversized"])
def test_list_results(database, job, monkeypatch, kind, state):
    mock_list(monkeypatch, kind, state)
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET url=?", (URLS[kind],))
        db.commit()
        result = lookup(db, job)
        if state == "open":
            assert result == ("confirmed", URLS[kind])
        else:
            assert result == (sites.MISSING if state == "missing" else sites.UNKNOWN)


def alias(db, key=1, name="cedarloom", site="Careers"):
    db.execute("INSERT INTO job_aliases VALUES(?,?)",
               (f"native:{name}:workday:cedarloom.wd504.myworkdayjobs.com/{site}:{PATH}", key))
    db.commit()


@pytest.mark.parametrize("case", ["complete", "partial", "blocked", "repeat", "search", "empty_search"])
def test_workday_paging(database, job, monkeypatch, case):
    calls = []

    def request(url, stop, **kw):
        if url.endswith(PATH):
            return ok(detail())
        assert url == WD + "/wday/cxs/cedarloom/Careers/jobs"
        args = kw["payload"]
        calls.append(args)
        if args["searchText"]:
            found = case == "search"
            return ok(dict(total=int(found), jobPostings=[wd()] if found else []))
        if not args["offset"]:
            return ok(dict(total=999 if "search" in case else 27,
                           jobPostings=[wd(i, "Carpenter") for i in range(20)]))
        if case == "blocked":
            return 422, {}, ""
        start = 0 if case == "repeat" else 20
        return ok(dict(total=0, jobPostings=[wd(start+i, "Carpenter") for i in range(6 if case == "partial" else 7)]))

    monkeypatch.setattr(sites, "_request", request)
    with connect_db(database) as db:
        alias(db)
        expected = {"complete": sites.MISSING, "search": ("confirmed", URLS["workday"])}
        assert lookup(db, job) == expected.get(case, sites.UNKNOWN)
    assert calls[0] == dict(limit=20, offset=0, searchText="", appliedFacets={})
    assert calls[1]["searchText"] == (TITLE if "search" in case else "")
    assert calls[1]["offset"] == (0 if "search" in case else 20)


@pytest.mark.parametrize("case", ["total", "close", "location", "identity", "unsafe", "second"])
def test_never_guess_absence(database, job, monkeypatch, case):
    data = payload("greenhouse", "Carpenter")
    item = data["jobs"][0]
    if case == "total":
        data["meta"]["total"] = 2
    if case == "location":
        item.update(title=TITLE, location=dict(name="Dallas, TX"))
    if case == "close":
        item.update(title="Senior Data Analyst")
    if case == "unsafe":
        item.update(absolute_url="https://127.0.0.1/jobs/3")

    def request(url, *a, **kw):
        if "workday" in url:
            return 404, {}, ""
        return ok(data if url.endswith("/jobs") else dict(name="Other" if case == "identity" else NAME))

    monkeypatch.setattr(sites, "_request", request)
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET url=?", (URLS["greenhouse"],))
        db.commit()
        if case == "second":
            alias(db)
        assert lookup(db, job) == sites.UNKNOWN


@pytest.mark.parametrize("state", ["open", "missing"])
def test_guess_can_only_confirm(database, job, monkeypatch, state):
    calls = mock_list(monkeypatch, "greenhouse", state)
    with connect_db(database) as db:
        result = lookup(db, job)
        assert result == (("confirmed", URLS["greenhouse"]) if state == "open" else sites.UNKNOWN)
        assert calls[0].startswith("https://careers.cedarloom.")
        calls.clear()
        assert lookup(db, job) == result
        assert not any("careers." in u for u in calls)


@pytest.mark.parametrize("mode", ["own", "other", "redirect", "private", "suffix"])
def test_careers_page_identity_and_hosts(database, job, monkeypatch, mode):
    calls = []

    def request(url, *args, **kw):
        calls.append(url)
        if url.startswith(WD):
            return ok(detail() if url.endswith(PATH) else payload("workday"))
        if url == "https://careers.cedarloom.org/":
            if mode in ("redirect", "private"):
                return 302, {"location": "https://127.0.0.1/" if mode == "private" else "https://other.example/"}, ""
            host = WD + (".evil.example" if mode == "suffix" else "")
            name = NAME if mode != "other" else "Blue Swale"
            return ok(f'<title>Careers at {name}</title><a href="{host}/en-US/Careers">Jobs</a>')
        return 404, {}, ""

    monkeypatch.setattr(sites, "_request", request)
    with connect_db(database) as db:
        assert (lookup(db, job)[0] == "confirmed") == (mode == "own")
    assert not any("127." in u or "other.example" in u or "evil.example" in u for u in calls)


def test_private_dns_and_pinned_post(monkeypatch):
    api = WD + "/wday/cxs/cedarloom/Careers/jobs"
    sent = []
    monkeypatch.setattr(availability, "_HOST_TIMES", {})
    monkeypatch.setattr(availability.socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", ("10.1.2.3", 443))])
    with httpx.Client(transport=httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200, text="{}"))) as client:
        with pytest.raises(ValueError):
            availability._get(client, api, payload={})
        assert not sent
        monkeypatch.setattr(availability.socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", ("1.1.1.1", 443))])
        availability._get(client, api, payload={"limit": 20})
    req, = sent
    assert req.method == "POST" and req.url.host == "1.1.1.1" and req.headers["Host"] == WD[8:]
    assert req.extensions["sni_hostname"] == WD[8:] and json.loads(req.content) == {"limit": 20}
    assert req.headers["User-Agent"] == availability.USER_AGENT


def test_detail_status_and_description(job):
    def check(value):
        return probe(URLS["workday"], TITLE, NOW.timestamp(), fetch=lambda u: value).status
    assert check(ok(detail())) == "active"
    assert check((404, {}, "{}")) == "closed"
    assert check(ok(detail("Forester"))) == "unverified"
    assert check(ok({"jobPostingInfo": {"canApply": False}})) == "closed"
    assert not sites.compatible(job, systems.Listing(TITLE, PLACE, "", "Drive forklifts and load cargo in warehouses."))
    url = URLS["paylocity"]
    def redirect(u):
        return (302, {"location": "/Recruiting/Jobs/JobNotFound"}, "") if u == url else ok("<p>Gone</p>")
    assert probe(url, TITLE, NOW.timestamp(), fetch=redirect).status == "closed"


def test_reserved_before_calls_and_restart(database, monkeypatch):
    def request(*a, **kw):
        with connect_db(database) as other:
            assert other.execute("SELECT sum(requests) FROM company_usage").fetchone()[0] == 300
        return ok("body")
    monkeypatch.setattr(sites, "_request", request)
    with connect_db(database) as db:
        for i in range(40):
            sites.reserve(db, DAY, str(i), reserved=True)
        with pytest.raises(sites.Limit):
            sites.reserve(db, DAY, "extra", reserved=True)
        db.execute("UPDATE company_usage SET requests=260 WHERE employer='1'")
        db.commit()
        fetch = sites._reader(db, DAY, "1", time.monotonic() + 20, reserved=True)
        assert fetch(GH) == "body" and not db.in_transaction
    with connect_db(database) as db:
        with pytest.raises(sites.Limit):
            sites.reserve(db, DAY, "1", reserved=True)
        with pytest.raises(TimeoutError):
            sites._reader(db, "tomorrow", "1", time.monotonic() - 1)(GH)
        sites.reserve(db, "tomorrow", "1")


@pytest.fixture
def config(database, sample_data):
    cfg = json.loads((sample_data.parent / "config.yaml").read_text())
    cfg["selection"]["max_daily_picks"] = 1
    path = database.with_name("config.yaml")
    path.write_text(json.dumps(cfg))
    return path


def test_board_active_removed_by_morning_and_delivered_stays(database, add_score, config, monkeypatch):
    night = NOW.replace(hour=10)
    first = add_score(TITLE, company=NAME, posted=night.isoformat())
    next_job = add_score("Product Analyst", company="Fernfold", posted=(night - timedelta(days=2)).isoformat())
    with connect_db(database) as db:
        alias(db)
        db.execute("UPDATE jobs SET url='https://fernfold.com/jobs/3' WHERE id=?", (next_job,))
    mock_list(monkeypatch, "workday")
    selection = select_daily(database, config, set(), now=night)
    assert [p.job_id for p in selection.picks] == [first]
    calls = mock_list(monkeypatch, "workday", "missing")
    assert select_daily(database, config, set(), now=night+timedelta(hours=3)).picks == selection.picks
    assert not calls
    morning = night + timedelta(hours=5)
    result, _ = delivery_picks(database, config, now=night, live_at=morning)
    assert [p.job_id for p in result.picks] == [next_job]
    save_delivery(database, result, morning)
    with connect_db(database) as db:
        assert db.execute("SELECT status FROM job_availability WHERE job_id=?", (first,)).fetchone() == ("active",)
        assert db.execute("SELECT status,expires-checked_at FROM company_checks WHERE job_id=?",
                          (first,)).fetchone() == ("not_listed", 7*86400)
        assert "1 not listed" in sites.summary(db)
    monkeypatch.setattr(availability, "probe", lambda *a: pytest.fail("delivered job rechecked"))
    assert select_daily(database, config, set(), now=morning+timedelta(hours=5)).picks == result.picks


@pytest.mark.parametrize("status", ["closed", "unverified"])
def test_company_rescues_stale_board_and_apply(database, job, config, monkeypatch, status):
    with connect_db(database) as db:
        alias(db)
    mock_list(monkeypatch, "workday")
    monkeypatch.setattr(availability, "probe", lambda url, *a: availability.Availability(status, "HTTP 403", url))
    result = select_daily(database, config, set(), now=NOW)
    assert [p.url for p in result.picks] == [URLS["workday"]]
    save_delivery(database, result, NOW)
    card = today.respond(database, load_filter_policy(config), dict(action="detail", id=job["id"]), now=NOW)
    assert not card["closed"] and not card["unconfirmed"]
    assert card["apply"] == dict(label="Apply on company site", url=result.picks[0].url)


@pytest.mark.parametrize("mode", ["rules", "model"])
@pytest.mark.parametrize("status", ["active", "unverified"])
def test_stronger_unknown_leads_with_one_note(database, config, add_score, mode, status, monkeypatch):
    fresh = add_score(TITLE, company=NAME, posted=NOW.isoformat(), match=.98)
    older = add_score("Product Analyst", company="Fernfold", posted=(NOW - timedelta(days=5)).isoformat())
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET url='https://fernfold.com/jobs/2' WHERE id=?", (older,))
    monkeypatch.setattr(availability, "probe", lambda url, title, *_: availability.Availability(
        status if title == TITLE else "active", "HTTP 403", url))
    cfg = json.loads(config.read_text())
    cfg["selection"]["max_daily_picks"] = 2
    config.write_text(json.dumps(cfg))
    result = select_daily(database, config, set(), now=NOW)
    assert [p.job_id for p in result.picks] == [fresh, older]
    save_delivery(database, result, NOW)
    card = today.respond(database, replace(load_filter_policy(config), notes=mode),
                         dict(action="detail", id=fresh), now=NOW)
    assert card["unconfirmed"]
    assert [g["line"] for g in card["gaps"] if "confirm" in g["line"]] == [
        "Couldn't confirm this on the company's site."]


@pytest.mark.parametrize("kind", ["second", "stretch", "main"])
def test_check_beyond_first_seat(database, config, add_score, kind):
    ids = [add_score(f"Data Analyst {i}", fit=6 if kind == "stretch" else 8, alignment=8,
                     posted=(NOW-timedelta(hours=i)).isoformat(), company=f"Twigveil {i}") for i in range(3)]
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET url='https://twigveil2.com/jobs/2' WHERE id=?", (ids[-1],))
        if kind == "second":
            db.executemany("INSERT INTO picks VALUES(?,'2026-12-05','da',?,NULL,5,'2026-12-05')",
                           [(key, key) for key in ids])
    if kind == "second":
        assert release_undecided(database, yes=True) == 3
    if kind == "stretch":
        _record_review_gap(database)
    result, _ = delivery_picks(database, config, now=NOW, live_at=NOW)
    assert [p.job_id for p in result.stretches + result.picks] == [ids[-1]]


def test_recruiter_unchanged_and_never_learn_agency_or_other_company(database, job, config, monkeypatch, add_score):
    agency = add_score("Product Analyst", company=NAME, posted=NOW.isoformat())
    other = add_score("Marketing Analyst", company="Fernfold", fit=4)
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET raw_text='Our client is hiring a product analyst.' WHERE id=?", (agency,))
        alias(db, agency)
        alias(db, other, site="Other")
        alias(db, job["id"], name="fernfold")
        assert sites._known(db, NAME) == (set(), False)
    monkeypatch.setattr(sites, "_request", lambda *a, **kw: pytest.fail("looked up agency"))
    assert [p.job_id for p in select_daily(database, config, set(), now=NOW).picks] == [agency]


def test_new_link_ignores_old_absence(database, job, config, monkeypatch):
    with connect_db(database) as db:
        alias(db)
    calls = mock_list(monkeypatch, "workday", "missing")
    rejected = select_daily(database, config, set(), now=NOW)
    assert not rejected.picks and rejected.shortfall.not_listed == 1
    assert rejected.shortfall.closed == 0
    calls.clear()
    assert not select_daily(database, config, set(), now=NOW + timedelta(days=1)).picks and not calls
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET url='https://example.org/other'")
    mock_list(monkeypatch, "workday")
    assert select_daily(database, config, set(), now=NOW + timedelta(days=1)).picks


def test_hostile_title_and_oracle_search(database, job, monkeypatch):
    with connect_db(database) as db:
        monkeypatch.setattr(sites, "_request", lambda *a, **kw: pytest.fail("sent malicious input"))
        assert lookup(db, dict(job, title="<script>alert(1)</script>")) == sites.UNKNOWN
    urls = []
    def fetch(url):
        urls.append(url)
        return json.dumps(dict(items=[dict(TotalJobsCount=999 if len(urls)==1 else 0, requisitionList=[])]))
    assert systems.listings(systems.parse(URLS["oracle"]), fetch, NAME, 'A",offset=30&bad') == ([], False)
    assert urls[-1].endswith("keyword=%22A%22%2Coffset%3D30%26bad%22")


def test_additive_30_upgrade_keeps_every_value(database, suggestions):
    def contents(db):
        return {t: db.execute(f'SELECT * FROM "{t}" ORDER BY rowid').fetchall()
                for t, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    with connect_db(database) as db:
        for table in ("company_sites", "company_usage", "company_checks"):
            db.execute(f"DROP TABLE {table}")
        db.execute("PRAGMA user_version=30")
        before = contents(db)
        assert before["picks"] and before["contact_cache"]
    initialize_db(database)
    with connect_db(database) as db:
        assert contents(db) == dict(before, company_sites=[], company_checks=[], company_usage=[])
        assert db.execute("PRAGMA user_version").fetchone() == (31,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_direct_copy_wins_over_unfamiliar_board(database, config, add_score, monkeypatch):
    add_score(TITLE, posted=(NOW-timedelta(days=4)).isoformat(), company=NAME)
    direct = add_score("DATA ANALYST", posted=NOW.isoformat(), company=NAME)
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET url=? WHERE id=?", (URLS["greenhouse"], direct))
    monkeypatch.setattr(sites, "_request", lambda *a, **kw: pytest.fail("probe already reached Greenhouse"))
    assert [p.job_id for p in select_daily(database, config, set(), now=NOW).picks] == [direct]


def test_unreadable_extra_site_does_not_veto_positive_match(database, job, monkeypatch):
    def request(url, *args, **kw):
        if "Broken" in url:
            return 403, {}, ""
        return ok(detail() if url.endswith(PATH) else payload("workday"))
    monkeypatch.setattr(sites, "_request", request)
    with connect_db(database) as db:
        alias(db, site="Broken")
        alias(db)
        assert lookup(db, job)[0] == "confirmed"


def test_timeout_and_other_failures_do_not_stop_next_job(database, config, add_score, monkeypatch):
    add_score(TITLE, posted=NOW.isoformat(), company=NAME)
    direct = add_score("Analyst, Product", company="Fernfold", posted=NOW.isoformat())
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET url='https://fernfold.com/jobs/2' WHERE id=?", (direct,))
    def fail(*args, **kw):
        raise TimeoutError
    monkeypatch.setattr(sites, "_request", fail)
    assert [p.job_id for p in select_daily(database, config, set(), now=NOW).picks] == [direct]


def test_malformed_external_fields_cannot_create_requests(database, job, monkeypatch):
    calls = []
    def request(url, *args, **kw):
        calls.append(url)
        return ok(dict(total=1, jobPostings=[dict(wd(), externalPath="//127.0.0.1/job")]))
    monkeypatch.setattr(sites, "_request", request)
    with connect_db(database) as db:
        alias(db)
        assert lookup(db, job) == sites.UNKNOWN
    assert calls == [WD + "/wday/cxs/cedarloom/Careers/jobs"]


def test_board_fallback_yields_to_new_confirmation(database, job, config, add_score):
    assert select_daily(database, config, set(), now=NOW).picks[0].job_id == job["id"]
    direct = add_score("Product Analyst", company="Fernfold")
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET url='https://fernfold.com/jobs/2' WHERE id=?", (direct,))
    assert select_daily(database, config, set(), now=NOW).picks[0].job_id == direct


def test_misses_explains_missing_cached_score(database, job, config, monkeypatch, capsys):
    from jobagent.cli import main
    from datetime import date
    from jobagent.pipeline.misses import miss_summary

    mock_list(monkeypatch, "workday", "missing")
    with connect_db(database) as db:
        alias(db)
        db.execute("""INSERT INTO runs(kind,run_date,started_at,finished_at,status)
                      VALUES('local',?,?,?,'succeeded')""", (DAY, NOW.isoformat(), (NOW+timedelta(hours=1)).isoformat()))
        db.execute("UPDATE job_scores SET scored_at=?", ((NOW-timedelta(days=1)).isoformat(),))
    assert not select_daily(database, config, set(), now=NOW).picks
    reason = "#1 · Not listed on the company's site"
    assert reason in miss_summary(database, config, date.fromisoformat(DAY))
    assert main(["--data-dir", str(database.parent), "misses", "--date", DAY]) == 0
    assert capsys.readouterr().out.strip() == reason


def test_large_body_allowed_only_for_lists(monkeypatch):
    monkeypatch.setattr(availability, "_HOST_TIMES", {})
    monkeypatch.setattr(availability.socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", ("1.1.1.1", 443))])
    body = " " * 1_600_000 + "[]"
    api = "https://api.lever.co/v0/postings/cedarloom?mode=json"
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=body))) as client:
        assert availability._get(client, api, stop=time.monotonic()+5, large=True)[2] == body
        with pytest.raises(ValueError):
            availability._get(client, WD + PATH)


def test_site_failure_cached_seven_days_and_direct_evidence_takes_priority(database, job, monkeypatch):
    calls = []
    monkeypatch.setattr(sites, "_request", lambda url, *a, **kw: calls.append(url) or (404, {}, ""))
    with connect_db(database) as db:
        assert lookup(db, job) == sites.UNKNOWN and calls
        calls.clear()
        stamp = NOW.timestamp()
        assert sites.lookup(db, job, DAY, stamp+6*86400) == sites.UNKNOWN and not calls
        assert sites.lookup(db, job, DAY, stamp+7*86400) == sites.UNKNOWN and calls
        alias(db)
        mock_list(monkeypatch, "workday")
        assert sites.lookup(db, job, DAY, stamp+7*86400+1)[0] == "confirmed"


def test_cap_returns_unknown_before_sending(database, job, config, monkeypatch):
    with connect_db(database) as db:
        alias(db)
        db.execute("INSERT INTO company_usage VALUES(?,?,300)", (DAY, "cedarloom"))
    monkeypatch.setattr(sites, "_request", lambda *a, **kw: pytest.fail("exceeded daily cap"))
    assert select_daily(database, config, set(), now=NOW).picks[0].job_id == job["id"]
    with connect_db(database) as db:
        assert db.execute("SELECT status FROM company_checks").fetchone() == ("unknown",)


@pytest.mark.parametrize("separator", ["|", "-", "–", "—", "·"])
@pytest.mark.parametrize("tag", ["title", "h2", "p"])
def test_careers_redirect_and_exact_identity_segment(database, monkeypatch, separator, tag):
    calls = []
    start = "https://careers.cedarloom.com/"
    final = "https://careers.cedarloom.org/"

    def request(url, *args, **kw):
        calls.append(url)
        if url == start:
            return 301, {"location": final}, ""
        if url == "https://www.cedarloom.org/careers":
            return 301, {"location": final.rstrip("/") + "?utm=x"}, ""
        if url == final:
            return ok(f"<{tag}>Make a Difference {separator} Cedarloom Board Careers</{tag}>"
                      f'<h1>Make a Difference</h1><a href="{WD}/en-US/Careers">Open jobs</a>')
        return 404, {}, ""

    monkeypatch.setattr(sites, "_request", request)
    with connect_db(database) as db:
        fetch = sites._reader(db, DAY, NAME, time.monotonic() + 20)
        found, failed = sites._careers("cedarloom board", "cedarloom", fetch)
        assert not failed and calls[:2] == [start, final]
        assert found == (set() if tag == "p" else {systems.parse(WD + "/Careers")})
        assert fetch("https://www.cedarloom.org/careers", careers="cedarloom")[0] == final
        assert calls[-1] == final
        assert not sites._careers("cedarloom", "cedarloom", fetch)[0]


@pytest.mark.parametrize("target", ["https://careers.cedarloom.org.evil.example/", "https://www.cedarloom.net/",
                                    "https://careers.other.io/", "https://cedarloom.org@evil.example/",
                                    "http://careers.cedarloom.org/", "https://cedarloom.io/?redirect=evil"])
def test_careers_redirect_stays_on_guessed_hosts(database, monkeypatch, target):
    calls = []
    monkeypatch.setattr(sites, "_request", lambda url, *a, **kw: calls.append(url) or (301, {"location": target}, ""))
    with connect_db(database) as db:
        fetch = sites._reader(db, DAY, NAME, time.monotonic() + 20)
        with pytest.raises(ValueError):
            fetch("https://careers.cedarloom.com/", careers="cedarloom")
    assert calls == ["https://careers.cedarloom.com/"]


@pytest.mark.parametrize("kind", URLS)
def test_only_related_missing_locations_matter(job, kind):
    site = systems.parse(ALL if kind == "paylocity" else URLS[kind])
    spaced = "San\u00a0Francisco,  \tCA"

    def check(title, missing):
        data = payload(kind, title)
        place = None if missing else spaced
        if kind == "workday":
            if missing:
                del data["jobPostings"][0]["locationsText"]
            else:
                data["jobPostings"][0]["locationsText"] = place
        elif kind == "paylocity":
            data["Jobs"][0].update(JobLocation=None, LocationName=place)
        elif kind == "lever":
            data[0]["categories"] = {"location": place}
        elif kind == "oracle":
            data["items"][0]["requisitionList"][0]["PrimaryLocation"] = place
        elif kind == "greenhouse":
            data["jobs"][0]["location"] = None if missing else {"name": place}
        else:
            data["jobs"][0]["location"] = place

        def fetch(url, **kw):
            if url.endswith(PATH):
                return json.dumps(detail())
            if kind == "greenhouse" and not url.endswith("/jobs"):
                return json.dumps({"name": NAME + ", Inc."})
            body = json.dumps(data)
            return "<script>window.pageData = " + body + ";</script>" if kind == "paylocity" else body
        return sites._check_site(site, fetch, "cedarloom", TITLE, job)

    assert check("Carpenter", True) == sites.MISSING
    assert check("Senior Data Analyst", True) == sites.UNKNOWN
    assert check(TITLE, True) == sites.UNKNOWN
    assert check("Data\t   \u00a0Analyst", False)[0] == "confirmed"
    assert check("Carpen\x00ter", True) == sites.UNKNOWN


def test_paylocity_null_location_beside_real_match(job):
    data = payload("paylocity")
    data["Jobs"].insert(0, dict(JobId=99, JobTitle="Carpenter", JobLocation=None, IsRemote=False))
    body = "<script>window.pageData = " + json.dumps(data) + ";</script>"
    assert sites._check_site(systems.parse(ALL), lambda url: body, "cedarloom", TITLE, job) == (
        "confirmed", URLS["paylocity"])


@pytest.mark.parametrize("suffix", ["Inc.", ", Corp.", "L.L.C.", "Ltd", "Company", "Co.", "Incorporated",
                                    "Corporation", "Co., Ltd."])
def test_employer_suffixes_for_saved_links_and_native_aliases(database, job, suffix):
    variant = f"{NAME} {suffix}"
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET url=?", (URLS["greenhouse"],))
        alias(db, name="cedarloom")
        expected = {systems.parse(GH), systems.parse(WD + "/Careers")}
        assert sites._known(db, variant) == (expected, False)
        db.execute("UPDATE jobs SET company=?", (variant,))
        db.execute("DELETE FROM job_aliases")
        alias(db, name=variant.lower())
        alias(db, name="cedarloom health", site="Wrong")
        assert sites._known(db, NAME) == (expected, False)
        assert sites._known(db, NAME + " Health LLC") == (set(), False)


@pytest.mark.parametrize("source", ["saved", "careers", "untrusted"])
def test_workday_subsidiary_on_identified_site(database, job, monkeypatch, source):
    legal = detail()
    legal["hiringOrganization"]["name"] = "0001 Cedarloom Stores Associates LLC"

    def request(url, *a, **kw):
        if url == "https://careers.cedarloom.com/":
            return 301, {"location": "https://careers.cedarloom.io?utm=x"}, ""
        if url == "https://careers.cedarloom.io/":
            return ok(f'<title>Make a Difference | Cedarloom, Inc. Careers</title><a href="{WD}/en-US/Careers">Jobs</a>')
        if url.startswith(WD):
            return ok(legal if url.endswith(PATH) else payload("workday"))
        return 404, {}, ""

    monkeypatch.setattr(sites, "_request", request)
    with connect_db(database) as db:
        if source == "saved":
            alias(db)
        elif source == "untrusted":
            sites._remember(db, "cedarloom", {systems.parse(WD + "/Careers")}, False, NOW.timestamp())
        expected = sites.UNKNOWN if source == "untrusted" else ("confirmed", URLS["workday"])
        assert lookup(db, dict(job, company="Cedarloom Inc.")) == expected
        assert lookup(db, job) == expected


@pytest.mark.parametrize("change", [{}, {"title": "Carpenter"}, {"location": "Dallas, TX"}, {"location": None}])
def test_direct_workday_keeps_role_checks(database, job, monkeypatch, change):
    legal = detail()
    legal["hiringOrganization"]["name"] = "0001 Cedarloom Stores Associates LLC"
    legal["jobPostingInfo"].update(change)
    monkeypatch.setattr(availability, "probe", lambda *args: probe(*args, fetch=lambda url: ok(legal)))
    job["url"] = URLS["workday"]
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET url=?", (job["url"],))
        db.commit()
        assert availability.cached_check(db, job, NOW) == ("unverified" if change else "active")


@pytest.mark.parametrize("url,status,expected", [
    ("https://www.usajobs.gov/job/123456", "active", "confirmed"),
    ("https://www.usajobs.gov/job/123456", "unverified", "unknown"),
    ("https://www.usajobs.gov/search/results", "active", "unknown"),
    ("https://www.usajobs.gov.evil.example/job/123456", "active", "unknown"),
])
def test_usajobs_requires_active_official_job_page(database, job, config, monkeypatch, url, status, expected):
    monkeypatch.setattr(availability, "probe", lambda *a: availability.Availability(status, "HTTP 403", url))
    result = select_daily(database, config, set(), now=NOW)
    with connect_db(database) as db:
        assert db.execute("SELECT status FROM company_checks").fetchone() == (expected,)
        if expected == "confirmed":
            assert result.picks[0].url == url
            assert db.execute("SELECT count(*) FROM company_usage").fetchone() == (0,)


@pytest.mark.parametrize("failure", [403, 429, 500, 503, "timeout", "api", 404, "wrong", "no link"])
def test_search_cache_requires_definite_answers(database, job, monkeypatch, failure):
    calls = []

    def request(url, *a, **kw):
        calls.append(url)
        if failure == "api" and "api.lever.co" in url:
            return 429, {}, ""
        if url == "https://careers.cedarloom.org/":
            if failure == "timeout":
                raise TimeoutError
            if failure == "wrong":
                return ok(f'<title>Blue Swale Careers</title><a href="{WD}/Careers">Jobs</a>')
            if failure == "no link":
                return ok("<h1>Careers at Cedarloom</h1>")
            if isinstance(failure, int):
                return failure, {}, ""
        return 404, {}, ""

    monkeypatch.setattr(sites, "_request", request)
    ttl = 7 * 86400 if failure in (404, "wrong", "no link") else 86400
    if failure in (500, 503, "timeout"):
        ttl = 1800
    with connect_db(database) as db:
        assert lookup(db, job) == sites.UNKNOWN and calls
        calls.clear()
        expiry = NOW.timestamp() + ttl
        assert sites.lookup(db, job, DAY, expiry - 1) == sites.UNKNOWN and not calls
        assert sites.lookup(db, job, DAY, expiry) == sites.UNKNOWN and calls


def test_nightly_limits_survive_restart_and_allow_known_employer(database):
    with connect_db(database) as db:
        for i in range(34):
            sites.reserve(db, DAY, str(i))
        db.execute("UPDATE company_usage SET requests=206 WHERE employer='0'")
    with connect_db(database) as db:
        with pytest.raises(sites.Limit):
            sites.reserve(db, DAY, "new")
        sites.reserve(db, DAY, "0")
        with pytest.raises(sites.Limit):
            sites.reserve(db, DAY, "0")
        assert db.execute("SELECT count(*),sum(requests) FROM company_usage").fetchone() == (34, 240)


def test_morning_recheck_can_use_protected_requests_and_employers(database, job, config, monkeypatch):
    night = NOW.replace(hour=10)
    morning = night + timedelta(hours=5)
    monkeypatch.setattr(availability, "probe", lambda url, title, stamp: availability.Availability(
        "active", "fixture", URLS["workday"] if stamp == night.timestamp() else url))
    assert select_daily(database, config, set(), now=night).picks[0].url == URLS["workday"]
    day = load_filter_policy(config).pick_date(morning)
    with connect_db(database) as db:
        db.executemany("INSERT INTO company_usage VALUES(?,?,?)",
                       [(day, str(i), 207 if i == 0 else 1) for i in range(34)])
    calls = mock_list(monkeypatch, "workday")
    selected, _ = delivery_picks(database, config, now=night, live_at=morning)
    assert selected.picks[0].url == URLS["workday"]
    assert len(calls) == 2
    with connect_db(database) as db:
        assert db.execute("SELECT count(*),sum(requests) FROM company_usage").fetchone() == (35, 242)
        assert db.execute("SELECT status FROM company_checks").fetchone() == ("confirmed",)


@pytest.mark.parametrize("limit", ["requests", "employers"])
def test_cap_keeps_filling_main_and_stretch_under_link_rules(database, add_score, sample_data, monkeypatch, limit):
    titles = [f"Data Analyst {i}" for i in range(8)]
    ids = [add_score(title, fit=6 if i >= 6 else 8, alignment=8, company=f"Cedarloom {i}",
                     posted=(NOW - timedelta(hours=i)).isoformat(), match=.99 - .01*i)
           for i, title in enumerate(titles)]
    _record_review_gap(database)
    with connect_db(database) as db:
        if limit == "requests":
            db.execute("INSERT INTO company_usage VALUES(?,?,240)", (DAY, "other"))
        else:
            db.executemany("INSERT INTO company_usage VALUES(?,?,1)", [(DAY, str(i)) for i in range(34)])
    checked = []

    def check(url, title, stamp):
        i = titles.index(title)
        checked.append(i)
        status = {0: "closed", 1: "unverified", 6: "unverified"}.get(i, "active")
        return availability.Availability(status, "HTTP 403", url)

    monkeypatch.setattr(availability, "probe", check)
    monkeypatch.setattr(sites, "_request", lambda *a, **kw: pytest.fail("spent the morning reserve"))
    selected, _ = delivery_picks(database, sample_data.parent / "config.yaml", now=NOW, live_at=NOW)
    assert [p.job_id for p in selected.picks] == ids[1:4]
    assert [p.job_id for p in selected.stretches] == [ids[7]]
    assert checked == [0, 1, 2, 3, 6, 7]
    with connect_db(database) as db:
        assert db.execute("SELECT DISTINCT status FROM company_checks").fetchall() == [("unknown",)]


def test_five_minutes_shared_across_main_and_stretch_use_only_current_links(
        database, config, add_score, monkeypatch):
    from types import SimpleNamespace

    # Each unsuccessful search costs its full 20 seconds. At the deadline
    # a cached stretch can still qualify. A stale or closed link cannot.
    ids = [add_score(f"Data Analyst {i}", fit=6 if i >= 16 else 8, alignment=8, company=f"Cedarloom {i}",
                     posted=(NOW - timedelta(hours=i)).isoformat(), match=.99)
           for i in range(19)]
    _record_review_gap(database)
    with connect_db(database) as db:
        for key, status, ttl in [(ids[16], "active", -1), (ids[17], "closed", 60), (ids[18], "active", 60)]:
            db.execute("""INSERT INTO job_availability(job_id,url,status,reason,destination,checked_at,retry_after)
                          SELECT id,url,?,'fixture',url,?,? FROM jobs WHERE id=?""",
                       (status, NOW.timestamp()-100, NOW.timestamp()+ttl, key))
    start = time.monotonic()
    stops, probes = [], []
    monkeypatch.setattr(sites, "time", SimpleNamespace(monotonic=lambda: stops[-1] if stops else start))

    def request(url, stop, **kw):
        stops.append(stop)
        raise TimeoutError

    monkeypatch.setattr(sites, "_request", request)
    monkeypatch.setattr(availability, "probe", lambda url, title, *_: probes.append(title) or
                        availability.Availability("active", "fixture", url))
    selected, _ = delivery_picks(database, config, now=NOW, live_at=NOW)
    assert stops == [start+20*i for i in range(1, 16)]
    assert len(probes) == 15
    assert [p.job_id for p in selected.picks] == [ids[0]]
    assert [p.job_id for p in selected.stretches] == [ids[18]]
    with connect_db(database) as db:
        assert db.execute("SELECT status FROM company_checks WHERE job_id=?", (ids[18],)).fetchone() == ("unknown",)
    assert not sites.expired()


def test_remaining_pass_time_bounds_last_request(database, job, monkeypatch):
    from types import SimpleNamespace

    now = [time.monotonic()]
    stops = []
    monkeypatch.setattr(sites, "time", SimpleNamespace(monotonic=lambda: now[0]))

    def slow(url, stop, **kw):
        stops.append(stop)
        now[0] += 2
        return ok(payload("workday", "Carpenter"))

    monkeypatch.setattr(sites, "_request", slow)
    with connect_db(database) as db, sites.verification_pass():
        alias(db)
        now[0] += 299
        assert lookup(db, job) == sites.UNKNOWN
        assert stops == [now[0] - 1]
        assert sites.expired()


def test_deadline_fills_regular_seats_only_from_eligible_link_evidence(database, sample_data, add_score, monkeypatch):
    ids = [add_score(f"Data Analyst {i}", company=f"{NAME} {i}", posted=(NOW-timedelta(hours=i)).isoformat(),
                     match=.9 if i < 4 else .6) for i in range(6)]
    with connect_db(database) as db:
        for key, status in zip(ids[1:], ["unverified", "active", "closed", "unverified", "active"]):
            db.execute("""INSERT INTO job_availability(job_id,url,status,reason,destination,checked_at,retry_after)
                          SELECT id,url,?,'HTTP 403',url,?,? FROM jobs WHERE id=?""",
                       (status, NOW.timestamp()-100, NOW.timestamp()+60, key))

    def fail(*args, **kw):
        pytest.fail("started a request after five minutes")

    monkeypatch.setattr(availability, "probe", fail)
    monkeypatch.setattr(sites, "_request", fail)
    with sites.verification_pass():
        sites._pass.get().stop = time.monotonic() - 1
        chosen = select_daily(database, sample_data.parent / "config.yaml", set(), now=NOW)
    assert [p.job_id for p in chosen.picks] == [ids[1], ids[2], ids[5]]
    with connect_db(database) as db:
        assert db.execute("SELECT DISTINCT status FROM company_checks").fetchall() == [("unknown",)]


@pytest.mark.parametrize("country", ["US", "United States", "USA", "U.S."])
def test_country_only_accepts_us_locations_but_keeps_description_check(job, country):
    row = dict(job, location=country)
    for place in ["Remote USA", "United States", "Texas", "Dallas, TX", "San Francisco, CA, USA"]:
        assert sites.compatible(row, systems.Listing(TITLE, place, "", BODY))
    for place in ["Remote", "Canada", "Remote Canada", "London, UK", "2 Locations", ""]:
        assert not sites.compatible(row, systems.Listing(TITLE, place, "", BODY))
    other = "Drive forklifts and load cargo in warehouses."
    assert not sites.compatible(row, systems.Listing(TITLE, "Remote USA", "", other))
    assert not sites.compatible(job, systems.Listing(TITLE, "Remote USA", "", BODY))
    assert not sites.compatible(dict(job, location="CA"), systems.Listing(TITLE, "Dallas, TX", "", BODY))


def test_paylocity_country_only_multiple_same_titles(job):
    row = dict(job, location="US")
    jobs = [dict(JobId=key, JobTitle=TITLE, JobLocation=dict(City=None, State=None, Country=country),
                 IsRemote=True) for key, country in enumerate(("CA", "Canada", "USA"), 43)]

    def check():
        body = "<script>window.pageData = " + json.dumps(dict(Jobs=jobs)) + ";</script>"
        return sites._check_site(systems.parse(ALL), lambda url: body, "cedarloom", TITLE, row)

    assert check() == ("confirmed", URLS["paylocity"])
    jobs[-1]["JobTitle"] = "Senior Data Analyst"
    assert check() == sites.UNKNOWN
    jobs.append(dict(JobId=46, JobTitle=TITLE, JobLocation=dict(City="Denver", State="CO"), IsRemote=False))
    assert check() == ("confirmed", PAY + "/Recruiting/Jobs/Details/46")
    jobs[-2]["JobTitle"] = TITLE
    assert check() == ("confirmed", URLS["paylocity"])


@pytest.mark.parametrize("kind", URLS)
@pytest.mark.parametrize("match", [True, False])
def test_malformed_row_does_not_hide_good_rows_or_prove_absence(job, kind, match):
    site = systems.parse(ALL if kind == "paylocity" else URLS[kind])
    value = payload(kind, TITLE if match else "Carpenter")
    if kind == "workday":
        value["total"] = 3
        rows = value["jobPostings"]
    elif kind == "oracle":
        value["items"][0]["TotalJobsCount"] = 3
        rows = value["items"][0]["requisitionList"]
    elif kind == "paylocity":
        rows = value["Jobs"]
    elif kind == "lever":
        rows = value
    else:
        if kind == "greenhouse":
            value["meta"]["total"] = 3
        rows = value["jobs"]
    rows.insert(0, {"bulletFields": ["REQ2"]})
    rows.append(None)

    def fetch(url, **kwargs):
        if url.endswith(PATH):
            return json.dumps(detail())
        if kind == "greenhouse" and not url.endswith("/jobs"):
            return json.dumps(dict(name=NAME))
        body = json.dumps(value)
        return "<script>window.pageData = " + body + ";</script>" if kind == "paylocity" else body

    read, complete = systems.listings(site, fetch, "cedarloom", TITLE)
    assert len(read) == 1 and not complete
    result = sites._check_site(site, fetch, "cedarloom", TITLE, job)
    assert result == (("confirmed", URLS[kind]) if match else sites.UNKNOWN)


def page_response(kind, total, start=0, match=False):
    if kind == "workday":
        jobs = [wd(i+100, "Carpenter") for i in range(start, start+20)]
        if match:
            jobs[0] = wd()
        return dict(total=total, jobPostings=jobs)
    jobs = [dict(Id=i+100, Title="Carpenter", PrimaryLocation=PLACE) for i in range(start, start+25)]
    if match:
        jobs[0] = dict(Id=45, Title=TITLE, PrimaryLocation=PLACE)
    return dict(items=[dict(TotalJobsCount=total, requisitionList=jobs)])


@pytest.mark.parametrize("kind", ["oracle", "workday"])
@pytest.mark.parametrize("search,first_hit", [(False, True), (True, True), (True, False)])
def test_first_compatible_page_stops_more_calls(database, job, monkeypatch, kind, search, first_hit):
    calls = []

    def request(url, stop, **kw):
        calls.append(url)
        if url.endswith(PATH):
            return ok(detail())
        searching = bool(kw.get("payload", {}).get("searchText") or "keyword=" in url)
        if len(calls) > (2 if search and not first_hit else 1):
            pytest.fail("requested another page after confirmation")
        assert searching == (len(calls) == 2)
        return ok(page_response(kind, 999 if search and not searching else 100, match=first_hit or searching))

    monkeypatch.setattr(sites, "_request", request)
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET url=?", (URLS[kind],))
        db.commit()
        assert lookup(db, job) == ("confirmed", URLS[kind])
        expected = 1 + int(search and not first_hit) + int(kind == "workday")
        assert len(calls) == expected
        assert db.execute("SELECT sum(requests) FROM company_usage").fetchone() == (expected,)


@pytest.mark.parametrize("kind", ["oracle", "workday"])
@pytest.mark.parametrize("failure", ["shape", "timeout", "truncated"])
def test_later_unreadable_page_preserves_valid_rows(job, kind, failure):
    site = systems.parse(URLS[kind])

    def fetch(url, **kw):
        if kw.get("payload", {}).get("offset", 0) or "offset=25" in url:
            if failure == "timeout":
                raise httpx.ReadTimeout("interrupted")
            return "{}" if failure == "shape" else '{"items":['
        return json.dumps(page_response(kind, 100))

    rows, complete = systems.listings(site, fetch, NAME, TITLE)
    assert len(rows) == (20 if kind == "workday" else 25)
    assert not complete and rows[0].title == "Carpenter"
    assert sites._check_site(site, fetch, NAME, TITLE, job) == sites.UNKNOWN
    with pytest.raises((KeyError, ValueError, TypeError)):
        systems.listings(site, lambda *a, **kw: "{}", NAME, TITLE)


def test_workday_search_skips_broken_fourth_page_row_and_bad_details(job):
    offsets = []

    def fetch(url, **kw):
        if url.endswith(PATH):
            return json.dumps(detail())
        if url.endswith("REQ2"):
            return json.dumps(detail("Carpenter"))
        if url.endswith("REQ3"):
            return "{}"
        args = kw["payload"]
        if not args["searchText"]:
            return json.dumps(page_response("workday", 300))
        offset = args["offset"]
        offsets.append(offset)
        value = page_response("workday", 100 if offset == 0 else 0, offset)
        if not offset:
            value["jobPostings"][:2] = [wd(2), wd(3)]
        if offset == 60:
            value["jobPostings"][:2] = [{"bulletFields": ["REQ4"]}, wd()]
        return json.dumps(value)

    assert sites._check_site(systems.parse(URLS["workday"]), fetch, "cedarloom", TITLE, job) == (
        "confirmed", URLS["workday"])
    assert offsets == [0, 20, 40, 60]


@pytest.mark.parametrize("failure", ["connect", "timeout", "dns", 500, 503])
@pytest.mark.parametrize("recovered", [False, True])
def test_retry_midway_uses_same_budget_and_result_ttl(database, job, config, monkeypatch, failure, recovered):
    with connect_db(database) as db:
        alias(db)
    calls = []

    def request(url, stop, **kw):
        calls.append((url, stop, kw))
        with connect_db(database) as db:
            assert db.execute("SELECT sum(requests) FROM company_usage").fetchone() == (len(calls),)
        if url.endswith(PATH):
            return ok(detail())
        if not kw["payload"]["offset"]:
            return ok(page_response("workday", 21))
        if len(calls) == 2 or not recovered:
            if failure == "connect":
                raise httpx.ConnectError("reset")
            if failure == "timeout":
                raise TimeoutError
            if failure == "dns":
                raise OSError
            return failure, {}, ""
        return ok(payload("workday") | {"total": 0})

    monkeypatch.setattr(sites, "_request", request)
    selected = select_daily(database, config, set(), now=NOW)
    assert len(calls) == (4 if recovered else 3)
    assert calls[1] == calls[2] and calls[1][2]["payload"]["offset"] == 20
    assert len({c[1] for c in calls}) == 1
    assert selected.picks[0].url == (URLS["workday"] if recovered else job["url"])
    with connect_db(database) as db:
        receipt = db.execute("SELECT status,expires-checked_at FROM company_checks").fetchone()
        assert receipt == (("confirmed", 14400) if recovered else ("unknown", 1800))
    if not recovered:
        refresh = mock_list(monkeypatch, "workday")
        select_daily(database, config, set(), now=NOW + timedelta(seconds=1799))
        assert not refresh
        retried = select_daily(database, config, set(), now=NOW + timedelta(minutes=30))
        assert len(refresh) == 2 and retried.picks[0].url == URLS["workday"]


@pytest.mark.parametrize("failure", [403, 429, 404, "malformed", "cap", "missing"])
def test_no_immediate_retry_or_short_cache_for_other_results(database, job, config, monkeypatch, failure):
    with connect_db(database) as db:
        alias(db)
        if failure == "cap":
            db.execute("INSERT INTO company_usage VALUES(?,?,239)", (DAY, "cedarloom"))
    calls = []

    def request(url, stop, **kw):
        calls.append(url)
        if failure == "malformed":
            return ok({"jobPostings": "bad"})
        if failure == "missing":
            return ok(payload("workday", "Carpenter"))
        return (503 if failure == "cap" else failure), {}, ""

    monkeypatch.setattr(sites, "_request", request)
    select_daily(database, config, set(), now=NOW)
    assert len(calls) == 1
    with connect_db(database) as db:
        receipt = db.execute("SELECT status,expires-checked_at FROM company_checks").fetchone()
        assert receipt == (("not_listed", 7*86400) if failure == "missing" else ("unknown", 14400))
        assert db.execute("SELECT sum(requests) FROM company_usage").fetchone() == (240 if failure == "cap" else 1,)


def test_slow_timeout_uses_up_job_window_before_retry(database, job, config, monkeypatch):
    from types import SimpleNamespace

    with connect_db(database) as db:
        alias(db)
    start = time.monotonic()
    stops = []
    monkeypatch.setattr(sites, "time", SimpleNamespace(monotonic=lambda: stops[-1] if stops else start))

    def request(url, stop, **kw):
        stops.append(stop)
        raise httpx.ReadTimeout("no time left")

    monkeypatch.setattr(sites, "_request", request)
    select_daily(database, config, set(), now=NOW)
    assert stops == [start + 20]
    with connect_db(database) as db:
        assert db.execute("SELECT expires-checked_at FROM company_checks").fetchone() == (1800,)
        assert db.execute("SELECT sum(requests) FROM company_usage").fetchone() == (1,)


def test_failed_workday_detail_does_not_hide_another_location(database, job, monkeypatch):
    with connect_db(database) as db:
        alias(db)
    calls = []

    def request(url, stop, **kw):
        calls.append(url)
        if url.endswith("REQ2"):
            return 502, {}, ""
        if url.endswith(PATH):
            return ok(detail())
        return ok(dict(total=2, jobPostings=[wd(2), wd()]))

    monkeypatch.setattr(sites, "_request", request)
    with connect_db(database) as db:
        assert lookup(db, dict(job, location="USA")) == ("confirmed", URLS["workday"])
    assert len(calls) == 4 and calls[1] == calls[2]


@pytest.mark.parametrize("search", [False, True])
def test_oracle_keeps_looking_past_a_foreign_title_match(job, search):
    calls = []

    def fetch(url):
        calls.append(url)
        if search and "keyword=" not in url:
            return json.dumps(page_response("oracle", 500))
        start = 25 if "offset=25" in url else 0
        data = page_response("oracle", 75, start, match=True)
        if not start:
            data["items"][0]["requisitionList"][0].update(Id=88, PrimaryLocation="Toronto, Canada")
        return json.dumps(data)

    result = sites._check_site(systems.parse(URLS["oracle"]), fetch, "cedarloom", TITLE, dict(job, location="US"))
    assert result == ("confirmed", URLS["oracle"])
    assert len(calls) == (3 if search else 2)
    assert "offset=25" in calls[-1]


@pytest.mark.parametrize("match", [False, True])
def test_incomplete_first_page_allows_only_confirmation_on_last_page(job, match):
    def fetch(url, **kw):
        if url.endswith(PATH):
            return json.dumps(detail())
        if kw["payload"]["offset"]:
            return json.dumps(dict(total=0, jobPostings=[wd(title=TITLE if match else "Carpenter")]))
        data = page_response("workday", 21)
        data["jobPostings"][0] = {"bulletFields": ["REQ7"]}
        return json.dumps(data)

    result = sites._check_site(systems.parse(URLS["workday"]), fetch, "cedarloom", TITLE, job)
    assert result == (("confirmed", URLS["workday"]) if match else sites.UNKNOWN)


@pytest.mark.parametrize("kind", ["workday", "greenhouse", "lever", "ashby"])
@pytest.mark.parametrize("different", [False, True])
def test_lowercase_alias_and_mixed_case_posting(database, job, monkeypatch, kind, different):
    slug = "OtherBoard" if different else "CedarLoom"
    external = URLS[kind].replace("/cedarloom/", f"/{slug}/").replace("/Careers/", f"/{slug}External/")

    def request(url, *args, **kwargs):
        data = payload(kind)
        if kind == "workday" and url.endswith(PATH):
            data = detail()
            data["jobPostingInfo"]["externalUrl"] = external
        elif kind == "greenhouse":
            if not url.endswith("/jobs"):
                return ok(dict(name=NAME))
            data["jobs"][0]["absolute_url"] = external
        elif kind == "lever":
            data[0]["hostedUrl"] = external
        elif kind == "ashby":
            data["jobs"][0]["jobUrl"] = external
        return ok(data)

    monkeypatch.setattr(sites, "_request", request)
    with connect_db(database) as db:
        if kind == "workday":
            alias(db, site="cedarloomexternal")
            db.execute("UPDATE job_aliases SET alias=lower(alias) WHERE alias LIKE 'native:%'")
            db.commit()
        else:
            db.execute("INSERT INTO job_aliases VALUES(?,?)", ("url:" + URLS[kind][8:].lower(), job["id"]))
            db.commit()
        assert lookup(db, job) == (sites.UNKNOWN if different else ("confirmed", external))


def test_workday_alias_url_and_cached_spelling_share_one_request(database, job, monkeypatch):
    calls = mock_list(monkeypatch, "workday", "missing")
    with connect_db(database) as db:
        alias(db, site="careers")
        db.execute("UPDATE jobs SET url=?", (URLS["workday"],))
        db.execute("INSERT INTO company_sites VALUES(?,?,?)", ("cedarloom", json.dumps([
            ["workday", WD[8:], key, True] for key in ("CAREERS", "careers")]), NOW.timestamp()+60))
        db.commit()
        assert lookup(db, job) == sites.MISSING
        assert len(calls) == 1
        assert len(json.loads(db.execute("SELECT sites FROM company_sites").fetchone()[0])) == 1


def test_direct_workday_lowercase_path_needs_same_tenant_site_and_job():
    saved = URLS["workday"].lower()

    def check(url, external):
        data = detail()
        data["jobPostingInfo"]["externalUrl"] = external
        return probe(url, TITLE, NOW.timestamp(), fetch=lambda _: ok(data))

    result = check(saved, URLS["workday"])
    assert result.status == "active" and result.destination == URLS["workday"]
    assert check(saved, None).destination == saved
    for original, changed in [("cedarloom.", "other."), ("Careers", "Other"), ("REQ1", "REQ2")]:
        assert check(saved, URLS["workday"].replace(original, changed)).status == "unverified"
    assert check(URLS["workday"], URLS["workday"].replace("REQ1", "Req1")).status == "unverified"


@pytest.mark.parametrize("kind", ["oracle", "paylocity"])
def test_lowercase_alias_keeps_site_for_numeric_job_ids(database, job, monkeypatch, kind):
    # These lists supply numeric IDs. Only the request identifies the board.
    saved = (ALL if kind == "paylocity" else URLS[kind]).lower()
    expected = URLS[kind].replace("CX_1", "cx_1")
    calls = mock_list(monkeypatch, kind)
    with connect_db(database) as db:
        db.execute("INSERT INTO job_aliases VALUES(?,?)", ("url:" + saved[8:], job["id"]))
        db.commit()
        assert lookup(db, job) == ("confirmed", expected)
        assert len(calls) == 1
        if kind == "paylocity":
            assert calls[0] == saved
            other = saved.replace(GUID, "different")
        else:
            assert "siteNumber=cx_1," in calls[0]
            other = saved.replace("cx_1", "cx_2")
        assert systems.parse(saved) != systems.parse(other)


def test_ashby_direct_slug_and_uuid_case():
    def check(slug, key=GUID.upper()):
        data = dict(organization=dict(hostedJobsPageSlug=slug), posting=dict(id=key, title=TITLE, isListed=True))
        node = {"@type": "JobPosting", "title": TITLE, "identifier": {"value": GUID.upper()}}
        body = (f'<script type="application/ld+json">{json.dumps(node)}</script>'
                f'<script>window.__appData = {json.dumps(data)}</script>')
        return probe(URLS["ashby"], TITLE, NOW.timestamp(), fetch=lambda _: ok(body)).status
    assert check("CedarLoom") == "active"
    assert check("OtherBoard") == "unverified"
    assert check("CedarLoom", "0" * 36) == "unverified"


@pytest.mark.parametrize("kind,key", [("lever", GUID.upper()), ("greenhouse", 45)])
def test_direct_board_key_and_job_id(kind, key):
    def check(identifier, slug):
        data = dict(id=identifier, title=TITLE, applyUrl=URLS[kind].replace("cedarloom", slug))
        return probe(URLS[kind], TITLE, NOW.timestamp(), fetch=lambda _: ok(data)).status
    assert check(key, "CedarLoom") == "active"
    assert check(key, "OtherBoard") == "unverified"
    assert check("0" * 36, "CedarLoom") == "unverified"
