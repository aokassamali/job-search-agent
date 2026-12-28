"""Regressions from the first live digest. All candidate evidence is synthetic."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
import json

import httpx
import pytest

from jobagent.db import connect_db, save_job_score, save_jobs
from jobagent.pipeline import availability as av
from jobagent.pipeline.audit import audit_picks
from jobagent.pipeline.descriptions import material_criteria, qualification_inputs
from jobagent.pipeline.discovery import import_cached
from jobagent.pipeline.filters import load_filter_policy
from jobagent.pipeline.locations import classify_location
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.selection import delivery_picks, select_daily
from jobagent.pipeline.source_pilot import SCHEMA, store_records
from jobagent.pipeline.qwen_research import _scope_gap
from jobagent.pipeline.triage import _origin
from jobagent.sources.common import html_to_text
from jobagent.sources.pilot_feeds import freehire_record, headcount_record

NOW = datetime(2026, 12, 11, 10, tzinfo=UTC)
PROBE = av.probe  # The network transport below serves recorded-shaped public responses in memory.
URL = "https://careers.example/jobs/123"
TITLE = "Quantitative Analyst"
ACTIVE_PAGE = f'<h1>{TITLE}</h1><a href="/applications/123">Apply now</a>'


def serve(routes):
    calls = []

    def get(url):
        calls.append(url)
        result = routes[url]
        if isinstance(result, Exception):
            raise result
        return result

    return get, calls


@pytest.mark.parametrize(
    ("reply", "status"),
    [
        ((200, {}, ACTIVE_PAGE), "active"),
        ((200, {}, ACTIVE_PAGE + "<p>This job is no longer being offered.</p>"), "closed"),
        ((200, {}, "<h2>Applications for this role are now closed.</h2>"), "closed"),
        ((200, {}, "<html>Current openings</html>"), "unverified"),
        ((200, {}, "<h1>Another title</h1><a href='/apply'>Apply now</a>"), "unverified"),
        ((200, {}, ACTIVE_PAGE.replace('href="/applications/123"', 'aria-disabled="true"')), "unverified"),
        ((200, {}, "<h1>Verify you are human</h1>" + ACTIVE_PAGE), "unverified"),
        (
            (
                200,
                {},
                '<script type="application/ld+json">{"@type":"JobPosting","title":"Quantitative Analyst",'
                '"validThrough":"2026-12-10"}</script>' + ACTIVE_PAGE,
            ),
            "closed",
        ),
        ((404, {}, ""), "closed"),
        ((410, {}, ""), "closed"),
        ((403, {}, ""), "unverified"),
        ((401, {}, ""), "unverified"),
        ((429, {"retry-after": "7200"}, ""), "unverified"),
        ((503, {}, ""), "unverified"),
        (httpx.ConnectTimeout("timeout"), "unverified"),
    ],
)
def test_public_destination_requires_job_specific_acceptance(reply, status):
    get, _ = serve({URL: reply})
    assert PROBE(URL, TITLE, NOW.timestamp(), fetch=get).status == status


@pytest.mark.parametrize("response,allowed", [
    *((code, True) for code in (401, 403, 429, 999, 500, 503, 599)),
    (httpx.ReadTimeout("timeout"), True), (TimeoutError(), True),
    ("Verify you are human", True), ("<div>Loading</div>", True),
    (404, False), (410, False), (400, False), (600, False),
    ("This job is no longer available.", False),
    ("Access denied. This job is no longer available.", False),
    ('<script type="application/ld+json">{"@type":"JobPosting","title":"Data Analyst 1",'
     '"validThrough":"2026-12-09"}</script>', False),
    ('<script type="application/ld+json">[{"@type":"JobPosting"},{"@type":"JobPosting"}]</script>', False),
    ('<script type="application/ld+json">{"@type":"JobPosting","title":"Different Role"}</script>', False),
    ("<h1>Another title</h1><button>Apply</button>", False),
    (httpx.ConnectError("unreachable"), False), (ValueError("unsafe"), False),
])
def test_only_inconclusive_checks_can_fill_a_regular_seat(
        database, postings, sample_data, monkeypatch, response, allowed):
    candidates(database, postings, [("Seattle, WA", 8, 8)])
    with connect_db(database) as db:
        db.execute("""UPDATE job_scores SET assessment='{"match":0.75}'""")
    start = "https://careers.example/jobs/1"
    target = "https://www.linkedin.com/jobs/view/42" if response == 429 else "https://www.adzuna.com/details/42"
    reply = response if isinstance(response, Exception) else (
        (response, {}, "") if isinstance(response, int) else (200, {}, response))
    get, calls = serve({start: (302, {"location": target}, ""), target: reply})
    monkeypatch.setattr(av, "probe", lambda *a: PROBE(*a, fetch=get))
    result = select_daily(database, sample_data.parent / "config.yaml", set(), now=NOW)
    assert calls == [start, target]
    assert bool(result.picks) is allowed
    assert result.shortfall.closed + result.shortfall.unverified == int(not allowed)
    if allowed:
        assert result.picks[0].url == start
        with connect_db(database) as db:
            assert db.execute("SELECT status,url,destination FROM job_availability").fetchone() == (
                "unverified", start, target)


def test_freehire_reports_open_while_dice_is_gone():
    broker = "https://freehire.me/api/v1/go/sample-opening"
    dice = "https://www.dice.com/job-detail/123"
    rec = freehire_record(
        {
            "public_slug": "sample-opening",
            "title": TITLE,
            "company": "Fixture",
            "apply_url": broker,
            "location": "Minnetonka, MN",
            "closed_at": None,
            "description": "Apply quantitative methods.",
        }
    )
    get, calls = serve({broker: (302, {"location": dice}, ""), dice: (410, {}, "")})
    check = PROBE(rec.job.url, TITLE, NOW.timestamp(), fetch=get)
    assert (check.status, check.destination, calls) == ("closed", dice, [broker, dice])


def test_redirect_to_generic_search_and_redirect_loop_are_unverified():
    for target in ("https://example.net/jobs?search=analyst", URL):
        get, _ = serve(
            {
                URL: (302, {"location": target}, ""),
                **({target: (200, {}, "<h1>Search jobs</h1>")} if target != URL else {}),
            }
        )
        assert PROBE(URL, TITLE, NOW.timestamp(), fetch=get).status == "unverified"


def test_oracle_and_ukg_use_specific_requisition_and_status():
    url = "https://tenant.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX/job/123"
    _, api, _ = av._ats_endpoint(url)
    for key, end, expected in (
        (123, None, "active"),
        (987, None, "unverified"),
        (123, "2026-12-10", "closed"),
    ):
        data = {
            "items": [
                {
                    "Id": key,
                    "Title": TITLE,
                    "ExternalPostedStartDate": "2026-12-10",
                    "ExternalPostedEndDate": end,
                }
            ]
        }
        assert (
            PROBE(url, TITLE, NOW.timestamp(), fetch=serve({api: (200, {}, json.dumps(data))})[0]).status
            == expected
        )
    url = "https://recruiting.ultipro.com/acme/JobBoard/abc/OpportunityDetail?opportunityId=123"
    for flag, key, expected in (
        (True, "123", "closed"),
        (False, "123", "active"),
        (False, "987", "unverified"),
    ):
        row = {"Id": key, "Title": TITLE, "OpportunityIsClosed": flag, "PublishingStatus": 1}
        page = (
            "<script>new US.Opportunity.CandidateOpportunityDetail("
            + json.dumps(row)
            + '); opportunityApplyRedirectUrl: "/apply?id=123"</script>'
        )
        result = PROBE(url, TITLE, NOW.timestamp(), fetch=serve({url: (200, {}, page)})[0])
        assert result.status == expected
        if key != "123":
            assert result.reason == "UKG posting changed"


@pytest.mark.parametrize(
    ("location", "description", "tier"),
    [
        ("Richardson, Texas, United States", "", 8),
        ("Boston, MA", "", 8),
        ("Minnetonka, MN", "", 8),
        ("Seattle, WA", "", 6),
        ("San Diego, CA", "", 6),
        ("Chicago, IL; Richardson, TX", "", 6),
        ("Richardson, TX; Remote, US", "", 6),
        ("Newark, NJ", "", 6),
        ("US", "This role is fully remote within the United States.", 6),
        ("United States", "", None),
        ("Remote", "", None),
        ("Austin, MN", "", None),
        ("Waco, TX", "", None),
        ("Remote, Canada; US", "", None),
        ("Springfield", "", None),
        ("Hybrid, United States", "#LI-REMOTE", None),
        ("Remote, Texas only", "", None),
        ("Remote, US", "Must reside in Texas.", None),
    ],
)
def test_location_and_work_floor(sample_data, location, description, tier, market_config):
    policy = load_filter_policy(market_config)
    status = classify_location(location, description, markets=policy.markets)
    actual = (
        policy.alignment_floor(location, description, None, 6)
        if status in {"target_market", "us_remote"}
        else None
    )
    assert actual == tier


def test_core_location_and_salary_must_apply_to_same_option(sample_data, market_config):
    policy = load_filter_policy(market_config)
    from jobagent.pipeline.pay import annual_band, encode_bands

    pay = encode_bands(
        [
            annual_band(50000, 70000, "USD", "year", "Seattle, WA"),
            annual_band(82000, 95000, "USD", "year", "Boston, MA"),
        ]
    )
    assert policy.alignment_floor("Seattle, WA; Boston, MA", "", pay, 6) == 8


def candidates(db, postings, specs):
    base = Job(**postings[0])
    for i, (loc, work, fit) in enumerate(specs, 1):
        job = replace(
            base,
            company=f"Wind Tree {i}" if len(specs) > 1 else base.company,
            title=f"Data Analyst {i}",
            url=f"https://careers.example/jobs/{i}",
            location=loc,
            posted_at=(NOW - timedelta(hours=i)).isoformat(),
            dedupe_key=str(i),
        )
        save_jobs(db, [job])
        save_job_score(
            db,
            i,
            "local",
            dict(
                track="da",
                fit=fit,
                work_alignment=work,
                work_mode="remote",
                reason="Candidate evidence.",
                evidence=[],
                flags=[],
                years_required=None,
            ),
        )
        with connect_db(db) as c:
            c.execute("UPDATE job_scores SET scored_at=? WHERE job_id=?", (NOW.isoformat(), i))


def test_finalists_backfill_cache_and_recheck_at_delivery(database, postings, sample_data, monkeypatch, market_config):
    config = market_config
    locations = [("Richardson, TX", 7, 9), ("Seattle, WA", 8, 6), ("US", 10, 10)]
    candidates(database, postings, [*locations, *[("Boston, MA", 8, 8)] * 7])
    calls = []
    results = {4: "closed", 5: "unverified"}

    def check(url, title, stamp):
        i = int(url.split("/")[-1])
        calls.append(i)
        return av.Availability(results.get(i, "active"), "fixture", url)

    monkeypatch.setattr(av, "probe", check)
    first = select_daily(database, config, set(), now=NOW)
    assert [p.job_id for p in first.picks] == [6, 7, 8]
    assert calls == [4, 5, 6, 7, 8, 9, 10]
    calls.clear()
    assert select_daily(database, config, set(), now=NOW).picks == first.picks and not calls
    with connect_db(database) as c:
        c.execute("INSERT INTO feedback(job_id,action) VALUES(7,'applied')")
        c.execute("UPDATE jobs SET expires_at=? WHERE id=8", (NOW.timestamp() + 60,))
    results.update({5: "active", 6: "closed"})
    live = NOW + timedelta(hours=4)
    updated, _ = delivery_picks(database, config, now=NOW, live_at=live)
    assert {p.job_id for p in updated.picks} == {5, 9, 10}
    assert calls == [5, 6, 9, 10]
    with connect_db(database) as c:
        assert dict(c.execute("SELECT job_id,status FROM job_availability"))[4] == "closed"
        assert c.execute("SELECT COUNT(*) FROM picks").fetchone()[0] == 3


@pytest.mark.parametrize("edit", [{"title": "Financial Analyst"}, {"raw_text": "Analyze cash flow."}])
def test_edit_drops_pending_link_check_with_score(database, postings, sample_data, monkeypatch, edit):
    cfg = sample_data.parent / "config.yaml"
    candidates(database, postings, [("Seattle, WA", 8, 8)])
    checks = []
    def probe(url, title, now):
        checks.append(title)
        return av.Availability("active", "fixture", url)
    monkeypatch.setattr(av, "probe", probe)
    assert select_daily(database, cfg, set(), now=NOW).picks
    job = replace(Job(**postings[0]), title="Data Analyst 1", url="https://careers.example/jobs/1",
                  location="Seattle, WA", posted_at=(NOW - timedelta(hours=1)).isoformat(), dedupe_key="1")
    assert save_jobs(database, [job]) == 0
    with connect_db(database) as db:
        assert db.execute("SELECT job_id FROM job_availability").fetchone() == (1,)
    updated = replace(job, **edit)
    assert save_jobs(database, [updated]) == 0
    with connect_db(database) as db:
        for table in ("picks", "job_scores", "job_availability"):
            assert not db.execute(f"SELECT 1 FROM {table}").fetchone()
    save_job_score(database, 1, "local", dict(track="da", fit=8, work_alignment=8, work_mode="remote",
                   reason="Evidence.", evidence=[], flags=[], years_required=None))
    assert select_daily(database, cfg, set(), now=NOW + timedelta(minutes=1)).picks
    assert checks == [job.title, updated.title]


def test_link_change_invalidates_verification_but_transient_retry_waits(
    database, postings, sample_data, monkeypatch
):
    config = sample_data.parent / "config.yaml"
    candidates(database, postings, [("Seattle, WA", 7, 8)])
    checks = []

    def probe(url, title, now):
        checks.append(url)
        return av.Availability("unverified" if len(checks) == 1 else "active", "fixture", url, now + 7200)

    monkeypatch.setattr(av, "probe", probe)
    assert not select_daily(database, config, set(), now=NOW).picks
    assert not select_daily(database, config, set(), now=NOW + timedelta(minutes=90)).picks
    with connect_db(database) as c:
        c.execute("UPDATE jobs SET url=? WHERE id=1", (URL,))
    assert len(select_daily(database, config, set(), now=NOW + timedelta(minutes=95)).picks) == 1
    assert len(checks) == 2


def test_changed_source_snapshot_rechecks_stored_office_and_closure(database, sample_data):
    cfg = sample_data.parent / "config.yaml"
    data = {
        "public_slug": "same",
        "company": "Example",
        "title": "Business Analyst",
        "location": "Seattle, WA",
        "description": "Forecast demand using historical data.",
        "posted_at": NOW.isoformat(),
        "apply_url": URL,
    }

    def ingest(update, when):
        with connect_db(database.with_name("source-pilot.db")) as c:
            c.executescript(SCHEMA)
            store_records(c, "freehire", [freehire_record({**data, **update})], when.isoformat())
        return import_cached(database, cfg, when)

    assert ingest({}, NOW) == 1
    assert ingest({"location": "Waco, TX"}, NOW + timedelta(minutes=5)) == 0
    with connect_db(database) as c:
        assert c.execute("SELECT location FROM jobs").fetchone() == ("Waco, TX",)
    assert ingest({"closed_at": NOW.isoformat()}, NOW + timedelta(minutes=10)) == 0
    with connect_db(database) as c:
        assert c.execute("SELECT expires_at FROM jobs").fetchone()[0] == NOW.timestamp()


def test_headcount_uses_the_worksite_for_the_selected_live_application():
    def known(value):
        return {"state": "known", "value": value}

    def posting(city, status, url):
        return {
            "posting_status": status,
            "location": known({"city": city, "region": "US-TX", "country": "US"}),
            "application_url": known(url),
        }

    rows = [
        posting("Dallas", "no_longer_listed", URL + "-old"),
        posting("Richardson", "listed", URL),
        posting("Austin", "listed", URL + "-other"),
    ]
    item = {
        "job_id": "A",
        "employer_name": known("Fixture"),
        "title": known(TITLE),
        "description": known("<p>Forecast demand.</p>"),
        "locations": [known({"city": "Chicago", "region": "US-IL"})],
        "postings": rows,
    }
    result = headcount_record(item).job
    assert (
        result.location == "Richardson, TX, US"
        and result.raw_text == "Forecast demand."
        and result.url == URL
    )
    assert headcount_record({**item, "postings": rows[:1]}).job.expires_at == 0


def test_audit_preserves_scores_messages_and_earlier_revision(database, postings, sample_data, market_config):
    config = market_config
    candidates(database, postings, [("Richardson, TX", 8, 8)])
    select_daily(database, config, set(), now=NOW)
    with connect_db(database) as c:
        c.execute("UPDATE picks SET score_revision=2,discord_message_id='123'")
        c.execute("UPDATE job_scores SET score_revision=2")
    report = audit_picks(database, config, date(2026, 12, 11), None, details=True)
    assert report[0]["saved"]["fit"] == 8 and report[0]["work_floor"] == 8 and report[0]["stored_description"]
    assert report[0]["original_trace_records_found"] == 0
    with connect_db(database) as c:
        assert c.execute("SELECT score_revision,discord_message_id FROM picks").fetchone() == (2, "123")


class OptimisticModel:
    """Exercise the failure mode where every selected fact initially gets full credit."""

    model = "optimistic-fixture"

    def __init__(self, track, resume_id):
        self.track, self.resume_id = track, resume_id

    def complete(self, prompt, schema, **kwargs):
        props = schema["properties"]
        if "track" in props:
            result = dict(
                track=self.track, work_mode="onsite", reason="Reviews the primary duties.", work_alignment=9
            )
        elif "checks" in props:
            count = props["checks"]["minItems"]
            result = {
                "checks": [
                    dict(requirement=i, resume_id=self.resume_id, material_gap=None)
                    for i in range(1, count + 1)
                ]
            }
        else:
            scope = "uncovered_requirement" in props
            verdict = dict(support="meets") if scope else dict(supported=True)
            result = {
                "verdicts": [
                    {**verdict, "reason": "The cited project demonstrates the requested method."}
                    for _ in range(props["verdicts"]["minItems"])
                ]
            }
            if scope:
                result["uncovered_requirement"] = None
        return json.dumps(result)


@pytest.mark.parametrize(
    ("case", "track", "body", "fact", "origin", "high_work", "fit_range"),
    [
        (
            "serving-heavy",
            "mle",
            "Responsibilities\nModel Development – Model Serving Performance:\n"
            "Maintain production model serving infrastructure.\nMonitor deployed models and troubleshoot production outages.\n"
            "Deploy inference services for enterprise-scale traffic.\nDesign internal documentation.",
            "Built a speech search API and evaluated word error rate on recordings.",
            "Independent project",
            False,
            (2, 6),
        ),
        (
            "applied AI bridge",
            "mle",
            "Required Skills:\nBuild retrieval applications.\nEvaluate ML models.\n"
            "Work with engineering teams to operationalize AI solutions.",
            "Built and evaluated an internal retrieval workflow.",
            "Employment",
            True,
            (5, 7),
        ),
        (
            "frontier finetuning",
            "mle",
            "Responsibilities\nDesign training experiments.\nBuild reinforcement learning environments.\n"
            "Operate production distributed training infrastructure.",
            "Benchmarked coding models on software tasks.",
            "Independent project",
            True,
            (2, 6),
        ),
        (
            "people research",
            "mle",
            "Responsibilities\nResearch employee engagement and manager effectiveness.\n"
            "Qualifications\nA PhD in organizational psychology.",
            "Designed a market sizing forecast.",
            "Employment",
            True,
            (1, 3),
        ),
        (
            "sales finance bridge",
            "biz",
            "Responsibilities\nManage budgeting and regular sales planning.\n"
            "Lead sales planning with stakeholders.\nPrepare routine reports for sales leaders.",
            "Managed sales budgets and presented quarterly planning reports.",
            "Employment",
            False,
            (8, 10),
        ),
        (
            "forecasting analyst",
            "da",
            "Responsibilities\nBuild forecasting models and estimate prediction intervals.\n"
            "*QUALIFICATIONS*\n▪ Develop time series forecasts.\n▪ Evaluate forecast accuracy using temporal validation.",
            "Built demand forecasts and evaluated forecast accuracy with temporal validation.",
            "Independent project",
            True,
            (8, 10),
        ),
    ],
)
def test_calibrated_cases_through_scoring(case, track, body, fact, origin, high_work, fit_range, postings):
    from jobagent.db import StoredJob
    from jobagent.pipeline.filters import EligibilityDecision
    from jobagent.pipeline.qwen_research import CandidateProfile, _score_job

    role = replace(Job(**postings[0]), raw_text=body)
    decision = EligibilityDecision(
        StoredJob(1, role, NOW.isoformat(), False), "unknown", "low", "eligible", (track,)
    )
    profile = CandidateProfile(
        {"example": fact}, ("Model development and quantitative experimentation.",), 4, {"example": origin}
    )
    score, attempts = _score_job(
        OptimisticModel(track, "example"), decision, profile, {track: "Prefer empirical quantitative work."}
    )
    assert fit_range[0] <= score["fit"] <= fit_range[1]
    assert (score["work_alignment"] >= 8) is high_work
    assert len(attempts) <= 4 and all(not attempt["error"] for attempt in attempts)
    assert not any(quote.endswith(":") or "QUALIFICATIONS" in quote for quote in score["evidence"])
    if case == "people research":
        assert score["track"] != "mle"
    if score["fit"] >= 8:
        assert origin in score["reason"] and "Work:" in score["reason"]


def test_required_and_preferred_survive_html_markdown_and_core_obligations_are_reviewed():
    body = html_to_text(
        "<h2>Responsibilities</h2><b>Model Deployment:</b><p>Monitor production model services.</p>"
        "<h2>**Required Skills:**</h2><ul><li>Build forecasts and compare validation methods.</li>"
        "<li>Advanced proficiency in SQL and Python.</li><li>3-5 years of analytics experience.</li></ul>"
        "<h2>Preferred qualifications</h2><p>A PhD in statistics.</p>"
    )
    required, duties = qualification_inputs(body)
    chosen, remaining = material_criteria(required, duties)
    assert len(chosen) == 4 and any("Monitor production" in r for r in chosen)
    assert not remaining and not any("PhD" in r or r.endswith(":") for r in chosen)
    assert any("forecasts and compare" in r for r in chosen)


def test_project_scope_and_specialist_tenure_require_explicit_evidence():
    assert (
        _origin({"text": "SELECTED INDEPENDENT PROJECTS — Forecasts", "role": "Data analysis"})
        == "Independent project"
    )
    assert (
        _origin({"text": "Designed a market model", "provenance": "professional_employment"}) == "Employment"
    )
    assert _scope_gap(
        "Deploy models in production.",
        "Built an API that was never deployed in production.",
        "Independent project",
    )
    assert _scope_gap(
        "4 years of machine learning engineering experience.",
        "Developed an ML project.",
        "Independent project",
    )
    assert not _scope_gap(
        "Monitor production models.",
        "Deployed and monitored production models serving 200 users.",
        "Independent project",
    )


def test_newest_first_scores_beyond_failed_verifications(database, postings, sample_data, monkeypatch):
    from jobagent.pipeline import triage
    from contextlib import nullcontext

    base = Job(**postings[0])
    for i in range(7):
        save_jobs(
            database,
            [
                replace(
                    base,
                    company=f"Wind Tree {i}",
                    title=f"Product Analyst {i}",
                    url=f"https://example.test/jobs/{i}",
                    dedupe_key=str(i),
                    posted_at=(NOW - timedelta(minutes=i)).isoformat(),
                )
            ],
        )
    calls = []

    def grade(model, decision, profile, rubrics, progress=None):
        calls.append(decision.job.id)
        return dict(
            track="da",
            fit=8,
            work_alignment=7,
            reason="Matched.",
            evidence=[],
            flags=[],
            years_required=None,
            work_mode="remote",
        )

    monkeypatch.setattr(triage, "_score_job", grade)
    monkeypatch.setattr(triage.nemotron, "worker", lambda _: nullcontext(object()))
    monkeypatch.setattr(
        av,
        "probe",
        lambda url, title, now: av.Availability(
            {0: "closed", 2: "unverified"}.get(int(url.rsplit("/", 1)[-1]), "active"), "fixture", url
        ),
    )
    config = sample_data.parent / "config.yaml"
    run = triage.triage_database(database, config, sample_data / "master_resume.yaml", now=NOW)
    assert run.shortlist_full and set(calls) == set(range(1, 8))
    assert [p.job_id for p in select_daily(database, config, set(), now=NOW).picks] == [2, 4, 5]


@pytest.mark.parametrize("listing", ["https://hiringcafe.com/job/analyst", "https://nextplay.so/jobs/analyst"])
def test_external_apply_link_from_aggregator_is_followed_even_when_listing_looks_active(listing):
    # HTML-only aggregators still need employer evidence. Himalayas provides a status API.
    application = "https://careers.example/job/closed"
    get, calls = serve(
        {
            listing: (200, {}, f"<h1>{TITLE}</h1><a href='{application}'>Apply now</a>"),
            application: (200, {}, "This position is no longer accepting applications."),
        }
    )
    assert PROBE(listing, TITLE, NOW.timestamp(), fetch=get).status == "closed"
    assert calls == [listing, application]


def test_related_roles_or_company_wide_application_button_cannot_prove_the_job_is_open():
    page = "<h1>Careers at Sample</h1><h2>Related jobs</h2>" + TITLE + "<a href='/apply'>Apply now</a>"
    assert PROBE(URL, TITLE, NOW.timestamp(), fetch=serve({URL: (200, {}, page)})[0]).status == "unverified"


def test_commercial_forecast_does_not_prove_specialist_tenure_or_bi_skills():
    from jobagent.pipeline.qwen_research import _named_skill_gap

    fact = "Strategy Associate Apr 2022 – Jul 2023. Created a market sizing forecast."
    assert _scope_gap("4 years of machine learning engineering experience.", fact, "Employment")
    assert _scope_gap(
        "4 years of machine learning engineering experience.",
        "ML Engineer Apr 2022 – Jul 2023 working on ranking models.",
        "Employment",
    )
    assert _named_skill_gap("Advanced proficiency in SQL, Python and data analysis techniques.", fact)
    assert _named_skill_gap(
        "Build enterprise reporting solutions using Power BI, Tableau or similar tools.", fact
    )
    assert not _named_skill_gap("Work with Python or R.", "Developed a model in R.")
    assert not _named_skill_gap("A PhD or master's degree in economics.", "Master of Science in economics.")


def test_experience_can_span_roles_without_double_counting_or_using_project_time():
    requirement = "4 years of machine learning engineering experience."
    first = ("Machine Learning Engineer Jan 2020 – Jan 2022", "Employment")
    second = ("Machine Learning Engineer Jan 2022 – Jan 2024", "Employment")
    assert _scope_gap(requirement, *first, [first])
    assert not _scope_gap(requirement, *first, [second])
    assert _scope_gap(requirement, *first, [(second[0], "Independent project")])


def test_late_digest_rechecks_current_age_and_does_not_take_tomorrows_posting(
    database, postings, sample_data
):
    config = sample_data.parent / "config.yaml"
    candidates(database, postings, [("Seattle, WA", 8, 8)] * 4)
    select_daily(database, config, set(), now=NOW)
    later = NOW + timedelta(days=1)
    with connect_db(database) as c:
        c.execute(
            "UPDATE jobs SET posted_at=? WHERE id=1",
            ((NOW - timedelta(days=load_filter_policy(config).max_age_days)).isoformat(),),
        )
        c.execute("UPDATE jobs SET posted_at=? WHERE id=4", (later.isoformat(),))
    digest, _ = delivery_picks(database, config, now=NOW, live_at=later)
    assert {p.job_id for p in digest.picks} == {2, 3}


def test_v12_migration_preserves_old_receipt_and_does_not_send_a_fourth_card(database, postings, sample_data):
    from jobagent.db import initialize_db

    config = sample_data.parent / "config.yaml"
    candidates(database, postings, [("Seattle, WA", 7, 8)] * 5)
    select_daily(database, config, set(), now=NOW)
    with connect_db(database) as c:
        c.execute("UPDATE picks SET discord_message_id=CAST(job_id+100 AS TEXT),score_revision=2")
        c.execute("UPDATE job_scores SET score_revision=2 WHERE job_id<=3")
        c.execute("DROP TABLE job_availability")
        c.execute("DROP TABLE source_import_state")
        c.execute("PRAGMA user_version=12")
    initialize_db(database)
    assert not select_daily(database, config, set(), now=NOW).picks
    with connect_db(database) as c:
        assert c.execute("SELECT COUNT(*) FROM picks WHERE discord_message_id IS NOT NULL").fetchone()[0] == 3
        assert c.execute("SELECT COUNT(*) FROM job_scores WHERE score_revision=2").fetchone()[0] == 3


def test_unscored_orphaned_reservation_does_not_use_a_slot(database, postings, sample_data):
    config = sample_data.parent / "config.yaml"
    candidates(database, postings, [("Seattle, WA", 8, 8)] * 4)
    first = select_daily(database, config, set(), now=NOW)
    assert len(first.picks) == 3
    with connect_db(database) as c:
        c.execute("DELETE FROM job_scores WHERE job_id=2")
    assert {p.job_id for p in select_daily(database, config, set(), now=NOW).picks} == {1, 3, 4}


def test_active_cache_cannot_outlive_posted_deadline(database, postings, sample_data, monkeypatch):
    config = sample_data.parent / "config.yaml"
    candidates(database, postings, [("Seattle, WA", 7, 8)])
    calls = []

    def check(url, title, stamp):
        calls.append(stamp)
        return av.Availability(
            "active" if len(calls) == 1 else "closed",
            "posted deadline",
            url,
            valid_until=NOW.timestamp() + 60,
        )

    monkeypatch.setattr(av, "probe", check)
    assert select_daily(database, config, set(), now=NOW).picks
    assert not select_daily(database, config, set(), now=NOW + timedelta(minutes=2)).picks
    assert len(calls) == 2


def test_generic_traits_and_section_labels_alone_cannot_establish_competitive_fit(postings):
    from jobagent.db import StoredJob
    from jobagent.pipeline.filters import EligibilityDecision
    from jobagent.pipeline.qwen_research import CandidateProfile, _score_job

    body = "*QUALIFICATIONS*\nStrong analytical skills.\nCommunication skills.\nModel Serving Performance:"
    job = replace(Job(**postings[0]), raw_text=body)
    decision = EligibilityDecision(
        StoredJob(1, job, NOW.isoformat(), False), "unknown", "low", "eligible", ("da",)
    )
    profile = CandidateProfile({"sample": "Built a TAM forecast."}, (), 4)
    result, attempts = _score_job(OptimisticModel("da", "sample"), decision, profile, {"da": "Analysis."})
    assert result["fit"] < 8 and not result["evidence"] and len(attempts) == 1


# Second live review. Keep the model optimistic and use synthetic job and candidate facts.
class MultiCitationModel(OptimisticModel):
    def complete(self, prompt, schema, **kwargs):
        answer = json.loads(super().complete(prompt, schema, **kwargs))
        for check in answer.get("checks", []):
            check["supporting_ids"] = ["method", "tools"]
        return json.dumps(answer)


@pytest.fixture
def score_posting(postings, sample_data):
    from jobagent.db import StoredJob
    from jobagent.pipeline.filters import evaluate_job
    from jobagent.pipeline.qwen_research import CandidateProfile, _score_job

    policy = load_filter_policy(sample_data.parent / "config.yaml")

    def score(text, *, track="ds", title="Data Scientist", degree="B.A. in Statistics", years=4,
              method="Ran randomized experiments on subscription pricing.", origin="Employment",
              tools="Analyzed transactions using SQL and Python."):
        posting = replace(Job(**postings[0]), raw_text=text, title=title)
        decision = evaluate_job(StoredJob(1, posting, NOW.isoformat(), False), policy, cutoff=NOW - timedelta(days=30))
        assert decision.eligible and track in decision.tracks
        profile = CandidateProfile(
            {"first": "Built a market sizing forecast.", "method": method, "tools": tools, "education": degree},
            (), years, {"first": "Employment", "method": origin, "tools": "Employment", "education": "Education"},
        )
        return _score_job(MultiCitationModel(track, "first"), decision, profile, {t: "Quantitative work." for t in decision.tracks})

    return score


DEGREE_ROUTES = (
    "A BA/BS in math, statistics or computer science with ≥5+ years of relevant experience "
    "or a PhD in a technical field with with ≥3+ years of relevant experience"
)
PLATFORM = (
    "What you'll be doing:\nDesign and analyze pricing experiments.\n"
    "Own product metrics from instrumentation to release.\nGuide code reviews and create well-maintained ETL jobs.\n"
    "What we look for in you:\n" + DEGREE_ROUTES + "\nProfessional experience using SQL and Python.\n"
    "Pay Transparency Notice: salary varies by region."
)
RESEARCH = (
    "Responsibilities\nDesign algorithms to allocate scarce resources.\n"
    "We’re excited about you because you have...\nPhD. or masters in mathematics or a related subject\n"
    "3+ years of research or industry experience in complex optimization using mathematical programming or metaheuristics"
)


def test_bachelors_path_and_missing_operating_scope_despite_optimistic_reviewer(score_posting):
    result, attempts = score_posting(PLATFORM)
    assert result["work_alignment"] == 9 and result["fit"] == 6
    assert result["years_required"] == 3  # Intake is open to either route.
    assert "at least 5 years" in result["reason"]
    assert all(x in result["reason"] for x in ("code reviews", "maintained pipelines", "metrics ownership"))
    assert "randomized experiments" in result["reason"] and "market sizing" not in result["reason"]
    assert DEGREE_ROUTES in attempts[1]["requirements"].values()
    assert attempts[1]["displayed_evidence"]["resume_id"] == "method"
    assert len(attempts) == 2


@pytest.mark.parametrize(("degree", "years", "fit"), [
    ("B.S. in Physics", 5, 8), ("PhD in Math", 3, 8), ("PhD student | BA in Physics", 3, 6),
    ("BS in Engineering", 4, 7), ("B.A. in Mathematics", None, 7),
])
def test_experience_is_specific_to_a_completed_degree_route(score_posting, degree, years, fit):
    result, _ = score_posting(
        PLATFORM, degree=degree, years=years,
        tools="Used SQL and Python. Owned product metrics. Led code reviews. Maintained ETL pipelines.",
    )
    assert result["fit"] == fit


def test_research_specialist_years_still_checked_without_degree_block(score_posting):
    result, _ = score_posting(
        RESEARCH, track="mle", title="Senior Operations Research Scientist",
        method="Operations Associate Jan 2018 – Jan 2023. Used linear programming to allocate credit.",
    )
    assert (result["track"], result["work_alignment"]) == ("ds", 9)
    assert result["fit"] < 8 and "optimization" in result["reason"]
    assert "credential" not in result["assessment"]["components"]["limits"]


@pytest.mark.parametrize(("method", "origin", "qualified"), [
    ("Operations Associate Jan 2018 – Jan 2023. Solved one complex optimization problem.", "Employment", False),
    ("Operations Research Scientist Jan 2018 – Jan 2023.", "Independent project", False),
    ("Software Engineer Jan 2018 – Jan 2023. Implemented one optimization routine.", "Employment", False),
    ("Operations Research Scientist Jan 2018 – Jan 2021.", "Employment", True),
    ("3 years of experience in mathematical programming.", "Employment", True),
])
def test_methods_or_setting_alternatives_do_not_cancel_specialist_duration(score_posting, method, origin, qualified):
    result, _ = score_posting(RESEARCH, degree="MSc in Mathematics", method=method, origin=origin)
    assert (result["fit"] >= 8) is qualified
    if not qualified:
        assert "optimization" in result["reason"]


def test_compensation_preference_is_independent_of_fit(score_posting):
    body = (
        "Responsibilities\nLead operational analysis and cross-functional strategy projects.\n"
        "We're excited about you because…\nYou have 2–4 years of experience in operations or consulting.\n"
        "Bachelor's degree\nCompensation\nAnnual base salary range:\n"
    )
    for pay in ("$73,000–$105,000", "$120,000–$148,000"):
        result, _ = score_posting(body + pay, track="biz", title="Business Operations Analyst",
                                  method="Led operations strategy projects for a consulting team.")
        assert result["fit"] == 8


@pytest.mark.parametrize(("requirement", "credential", "missing"), [
    ("CPA preferred", "BA", False),
    ("CPA required", "CPA candidate", True),
    ("Active CPA required", "Worked with a CPA on audits", True),
    ("CPA or CFA", "Chartered Financial Analyst", False),
    ("PMP certification", "Business degree", True),
    ("Professional engineering license required", "Expired PE license", True),
    ("Active RN license", "Registered Nurse", False),
    ("Must hold a medical license", "Bachelor of Science", True),
    ("Experience with MS Office and master data management", "Bachelor of Arts", False),
])
def test_required_credential_vs_preferences_or_equivalency(score_posting, requirement, credential, missing):
    result, _ = score_posting(
        "Responsibilities\nDesign pricing experiments.\nMinimum qualifications\n" + requirement,
        degree=credential,
    )
    assert result["fit"] == (3 if missing else 8)


def test_specialist_floor_cannot_hide_behind_a_longer_generic_floor(score_posting):
    result, _ = score_posting(
        "Qualifications\n4 years of relevant experience.\n2 years of data science experience.\n"
        "Design pricing experiments.", method="Product Analyst Jan 2020 – Jan 2024. Designed pricing experiments.",
    )
    assert result["fit"] < 8 and "2 years of data science" in result["reason"]
    assert not _scope_gap("2 years of search engine optimization experience.", "Managed SEO.", "Employment")


def test_irrelevant_bullets_cannot_establish_direct_method_match(score_posting):
    result, _ = score_posting("Responsibilities\nDesign controlled experiments.", method="Managed project schedules.")
    assert result["fit"] < 8 and "Direct match" not in result["reason"]
    result, attempts = score_posting("Responsibilities\nDesign controlled experiments.")
    assert result["fit"] >= 8 and "randomized experiments" in result["reason"]
    assert attempts[1]["displayed_evidence"] == {"requirement": 1, "resume_id": "method"}


def test_parenthesized_qualifications_keep_preferred_years_separate(score_posting):
    body = (
        "Responsibilities\nDesign pricing experiments.\nWhat you need (Minimum Qualifications):\n"
        "Advanced degree (PhD or ABD) in a quantitative field\n"
        "Successful completion of interview required to meet job qualifications\n"
        "Extra strengths (Preferred Qualifications):\n6+ years of experience in analytics"
    )
    result, _ = score_posting(body, degree="Bachelor of Science")
    assert result["fit"] == 8 and result["years_required"] is None
    assert "interview" not in str(result["assessment"]["checks"])


def test_definition_duty_gets_substantive_review_but_accountability_still_matters(score_posting):
    body = ("Responsibilities\nDefine metrics, analyze results and design experiments.\n"
            "Requirements\n4+ years of experience in consulting or analytics.")
    score, attempts = score_posting(body, method="Created product KPIs and designed pricing experiments.")
    assert [a["stage"] for a in attempts] == ["work", "qualifications", "evidence", "scope"]
    assert score["fit"] == 8
    assert all(c["support"] == "meets" for c in score["assessment"]["checks"])
    ownership, _ = score_posting(body.replace("Define metrics", "Own metrics"))
    assert ownership["fit"] < 8 and "metrics ownership" in ownership["reason"]


def test_profile_total_is_independent_of_filters_and_legacy_bound(tmp_path):
    from jobagent.pipeline.triage import load_profile

    path = tmp_path / "profile.yaml"
    profile = {"bullets": [{"id": "a", "text": "Designed cost forecasts."}]}
    for update, expected in (({}, None), ({"experience_years_upper_bound": 5}, 5),
                             ({"professional_experience_years": 4}, 4), ({"professional_experience_years": 7}, 7)):
        profile.update(update)
        path.write_text(json.dumps(profile))
        assert load_profile(path).professional_experience_years == expected


@pytest.mark.parametrize(("changes", "status"), [
    ({}, "active"),
    ({"id": "another-job"}, "unverified"),
    ({"title": "Another Title"}, "unverified"),
    ({"isListed": False}, "unverified"),
    ({"applicationDeadline": "2026-12-05"}, "closed"),
    ({"applicationDeadline": "unknown"}, "unverified"),
])
def test_nextplay_redirect_checks_ashby_published_job_and_deadline(changes, status):
    key = "00000000-1234-5678-abcd-000000000000"
    source = "https://nextplay.so/jobs/role"
    target = f"https://jobs.ashbyhq.com/Example/{key}"
    job = {"id": key, "title": TITLE, "isListed": True, "applicationDeadline": "2026-12-20", **changes}
    app = json.dumps({"posting": job, "organization": {"hostedJobsPageSlug": "Example"}})
    node = json.dumps({"@type": "JobPosting", "title": TITLE, "identifier": {"value": key}})
    body = (f'<script type="application/ld+json">{node}</script>'
            f'<script nonce="test">window.__appData = {app}</script>')
    get, calls = serve({
        source: (200, {}, f"<h1>{TITLE}</h1><a href='/jobs/role/apply'>Apply</a>"),
        source + "/apply": (307, {"location": target}, ""),
        target: (200, {}, body),
    })
    result = PROBE(source, TITLE, NOW.timestamp(), fetch=get)
    assert result.status == status and result.destination == target
    assert calls == [source, source + "/apply", target]
    if status == "active":
        assert result.valid_until == av.deadline(job["applicationDeadline"])
    assert av._page_status(body, URL, TITLE, NOW.timestamp()).status == "unverified"
    assert av._page_status(body.replace(key, "new", 1), target, TITLE, NOW.timestamp()).status == "unverified"
