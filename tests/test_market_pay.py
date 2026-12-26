from collections import defaultdict
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
import json

import httpx
import pytest

from jobagent.cli import main
from jobagent.db import SCORE_REVISION, connect_db, initialize_db, read_stored_jobs, save_job_score, save_jobs
from jobagent.pipeline.filters import filter_database, load_filter_policy
from jobagent.pipeline.locations import classify_location
from jobagent.pipeline.markets import SEARCH_LOCATIONS
from jobagent.pipeline.normalize import Job, normalize_posting
from jobagent.pipeline.pay import Band, _region, _single_region, annual_band, assess_salary, encode_bands, text_bands
from jobagent.pipeline.selection import read_daily_picks, select_daily
from jobagent.sources import ashby, greenhouse, himalayas, lever
from jobagent.sources.boards import Board
from jobagent.sources.common import PublicBoardClient, RawPosting
from jobagent.sources.hiringcafe_mcp import detail_posting, searches_for


@pytest.fixture
def cfg(metro_config):
    return metro_config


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
    ("Analyze product metrics.\nAnnual salary\n$70,000", "salary_below_floor", "$70,000"),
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


@pytest.mark.parametrize("text,low,high", [
    ("The base pay for this role is expected to be between $80,000.00 and $120,000.00.", 80000, 120000),
    ("The salary range is between $70,000 and $120,000 per year.", 70000, 120000),
    ("Base pay between $70k and $120k", 70000, 120000),
    ("Base salary: from $70,000 up to $120,000", 70000, 120000),
    ("Pay ranges from $70,000 to $120,000", 70000, 120000),
    ("Base pay $70,000 per year up to $120,000", 70000, 120000),
    ("will begin at $213,000 and up to $295,000", 213000, 295000),
    ("between $61721.00 and $111584.75", 61721, 111584.75),
    ("between $155,600 and $230,300 per year", 155600, 230300),
    ("between $114,100 and $211,900 USD annually", 114100, 211900),
    ("between $79,000.00 and $119,000.00 per year. However, bonuses vary.", 79000, 119000),
    ("between USD 90,000 and USD 110,000", 90000, 110000),
])
def test_pay_ranges_in_words(text, low, high):
    assert text_bands(text) == (Band(low, high),)
    assert assess_salary(None, text, 80000, ())[0] == "eligible"
    assert assess_salary(None, text, high + 1, ())[0] == "salary_below_floor"


@pytest.mark.parametrize("words,dash", [
    ("between $35 per hour and $45", "$35–$45 per hour"),
    ("between $35 per hour and $45 per hour", "$35–$45 per hour"),
    ("between $35 and $45/hr for 20 hours/week", "$35–$45/hr for 20 hours/week"),
    ("from $5,500 up to $7,000 monthly", "$5,500–$7,000 monthly"),
    ("between $70 and 120k", "$70–120k"),
    ("is between $70k and $120k", "$70k–$120k"),
    ("between CAD $70k and $120k per year", "CAD $70k–$120k per year"),
    ("between $70k CAD and $120k per year", "$70k CAD–$120k per year"),
    ("between $70k and CAD $120k", "$70k–CAD $120k"),
    ("between $70k and $120k AUD", "$70k–$120k AUD"),
])
def test_word_ranges_keep_units_currency_and_region(words, dash):
    assert text_bands("Base pay in Oregon: " + words) == text_bands("Base pay in Oregon: " + dash)


@pytest.mark.parametrize("text,amount", [
    ("Base salary of $90,000 and a bonus of $20,000", 90000),
    ("Base salary between $150,000 and equity of $40,000", 150000),
    ("Base pay $100,000 and up to $20,000 in bonus", 100000),
    ("Base pay $100,000 and up to $120,000 in commission", 100000),
    ("$100,000 and up to $120,000 in commission", 100000),
    ("Base salary between $70,000 and $120,000 in equity", 70000),
    ("Salary $70,000 and $120,000", 70000),
    ("Salary between $70,000 and possibly $120,000", 70000),
    ("Salary between $90,000 and $70,000", 90000),
])
def test_word_ranges_keep_separate_amounts(text, amount):
    assert [(b.low, b.high) for b in text_bands(text)] == [(amount, amount)]


def test_word_ranges_require_pay_context_and_consistent_units():
    benefit = ("Education Assistance: Northwind contributes $100 monthly up to $10,000 lifetime maximum "
               "directly to the loan provider")
    assert text_bands(benefit) == (Band(1200, 1200), Band(None, 120000))
    assert text_bands("Base pay varies; Northwind contributes $100 monthly up to $200 monthly") == (
        Band(1200, 1200), Band(None, 2400))
    for unit in ("lifetime maximum", "quarterly", "per day"):
        assert text_bands(f"Base pay $100 monthly up to $200 {unit}") == (Band(1200, 1200), Band(None, 2400))
    assert text_bands("Base pay $100 monthly up to $200 per year") == (Band(1200, 1200), Band(None, 200))
    assert text_bands("Base pay $100 monthly up to $200 per month") == (Band(1200, 2400),)
    assert text_bands("from $70k up to $120k") == (Band(70000, 120000),)
    assert text_bands("$70k up to $120k") == ()


