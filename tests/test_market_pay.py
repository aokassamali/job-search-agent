from collections import defaultdict
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
import json

import httpx
import pytest

from jobagent.cli import main
from jobagent.db import SCORE_REVISION, connect_db, initialize_db, read_stored_jobs, save_job_score, save_jobs
from jobagent.discord_bot import _pick_embed
from jobagent.pipeline.filters import filter_database, load_filter_policy
from jobagent.pipeline.locations import classify_location
from jobagent.pipeline.markets import SEARCH_LOCATIONS
from jobagent.pipeline.normalize import Job, normalize_posting
from jobagent.pipeline.pay import Band, annual_band, assess_salary, encode_bands
from jobagent.pipeline.selection import read_daily_picks, select_daily
from jobagent.sources import ashby, greenhouse, himalayas, lever
from jobagent.sources.boards import Board
from jobagent.sources.common import PublicBoardClient, RawPosting
from jobagent.sources.hiringcafe_mcp import detail_posting, searches_for


@pytest.fixture
def cfg(sample_data):
    return sample_data.parent / "config.yaml"


@pytest.mark.parametrize("location", [
    "New York, NY", "New York City", "Newark, NJ", "Jersey City, NJ", "New Brunswick, NJ", "Princeton, NJ",
    "Camden, NJ", "Cherry Hill, NJ", "Redmond, WA", "Lexington, MA", "Evanston, IL",
    "Tysons, VA", "Reston, VA", "Washington, DC", "Bethesda, MD", "Round Rock, TX", "Plano, TX", "Sugar Land, TX",
    "Cary, NC", "Durham, NC", "Alpharetta, GA", "Burbank, CA", "Irvine, CA", "Carlsbad, CA",
    "Minneapolis–Saint Paul, Minnesota", "Minneapolis, MN", "Denver, CO", "Boulder, CO",
    "Colorado Springs, CO", "Fort Collins, CO", "Sunnyvale, CA", "SF Bay Area", "United States, CA, Oakland",
    "London, UK | Boston, MA", "LA, CA",
])
def test_office_markets_include_suburbs(cfg, location):
    assert classify_location(location, "", markets=load_filter_policy(cfg).markets) == "target_market"


@pytest.mark.parametrize("location", [
    "New York State", "NY", "Colorado", "Minnesota", "New Jersey", "Albany, NY", "Buffalo, NY",
    "Duluth, MN", "Pueblo, CO", "Grand Junction, CO", "Miami, FL", "Philadelphia, PA", "Atlantic City, NJ",
    "Sioux Falls, SD", "Orange County, FL", "Dallas, OR", "Boston, UK", "Seattle, Canada",
])
def test_statewide_or_outside_locations_do_not_qualify(cfg, location):
    assert classify_location(location, "", markets=load_filter_policy(cfg).markets) != "target_market"


@pytest.mark.parametrize(("description", "reason", "label"), [
    ("Base salary: $70k–$95k", "eligible", "range crosses your floor"),
    ("Pay range: $78k to $80k", "eligible", "range crosses your floor"),
    ("Annual salary: $80,000", "eligible", "$80,000"),
    ("Base pay: $60,000–$79,999", "salary_below_floor", "$79,999"),
    ("Base salary $65,000 and bonus $100,000 per year", "salary_below_floor", "$65,000"),
    ("Salary: $70k base and $100k OTE annually", "salary_below_floor", "$70,000"),
    ("We raised $4 million and offer a $2,000 learning stipend.", "eligible", "undisclosed"),
    ("Total compensation: $155,000 annually, including equity.", "eligible", "unverified"),
    ("Base salary: CAD $95,000–$110,000 annually", "eligible", "unverified"),
    ("Base salary starts from $60,000 per year", "eligible", "floor unverified"),
    ("Base pay up to $75,000 annually", "salary_below_floor", "up to"),
    ("Competitive compensation", "eligible", "undisclosed"),
    ("Pay range: $34/hour for 40 hours/week", "salary_below_floor", "$70,720"),
    ("Pay range: $35–$45/hour", "eligible", "annualized hourly"),
    ("Pay range: $50/hour for 20 hours/week", "salary_below_floor", "$52,000"),
    ("Part-time. Pay range: $50/hour", "eligible", "unverified"),
])
def test_floor_uses_base_pay_and_labels_uncertainty(cfg, description, reason, label):
    status, display = assess_salary(None, description, 80_000, load_filter_policy(cfg).markets, "Austin, TX")
    assert status == reason and label in display


def test_pay_and_location_must_match_the_same_option(cfg):
    p = load_filter_policy(cfg)
    bands = encode_bands([Band(60000, 74000, "Austin, TX"), Band(95000, 105000, "Miami, FL")])
    assert assess_salary(bands, "", 80000, p.markets, "Austin, TX; Miami, FL")[0] == "salary_below_floor"
    assert assess_salary(encode_bands([Band(85000, 97500, "Massachusetts")]), "", 80000, p.markets, "Cambridge, MA")[0] == "eligible"
    status, label = assess_salary(encode_bands([Band(85000, 97500, "Sacramento, CA")]), "", 80000, p.markets, "Irvine, CA")
    assert status == "eligible" and "unverified" in label


def test_undisclosed_pay_in_a_second_eligible_office_keeps_the_job(cfg):
    markets = load_filter_policy(cfg).markets
    pay = encode_bands([Band(60_000, 75_000, "Austin, TX")])
    decision, label = assess_salary(pay, "", 80_000, markets, "Austin, TX; Seattle, WA")
    assert decision == "eligible" and "undisclosed for another eligible location" in label
    assert assess_salary(pay, "", 80_000, markets, "Austin, TX; Miami, FL")[0] == "salary_below_floor"


def test_structured_hourly_pay_respects_the_published_schedule():
    assert annual_band(45, 50, "USD", "per-hour-wage", work_schedule="20 hours per week") == Band(46_800, 52_000, hourly=True)
    assert annual_band(45, 50, "USD", "1 HOUR", work_schedule="PartTime") is None
    assert greenhouse._pay_ranges([{"title": "Pay range", "blurb": "Annual on-target earnings",
                                    "min_cents": 9_000_000, "max_cents": 12_000_000, "currency_type": "USD"}], "") is None
    raw = RawPosting("Data Analyst", "https://example.org/role", "Hourly rate: $45–$55/hr",
                     ("Remote, United States",), employment_type="PartTime")
    assert normalize_posting(Board("Example", "ashby", "ex"), raw).salary_bands == "[]"


def test_greenhouse_national_salary_and_unrelated_hourly_benefits(cfg):
    national = "The national base pay range in the United States, including Illinois and Colorado."
    band = {"title": national, "currency_type": "USD", "min_cents": 7_480_000, "max_cents": 11_000_000,
            "blurb": "Base salary varies by office. For hourly employees, paid time off accrues per hour worked."}
    encoded = greenhouse._pay_ranges([band], "")
    decision, label = assess_salary(encoded, "", 80_000, load_filter_policy(cfg).markets, "San Francisco, CA")
    assert decision == "eligible" and "$74,800–$110,000 USD annual base" in label and "crosses" in label
    small = dict(band, min_cents=6_000_000, max_cents=7_500_000)
    assert assess_salary(greenhouse._pay_ranges([small], ""), "", 80_000, (), "")[0] == "salary_below_floor"