@pytest.mark.parametrize("wording,first,second", [
    ("is between $20k and", Band(20000, 20000), Band(100001, 100001)),
    ("$20k and up to", Band(20000, 20000), Band(None, 100001)),
    ("$20k up to", Band(20000, 20000), Band(None, 100001)),
    ("from $20k up to", Band(20000, None), Band(None, 100001)),
])
def test_only_worded_ranges_stop_at_five_times_the_low(wording, first, second):
    assert text_bands(f"Base pay {wording} $100,000 per year") == (Band(20000, 100000),)
    assert text_bands(f"Base pay {wording} $100,001 per year") == (first, second)


def test_five_times_hourly_rate_with_cents():
    assert text_bands("Base pay between $20.04 per hour and $100.20 hourly") == (
        Band(41683.20, 208416, hourly=True),)


@pytest.mark.parametrize("link", ["-", "to"])
def test_dash_and_to_ranges_keep_large_spreads(link):
    assert text_bands(f"$20k {link} $100,001") == (Band(20000, 100001),)


def test_ohio_pay_with_a_city_without_a_state_and_saved_singles():
    sentence = ("The base salary range for this position in Ohio (US-OH) at the start of employment is "
                "expected to be between $79,000.00 and $119,000.00 per year. However, the base salary "
                "offered is based on local factors")
    saved = '[[79000,79000,"",false],[119000,119000,"",false]]'
    for text in (sentence, sentence.replace("between $79,000.00 and", "$79,000.00 -")):
        assert text_bands(text) == (Band(79000, 119000, "Ohio"),)
        for location in ("Barberton, US", "Barberton", "Columbus, OH"):
            for encoded in (None, saved):
                assert assess_salary(encoded, text, 80000, (), location, scope="us", short=True) == (
                    "eligible", "$79,000 to $119,000")
        assert assess_salary(None, text, 80000, (), "Portland, OR", scope="us", short=True) == (
            "eligible", "Pay not listed")
        assert assess_salary(saved, text, 80000, (), "Portland, OR", scope="us", short=True) == (
            "eligible", "$119,000")
        assert assess_salary(saved, text, 130000, (), "Portland, OR; Columbus, OH", scope="us", short=True) == (
            "salary_below_floor", "$119,000")
        scoped = encode_bands([Band(79000, 79000, "Ohio"), Band(119000, 119000, "Ohio")])
        assert assess_salary(scoped, text, 80000, (), "Portland, OR", scope="us", short=True)[1] == "Pay not listed"


@pytest.mark.parametrize("tail,foreign_label", [
    ("at the commencement of employment will be", "this role {} at commencement of employment will be"),
    ("is", "this role {}"),
    ("is expected to range", "this role {} is expected to"),
])
def test_regional_pay_still_excludes_other_states_and_foreign_offices(tail, foreign_label):
    for place in ("California", "Toronto", "Canada"):
        text = f"The base salary for this role in {place} {tail} between $79,000 and $119,000."
        region = place if place == "California" else foreign_label.format(place)
        assert text_bands(text) == (Band(79000, 119000, region),)
        assert assess_salary(None, text, 80000, (), "Columbus, OH", scope="us", short=True)[1] == "Pay not listed"


@pytest.mark.parametrize("state,location", [("Virginia", "Richmond, VA"), ("North Carolina", "Raleigh, NC")])
@pytest.mark.parametrize("amount,expected", [
    ("$95,000 - $120,000", ("eligible", "$95,000 to $120,000")),
    ("$60,000 - $75,000", ("salary_below_floor", "$60,000 to $75,000")),
])
def test_position_based_in_a_state_keeps_text_pay(state, location, amount, expected):
    text = f"The base pay range for this position based in {state} is {amount} per year."
    assert assess_salary(None, text, 80000, (), location, scope="us", short=True) == expected


def test_primary_location_keeps_text_pay():
    text = ("The base pay range for the primary location of South San Francisco, CA "
            "is $110,000 - $150,000 per year.")
    assert assess_salary(None, text, 80000, (), "South San Francisco, CA", scope="us", short=True) == (
        "eligible", "$110,000 to $150,000")