def test_explicit_exclusions_are_base_salary_in_metadata_text_and_legacy_cache(cfg):
    title = "Annual base salary range (excluding equity and bonus):"
    blurb = "Total compensation may also include stock and benefits."
    description = f"{blurb}\n{title}\n$124,300—$155,600 USD"
    band = {"title": title, "currency_type": "USD", "min_cents": 12_430_000,
            "max_cents": 15_560_000, "blurb": blurb}
    structured = greenhouse._pay_ranges([band], description)
    assert structured
    posting = RawPosting("Data Analyst", "https://example.org/role", description, ("Remote - US",))
    parsed = normalize_posting(Board("Sample", "greenhouse", "sample"), posting)
    assert parsed.salary_bands != "[]"
    for encoded, text in [(structured, ""), (parsed.salary_bands, ""), ("[]", description), (None, description)]:
        assert assess_salary(encoded, text, 80_000, load_filter_policy(cfg).markets, "Remote - US") == (
            "eligible", "$124,300–$155,600 USD annual base",
        )
    assert assess_salary("[]", f"{title}\n$65,000–$77,000", 80_000, ())[0] == "salary_below_floor"
    assert assess_salary("[]", "Base pay $53/hour", 80_000, ())[1].endswith("unverified")


@pytest.mark.parametrize("label", [
    "Total compensation (excluding equity and bonus)", "Annual base pay including bonus and equity",
    "Annual base pay and commissions", "Annual base salary (including equity)",
])
def test_mixed_pay_cannot_masquerade_as_explicit_base(label):
    band = {"title": label, "currency_type": "USD", "min_cents": 10_000_000, "max_cents": 14_000_000}
    assert greenhouse._pay_ranges([band], "") is None
    assert "unverified" in assess_salary("[]", label + ":\n$100,000–$140,000 USD", 80_000, ())[1]


def test_ashby_resolves_the_worksite_from_each_office_address(cfg):
    def office(label, city, state):
        return {"location": label, "address": {"postalAddress": {
            "addressLocality": city, "addressRegion": state, "addressCountry": "United States"}}}

    markets = load_filter_policy(cfg).markets
    job = {**office("New York", "new york", "new york"), "title": "Data Analyst",
           "applyUrl": "https://example.org/role", "secondaryLocations": [office("Seattle Office", "Seattle", "WA")]}
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"jobs": [job]}))) as http:
        posting, = ashby.fetch(Board("Example", "ashby", "ex"), PublicBoardClient(http))
    assert posting.locations == ("New York, New York, United States", "Seattle, WA, United States")
    assert all(classify_location(label, "", markets=markets) == "target_market" for label in posting.locations)
    assert classify_location(ashby._location(office("New York", "Albany", "New York"), False), "",
                             markets=markets) != "target_market"
    assert ashby._location({"location": "New York"}, False) == "New York"
    assert ashby._location(office("US-CA-Dublin", "Dublin", "California"), False) == "Dublin, California, United States"
    assert ashby._location(office("Remote, Canada", "Seattle", "WA"), True) == "Remote, Canada"


def test_all_filters_apply_to_unscored_scored_and_pending_deliveries(database, cfg, postings, capsys):
    now = datetime.now(UTC)
    base = replace(Job(**postings[0]), title="Data Analyst", location="Jersey City, NJ", posted_at=now.isoformat())
    examples = [
        ("Eligible", "Data Analyst", "Princeton, NJ", "Base salary: $70,000–$95,000"),
        ("Too low", "Data Analyst", "Seattle, WA", "Base salary: $60,000–$75,000"),
        ("Wrong market", "Data Analyst", "Albany, NY", "Base salary: $120,000"),
        ("Seniority", "Data Analyst", "Boston, MA", "Requires 7 years of relevant experience."),
        ("Wrong duties", "Receptionist", "Chicago, IL", "Answer the telephone."),
        ("No pay", "Data Analyst", "Remote, United States", "Prepare analytics and dashboards."),
    ]
    policy = load_filter_policy(cfg)
    for index, (company, title, location, description) in enumerate(examples, 1):
        job = replace(base, company=company, title=title, location=location, raw_text=description,
                      url=f"https://example.org/{index}", dedupe_key=str(index))
        assert save_jobs(database, [job]) == 1
    decisions = filter_database(database, policy, now=now)
    assert [decision.reason for decision in decisions] == [
        "eligible", "salary_below_floor", "outside_location",
        "required_experience_above_limit", "title_mismatch", "eligible",
    ]
    for job_id in range(1, 7):
        save_job_score(database, job_id, "fixture", {
            "track": "da", "fit": 8, "work_alignment": 8, "years_required": None,
            "work_mode": "hybrid", "reason": "Evidence", "evidence": [], "flags": [],
        })
    with connect_db(database) as conn:
        conn.execute("INSERT INTO picks(job_id,pick_date,track,rank,score_revision) VALUES (2,?,'da',1,?)",
                     (policy.pick_date(now), SCORE_REVISION))
    assert not read_daily_picks(database, cfg, now=now)[0].picks
    result = select_daily(database, cfg, set(), now=now)
    assert {pick.job_id for pick in result.picks} == {1, 6}
    crossing = next(pick for pick in result.picks if pick.job_id == 1)
    assert "range crosses" in _pick_embed(crossing, "test").description
    assert main(["--data-dir", str(database.parent), "select", "--config", str(cfg)]) == 0
    assert "Base pay undisclosed" in capsys.readouterr().out


def test_company_board_adapters_read_disclosed_base_pay():
    gh_job = {
        "title": "Data Analyst", "absolute_url": "https://example.org/1", "location": {"name": "Austin, TX"},
        "pay_input_ranges": [{"min_cents": 6_000_000, "max_cents": 7_900_000, "currency_type": "USD",
                              "title": "Remote Salary Range"}],
    }
    ashby_components = [
        {"compensationType": "Bonus", "currencyCode": "USD", "minValue": 150_000, "maxValue": 200_000, "interval": "1 YEAR"},
        {"compensationType": "Salary", "currencyCode": "USD", "minValue": 60_000, "maxValue": 79_000, "interval": "1 YEAR"},
    ]
    ashby_job = {
        "title": "Data Analyst", "applyUrl": "https://example.org/2", "descriptionPlain": "Use SQL.",
        "location": "Remote", "isRemote": True, "address": {"postalAddress": {"addressCountry": "US"}},
        "compensation": {"compensationTiers": [{"title": "Zone A", "components": ashby_components}]},
    }
    lever_job = {
        "text": "Data Analyst", "applyUrl": "https://example.org/3", "categories": {"location": "Remote"},
        "country": "US", "workplaceType": "remote",
        "salaryRange": {"min": 60_000, "max": 79_000, "currency": "USD", "interval": "per-year-salary"},
    }

    def respond(request):
        if request.url.host == "boards-api.greenhouse.io":
            assert request.url.params["pay_transparency"] == "true"
            return httpx.Response(200, json={"jobs": [gh_job]})
        if request.url.host == "api.ashbyhq.com":
            assert request.url.params["includeCompensation"] == "true"
            return httpx.Response(200, json={"jobs": [ashby_job]})
        assert request.url.host == "api.lever.co"
        return httpx.Response(200, json=[lever_job])

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        client = PublicBoardClient(http, interval_seconds=0)
        for source, adapter in (("ashby", ashby), ("lever", lever), ("greenhouse", greenhouse)):
            posting, = adapter.fetch(Board("Example", source, "example"), client)
            assert assess_salary(posting.salary_bands, posting.description, 80_000, ())[0] == "salary_below_floor"
            if source != "greenhouse":
                assert posting.locations == ("Remote, United States",)