@pytest.mark.parametrize("location", ["New York, NY", "Remote, United States"])
def test_saved_state_lists_keep_the_pre_4h_label_and_floor(location):
    east = "Washington, DC, Massachusetts, New York, New Jersey, or Washington"
    central = ("Iowa, Kansas, Kentucky, Maine, Mississippi, Missouri, Nebraska, North Carolina, Ohio, "
               "South Carolina, South Dakota, Tennessee, Utah, or Wisconsin")
    text = ("The base pay for this role in California is: $244,850 - $321,366 per year.\n"
            f"The base pay for this role in {east} is: $233,720 - $306,758 per year.\n"
            f"The base pay for this role in {central} is: $200,332 - $262,935 per year.")
    saved = encode_bands([Band(244850, 321366), Band(233720, 306758, f"this role {east} is"),
                          Band(200332, 262935, f"{central} is")])
    assert [b.region for b in text_bands(text)[1:]] == [f"this role {east} is", f"{central} is"]
    # 6d32a0a left the first band unscoped. Pin both sides of its maximum.
    assert assess_salary(saved, text, 80000, (), location, scope="us", short=True) == (
        "eligible", "$244,850 to $321,366")
    assert assess_salary(saved, text, 310000, (), location, scope="us") == (
        "eligible", "$244,850–$321,366 USD annual base · range crosses your floor")
    assert assess_salary(saved, text, 321367, (), location, scope="us", short=True) == (
        "salary_below_floor", "$244,850 to $321,366")


@pytest.mark.parametrize("location,link", [
    ("New York, NY", "and"), ("Miami, FL", "and"), ("New York, NY", "or"),
    ("New York, NY", "plus"), ("New York, NY", "with"),
])
@pytest.mark.parametrize("amount", ["$85,000 - $110,000", "between $85,000 and $110,000"])
def test_last_state_in_a_list_does_not_claim_the_whole_pay_range(location, link, amount):
    text = ("The base pay for this role in the states of California, Connecticut, New Jersey, New York, "
            f"{link} Washington is: {amount} per year. The base pay for this role in all other "
            "locations is: $70,000 - $78,000 per year.")
    for saved in (None, '[[85000,110000,"",false],[70000,78000,"",false]]'):
        assert assess_salary(saved, text, 80000, (), location, scope="us", short=True) == (
            "eligible", "$85,000 to $110,000")


@pytest.mark.parametrize("label", [
    "Travel and lodging. The base pay for this role in Colorado is: ",
    "The base pay for this role in Colorado is:\n",
])
def test_complete_pay_region_still_gets_sentence_cleanup(label):
    assert text_bands(label + "$85,000 - $110,000") == (Band(85000, 110000, "Colorado"),)


@pytest.mark.parametrize("place", ["Colorado", "Washington, DC", "New York, NY", "Portland, OR"])
def test_only_a_single_state_loses_sentence_words(place):
    label = f"this role in {place} is"
    assert _single_region(label) == place
    assert _region(label) == (place if place == "Colorado" else f"this role {place} is")


@pytest.mark.parametrize("places", [
    "Iowa, Kansas", "California or Oregon", "New York, NY, and Boston, MA", "Ohio (US-OH), KS",
])
def test_multiple_pay_regions_keep_sentence_words(places):
    assert _region(f"The base pay for this role in {places} is:") == f"this role {places} is"


@pytest.mark.parametrize("saved", [[70000], [70000, 120000], [120000, 70000]])
def test_saved_singles_give_way_to_a_matching_text_range(saved):
    text = "The salary range is between $70,000 and $120,000 per year."
    encoded = encode_bands([Band(n, n) for n in saved])
    assert assess_salary(encoded, text, 80000, ()) == (
        "eligible", "$70,000–$120,000 USD annual base · range crosses your floor")
    assert assess_salary(encoded, text, 120001, ())[0] == "salary_below_floor"


def test_saved_pay_needs_a_matching_lower_end_and_region():
    text = "Base salary in Oregon: between $70,000 and $120,000"
    for band in (Band(60000, 70000), Band(69000, 69000), Band(120000, 120000),
                 Band(70000, 70000, "California"), Band(70000, None)):
        encoded = encode_bands([band])
        assert assess_salary(encoded, text, 80000, ()) == assess_salary(encoded, "", 80000, ())
    saved = encode_bands([Band(70000, 70000, "Oregon"), Band(120000, 120000),
                          Band(55000, 65000, "California")])
    assert assess_salary(saved, text, 80000, (), "Portland, OR", short=True, scope="us") == (
        "eligible", "$70,000 to $120,000")
    assert assess_salary(saved, text, 80000, (), "Sacramento, CA", scope="us")[0] == "salary_below_floor"
    assert assess_salary(saved, "Salary $70,000", 80000, (), short=True) == ("eligible", "$120,000")


def test_saved_singles_keep_their_region_and_hourly_basis():
    for region in ("OR", "Oregon: between", "between"):
        saved = encode_bands([Band(72800, 72800, region, True)])
        text = "Base pay in Oregon is between $35 per hour and $45."
        assert assess_salary(saved, text, 80000, (), "Portland, OR", scope="us", short=True) == (
            "eligible", "$72,800 to $93,600 annualized")
        assert assess_salary(saved, "Salary between $72,800 and $90,000", 80000, ())[0] == "salary_below_floor"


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
    assert "range crosses" in crossing.pay_label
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