def test_aggregator_adapters_read_disclosed_base_pay():
    _, job = himalayas._parse_job({
        "title": "Data Analyst", "companyName": "Ex", "guid": "https://himalayas.app/companies/ex/jobs/da",
        "description": "Use SQL.", "pubDate": 1796937116, "locationRestrictions": ["United States"],
        "timezoneRestrictions": [-8], "minSalary": 60_000, "maxSalary": 79_000,
        "currency": "USD", "salaryPeriod": "annual",
    })
    assert assess_salary(job.salary_bands, job.raw_text, 80_000, ())[0] == "salary_below_floor"
    message = (
        "# [Data Analyst](https://hiringcafe.com/job/x)\n**Ex**\n"
        "- **Job ID:** x\n- **Location:** Seattle, WA\n- **Salary:** $60K - $79K\n"
        "\n## Full description\nUse SQL."
    )
    _, raw = detail_posting({"content": [{"type": "text", "text": message}]}, "x")
    assert assess_salary(raw.salary_bands, raw.description, 80_000, ())[0] == "salary_below_floor"


def test_each_hiringcafe_track_rotates_through_all_metros_within_the_budget(cfg):
    policy = load_filter_policy(cfg)
    start = date(2026, 12, 10)
    locations = defaultdict(set)
    for day in range(160):
        searches = searches_for(cfg, start + timedelta(days=day))
        assert len(searches) <= 8
        for search in searches:
            args = search.arguments()
            if search.remote:
                assert args["workplace_types"] == ["Remote"] and args["location"] == "United States"
            else:
                assert args["workplace_types"] == ["Hybrid", "Onsite"]
                locations[search.track].add(args["location"])
            assert "min_salary" not in args
    expected = {SEARCH_LOCATIONS[key] for key in policy.markets} | {"United States"}
    assert set(locations) == {track.name for track in policy.tracks}
    assert all(seen == expected for seen in locations.values())


def test_migration_and_repeat_fetches_preserve_ids_and_salary_evidence(database, postings):
    job = replace(Job(**postings[0]), raw_text="Annual base salary: $60k–$70k")
    save_jobs(database, [job])
    with connect_db(database) as conn:
        conn.execute("ALTER TABLE jobs DROP COLUMN salary_bands")
        conn.execute("PRAGMA user_version=8")
    initialize_db(database)
    old = next(read_stored_jobs(database))
    assert assess_salary(old.posting.salary_bands, old.posting.raw_text, 80_000, ())[0] == "salary_below_floor"
    board = Board(job.company, "greenhouse", "ex")
    updated = normalize_posting(board, RawPosting(
        job.title, job.url, "Full description.", (job.location,),
        salary_bands=encode_bands([annual_band(85_000, 95_000, "USD", "year")]),
    ))
    assert save_jobs(database, [updated]) == 0
    assert save_jobs(database, [replace(updated, source="hiringcafe", salary_bands="[]")]) == 0
    saved = next(read_stored_jobs(database))
    assert saved.id == old.id
    assert saved.posting.salary_bands == updated.salary_bands


def test_sources_shows_effective_local_boards_and_aggregators_without_creating_a_db(tmp_path, cfg, capsys):
    (tmp_path / "companies.yaml").write_text(json.dumps({"companies": [
        {"name": "Example Employer", "ats": "lever", "board": "example"}
    ]}))
    assert main(["--data-dir", str(tmp_path), "sources", "--config", str(cfg)]) == 0
    report = capsys.readouterr().out
    assert "Direct company boards (1)" in report and "lever · Example Employer" in report
    assert "HiringCafe" in report and "Himalayas" in report and "Anthropic" not in report
    assert not (tmp_path / "agent.db").exists()


def test_general_office_label_can_be_resolved_by_an_explicit_worksite(cfg):
    markets = load_filter_policy(cfg).markets
    assert classify_location("Colorado", "This position is based in Denver, CO.", markets=markets) == "target_market"
    assert classify_location("Colorado", "This position is based in Austin, TX.", markets=markets) != "target_market"
    assert classify_location("Colorado", "Visit clients and colleagues in Denver, CO.", markets=markets) != "target_market"
    assert classify_location("Pueblo, CO", "Location: Boulder, CO", markets=markets) != "target_market"
