"""Nationwide office eligibility, remote eligibility by state and shared consumers."""
from dataclasses import replace
from datetime import timedelta
import json
from types import SimpleNamespace

import pytest

from jobagent import demo, today
from jobagent.cli import main
from jobagent.db import connect_db, save_job_score, save_jobs
from jobagent.pipeline.discovery import import_cached
from jobagent.pipeline.filters import detail_priority, filter_database, load_filter_policy
from jobagent.pipeline.pay import Band, encode_bands
from jobagent.pipeline.selection import select_daily
from jobagent.pipeline.source_pilot import store_records
from jobagent.pipeline.us_locations import arrangement, resolve_us
from jobagent.sources.hiringcafe_mcp import searches_for
from jobagent.sources.pilot_feeds import freehire_record, headcount_record, stamp
from test_discovery_fallback import DAY, NOW, free_row, head_row, save_cached, score_for


@pytest.fixture
def nationwide(sample_data):
    return sample_data.parent / "config.yaml"


@pytest.mark.parametrize("label", [
    "US", "USA", "U.S.", "United States", "United States of America", "LA", "Iowa", "Idaho",
    "New Mexico", "US-CA-San Clemente", "Sterling, US", "Erlanger, KY, US, 41018",
    "Texas, Texas, US", "Boston, Mass, US", "Oakland, Calif.", "New York, N.Y.", "New York",
    "New York City Office", "Oakland", "Seattle, King County", "Grand Central, Manhattan",
    "Greater Orlando", "Indianapolis", "New Orleans", "Las Vegas", "Charlotte", "Brooklyn",
    "King County", "Cook County, IL", "Vancouver, WA, USA", "London, KY, US", "El Paso TX",
    "Aurora, CO", "Madison, Wis.", "Washington, D.C.", "Omaha, Nebraska", "Portland, OR",
    "Example City, Sample County", "Quiet Falls, Green Valley County", "AL - Example City",
    "WI Example City", "Chicago (35 W. Example Dr.)", "NYC Global HQ", "HQ: San Francisco",
    "NASHVILLE SALES OFFICE", "Washington DC-Baltimore Area",
])
def test_us_sites(nationwide, label):
    assert load_filter_policy(nationwide).location_status(label, "") == "us_office"


@pytest.mark.parametrize("label", [
    "Chennai, TN", "Remote, Mexico", "Vancouver, BC", "Cambridge, UK", "Tbilisi, Georgia",
    "Georgia, Tbilisi", "London, ON", "Berlin, DE", "Toronto, ON; Hyderabad, India",
    "Melbourne, Australia", "Remote, Canada", "Dublin, Ireland / Paris, France",
    "Chennai, TN (Hybrid)", "Remote, Chennai, TN", "Tbilisi, Georgia (Hybrid)", "Bangalore, Karnataka, IN",
    "Delhi, IN", "London, UK | Chennai, TN | Tbilisi, Georgia",
    "Virgin Islands, U.S.", "South Georgia and the South Sandwich Islands",
    "Argentina, Brazil, Chile, Colombia, Peru, South Georgia and the South Sandwich Islands, "
    "Trinidad and Tobago, Uruguay, Virgin Islands, U.S.",
    "Remote | Mexico | Caribbean | South Georgia and the South Sandwich Islands | Virgin Islands, U.S. | Peru",
])
def test_foreign_sites_cannot_be_rescued_by_incidental_us_text(label):
    body = "Our US employees earn USD $95,000. Our sales office is in Chicago."
    assert resolve_us(label, body).status == "outside"


@pytest.mark.parametrize("label,body,status", [
    ("Remote, Georgia, USA", "", "outside"),
    ("Remote, Illinois", "", "outside"),
    ("Remote, New York City", "", "us_remote"),
    ("Remote, New York", "", "outside"),
    ("Remote - New York", "", "outside"),
    ("Remote, Canada, United States", "", "us_remote"),
    ("Remote", "Remote (US or Canada, excluding Quebec)", "us_remote"),
    ("Nationwide Remote", "Applicants must be authorized to work for any employer in the U.S.", "us_remote"),
    ("Remote, all", "We are only able to hire employees who currently reside in AZ, CA, CO, NY or Ontario, Canada. "
                    "Hourly employees must reside in AZ or CO.", "us_remote"),
    ("Remote - Illinois", "", "outside"),
    ("Remote - Illinois", "Open to applicants anywhere in the US.", "us_remote"),
    ("Remote - Illinois", "You can work nationwide.", "us_remote"),
    ("Remote, Atlanta, GA", "Candidates must reside in Illinois.", "outside"),
    ("Remote, Atlanta, GA", "Candidates must reside in Illinois before starting.", "outside"),
    ("Remote, Boston, MA", "Remote work is only available in Illinois.", "outside"),
    ("Remote, Boston, MA", "Remote work is available in Illinois.", "us_remote"),
    ("Remote, Atlanta, GA", "Employees must live within 70 miles of Springfield.", "outside"),
    ("Remote, Boston, MA", "You must live in Boston.", "outside"),
    ("Remote, Ann Arbor, MI", "Must live within 30 miles of Oakland, CA.", "us_remote"),
    ("Remote, Boston, MA", "Hybrid remote in Boston. Our budget is limited to Massachusetts.", "us_remote"),
    ("Remote, US", "Must reside in one of the following approved states: California, Colorado, Connecticut.", "us_remote"),
    ("Remote, Illinois", "Must live in one of the following: Illinois or California.", "us_remote"),
    ("Remote, US", "Applicants must reside in approved states:\n• Nevada\n• California\n• Texas", "us_remote"),
    ("Remote, US", "Must reside in one of the following:\n- Oregon\n- Nevada\n- Arizona", "outside"),
    ("Remote, US", "Must reside in one of the following approved states:\n"
                   "Connecticut, Colorado, Rhode Island, South Carolina, North Carolina, New York, New Jersey, "
                   "Pennsylvania, Washington, Oregon, Vermont, California.", "us_remote"),
    ("Remote, US", "You must live in one of the following states:\n* NY\n* OR\n* CA", "us_remote"),
    ("Remote, US", "You must reside in one of these states: California, Maine.", "us_remote"),
    ("Remote, US", "You must reside in one of the following states: Georgia, Colorado, Connecticut.", "outside"),
    ("Atlanta, GA", "This is a fully remote role. You must reside in Illinois.", "outside"),
    ("Boston, MA", "100% remote. Applicants must live within 70 miles of Springfield.", "outside"),
    ("US remote", "Applicants must reside in Texas.", "outside"),
    ("Remote, all", "You must live in Arizona or Colorado to apply.", "outside"),
    ("United States", "This is a remote role. You must live in Ohio.", "outside"),
    ("Remote, US", "Available nationwide except California.", "outside"),
    ("Remote, Texas, Arizona", "", "outside"),
    ("Remote, US", "Must be located in the states of Oregon, California or Nevada.", "us_remote"),
    ("Remote, Texas, California, Nevada", "", "us_remote"),
    ("Remote, NY / CA / TX", "", "us_remote"),
    ("Remote, TX", "You can work on-site in Jacksonville, FL or remotely in Texas.", "us_office"),
    ("Remote, all", "This role is based in Raleigh, NC.", "us_remote"),
    ("Remote, all", "You must reside in the United States.", "us_remote"),
    ("Remote, United States", "Remote workers must reside in Canada.", "outside"),
    ("all", "Our job location is Reno, NV.", "us_office"),
    ("Remote, California", "", "us_remote"),
    ("Remote, United States", "", "us_remote"),
    ("Remote, New York City", "The role is remote across the United States.", "us_remote"),
    ("Remote, Georgia, USA", "Work remotely anywhere in the U.S.", "us_remote"),
    ("Remote, Georgia, USA", "Must be authorized to work in the United States.", "outside"),
    ("Remote, Illinois; On-site Charlotte, NC", "", "us_office"),
    ("Hybrid Omaha, NE / Remote, TX", "Remote applicants must live in Texas.", "us_office"),
    ("Remote, GA | Miami, FL", "", "us_office"),
    ("Remote, CA", "Must be based in the state of Texas.", "outside"),
    ("Remote, US", "This job is open only to residents of Illinois or Texas.", "outside"),
    ("Remote, all", "You must be located in California or Arizona.", "us_remote"),
    ("Remote", "Location: Remote, United States.", "us_remote"),
    ("United States", "Work fully remote from Oregon only.", "outside"),
    ("Remote, all", "Work remotely from anywhere in the US.", "us_remote"),
    (None, "This position is based in Indianapolis.", "us_office"),
    ("all", "Work location: Omaha, NE.", "us_office"),
    ("Cedar Square", "You will work on-site in Kansas City, MO.", "us_office"),
    ("Juniper House", "Applicants must be authorized to work in the U.S.", "us_office"),
    ("Remote, all", "US work authorization required.", "us_remote"),
    ("Nationwide Remote", "The annual base salary is USD $103,000.", "us_remote"),
    ("Nationwide Remote", "The base salary range for this position in the United States is $90,000 to $110,000.", "us_remote"),
    ("Remote, (Multiple States)", "US pay range is $90,000 to $110,000.", "us_remote"),
    ("Remote, (Multiple States)", "Base pay for US applicants is $85,000-$120,000.", "us_remote"),
    ("Remote, all", "This position is remote nationwide.", "uncertain"),
    ("Nationwide Remote", "Applicants need U.S. work authorization.", "us_remote"),
    ("Remote, (Multiple States)", "Must be authorized to work in the United States.", "us_remote"),
    ("Nationwide Remote", "We support remote work.", "uncertain"),
    ("Remote, (Multiple States)", "The salary is $97,000.", "uncertain"),
    ("Headquarters", "", "uncertain"),
    ("County Example", "", "uncertain"),
    ("", "US employees receive benefits. Annual salary USD $100,000.", "us_office"),
    (None, "Our customers live in Virginia. Salary $85,000.", "uncertain"),
    ("all", "Pay is USD $95,000 per year.", "uncertain"),
    ("Remote, all", "Join us to forecast demand.", "uncertain"),
    ("Juniper Systems", "Build tools for a US client.", "uncertain"),
    ("North Wing", "This role is based in London, UK.", "outside"),
    ("", "You will be located in our Indianapolis office.", "us_office"),
    ("", "This hybrid position is based out of Nashville, TN.", "us_office"),
    ("Remote", "The company has offices in Texas.", "uncertain"),
    ("Remote, all", "Our company has 20 employees. Join us!", "uncertain"),
    ("", "", "uncertain"),
])
def test_remote_restrictions_and_workplace_evidence(label, body, status):
    assert resolve_us(label, body).status == status


@pytest.mark.parametrize("label,body", [
    ("Atlanta, GA", "If this position is listed as remote, there may still be occasions when travel is required."),
    ("Boston, MA", "Join a growing remote team."),
    ("Atlanta, GA", "You will join a fully remote team. Hybrid role. You must live in Atlanta."),
    ("Ann Arbor, MI", "Hybrid, on-site and remote office environment."),
    ("Portland, OR", "Travel to remote or isolated sites."),
    ("Boston, Massachusetts, United States", "#LI-remote"),
    ("Atlanta, GA", "Hybrid remote in Atlanta, GA 30328"),
    ("Austin, TX", "Position Role Type: Remote"),
    ("Chicago, IL", "If this is a fully remote position, you must live in Texas."),
    ("Denver, CO", "This is a remote role. You must reside in Colorado."),
    ("Charlotte, NC", "You must reside in North Carolina."),
    ("Dallas, TX", "This is a fully remote position."),
    ("Hybrid Atlanta, GA", "Fully remote applicants must live in Texas."),
    ("On-site Boston, MA", "Remote employees must live within 70 miles of Springfield."),
    ("Remote, NY; Ann Arbor, MI", "Remote applicants must reside in New York."),
    ("Hybrid Omaha, NE / Remote, TX", "The remote role is limited to Texas."),
])
def test_us_office_stays_eligible_despite_remote_text(nationwide, label, body):
    policy = load_filter_policy(nationwide)
    assert policy.location_status(label, body) == "us_office"
    workplace = resolve_us(label, body, saved_mode="remote")
    assert workplace.mode != "remote" and not workplace.remote_city


def test_conditional_role_description_does_not_set_mode():
    assert arrangement("", "If this position is listed as remote, the role is fully remote.") is None
    assert arrangement("", "If this role is remote, travel is possible. This is a hybrid role.") == "hybrid"


@pytest.mark.parametrize("body,mode", [
    ("• Work with the office team.", None),
    ("Two days per week in the office.", "hybrid"),
    ("• One day in our offıce.", "hybrid"),
    ("This is an on-ſite position.", "onsite"),
])
def test_office_mode_preserves_case_insensitive_schedule_matches(body, mode):
    assert resolve_us("Chicago, IL", body).mode == arrangement("", body) == mode


@pytest.mark.parametrize("label,start", [
    ("London, UK; Hybrid Indianapolis, IN", "Hybrid · Indianapolis, IN"),
    ("Toronto, Canada | Oakland / Charlotte", "Oakland, CA; Charlotte, NC"),
    ("Chennai, TN, New Orleans, LA", "New Orleans, LA"),
    ("London, United Kingdom, New York, NY", "New York, NY"),
    ("Washington, D.C.", "Washington, DC"),
    ("US-CA-San Clemente", "San Clemente, CA"),
    ("New York, N.Y.", "New York, NY"),
    ("Seattle, King County", "Seattle, WA"),
    ("Grand Central, Manhattan", "Manhattan, NY"),
    ("New York City Office", "New York City, NY"),
    ("Remote, Atlanta, GA", "Remote · Atlanta, GA"),
    ("Ann Arbor, MI - Remote", "Remote · Ann Arbor, MI"),
    ("Remote, Boston, Massachusetts, United States", "Remote · Boston, MA"),
    ("NYC Global HQ", "New York City, NY"),
    ("NASHVILLE SALES OFFICE", "Nashville, TN"),
    ("WI Example City", "Example City, WI"),
    ("AL - Example City", "Example City, AL"),
    ("South Georgia and the South Sandwich Islands; Atlanta, GA", "Atlanta, GA"),
])
def test_us_sites_first(label, start):
    assert resolve_us(label, "").label.startswith(start)


def test_scope_replaces_city_settings_and_detail_priority(nationwide, market_config):
    legacy = load_filter_policy(market_config)
    assert legacy.location_status("Erlanger, KY", "") == "outside"
    cfg = json.loads(market_config.read_text())
    cfg["location"]["scope"] = "us"
    cfg["location"]["preferred_markets"] = json.loads(nationwide.read_text())["location"]["preferred_markets"]
    market_config.write_text(json.dumps(cfg))
    policy = load_filter_policy(market_config)
    assert policy == load_filter_policy(nationwide)
    assert policy.alignment_floor("Erlanger, KY", "", None, 7) == 7
    assert detail_priority("Data Analyst", "Erlanger, KY", "onsite", "2 years", policy) < 4
    assert detail_priority("Data Analyst", "Erlanger, KY", "remote", "2 years", policy) < 4
    assert detail_priority("Data Analyst", "Kentucky", "remote", "2 years", policy) == 4
    cfg["location"]["scope"] = "world"
    market_config.write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match="location.scope"):
        load_filter_policy(market_config)


def test_cafe_national_physical_scope_only(nationwide, metro_config):
    for i in range(8):
        day = DAY + timedelta(days=i)
        nationwide_plan = searches_for(nationwide, day)
        old_plan = searches_for(metro_config, day)
        assert len(nationwide_plan) == len(old_plan) > 0
        for new, old in zip(nationwide_plan, old_plan, strict=True):
            assert new == (old if old.remote else replace(old, physical_search="United States"))
            args = new.arguments()
            assert args["location"] == "United States" and "radius_miles" not in args
            assert args["workplace_types"] == (["Remote"] if old.remote else ["Hybrid", "Onsite"])


def test_cached_records_reconsidered_without_fetch_and_selected(database, nationwide, metro_config):
    save_cached(SimpleNamespace(db=database), free_row("Cedar", location="Erlanger, KY, US, 41018"),
                free_row("Bay", location="Chennai, TN"), free_row("Lake", location="all"))
    row = head_row("Fir")
    row["locations"][0]["value"].update(city="Indianapolis", region="US-IN")
    with connect_db(database.with_name("source-pilot.db")) as db:
        store_records(db, "headcount", [headcount_record(row)], stamp(NOW))
    assert import_cached(database, metro_config, NOW) == 0
    assert import_cached(database, nationwide, NOW) == 2
    assert import_cached(database, nationwide, NOW) == 0
    eligible = filter_database(database, load_filter_policy(nationwide), now=NOW)
    assert {item.job.posting.company for item in eligible if item.eligible} == {"Cedar", "Fir"}
    for item in eligible:
        save_job_score(database, item.job.id, "fixture", score_for(item.job.posting.company))
    picks = select_daily(database, nationwide, set(), now=NOW).picks
    assert {p.company for p in picks} == {"Cedar", "Fir"}
    assert all(p.fit == p.work_alignment == 8 for p in picks)


def test_pay_compares_only_eligible_us_sites(nationwide):
    policy = load_filter_policy(nationwide)
    assert policy.minimum_annual_base_usd == 80000
    bands = encode_bands([Band(50000, 75000, "Charlotte, NC"), Band(100000, 120000, "London, UK"),
                          Band(90000, 95000, "Nevada")])
    reason, pay = policy.salary(bands, "", "London, UK; Charlotte")
    assert reason == "salary_below_floor" and "75,000" in pay
    reason, pay = policy.salary(bands, "", "Charlotte; Las Vegas")
    assert reason == "eligible" and "95,000" in pay
    body = "Base salary for Dallas, TX: $60,000–$79,000\nBase salary for Chennai, TN: $100,000–$145,000"
    assert policy.salary(None, body, "Dallas")[0] == "salary_below_floor"
    cached = encode_bands([Band(60000, 79000, "Dallas, TX"), Band(100000, 145000)])
    assert policy.salary(cached, body, "Dallas")[0] == "salary_below_floor"
    body = "Base pay in California: $60,000-$75,000\nBase pay in Oregon: $96,000-$105,000"
    assert policy.salary(None, body, "US remote")[0] == "salary_below_floor"
    body = "Base pay in California: $90,000-$95,000\nBase pay in Oregon: $50,000-$60,000"
    assert policy.salary(None, body, "Portland, OR; Remote, Illinois")[0] == "salary_below_floor"
    assert policy.salary(None, body, "Portland, OR; Remote, United States")[0] == "eligible"
    assert policy.salary(bands, "This job is based in Charlotte, NC.", "United States")[0] == "salary_below_floor"


def test_today_list_and_detail_share_location_without_changing_scores(database, nationwide):
    demo.seed(database, now=NOW)
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET location='London, UK; Hybrid Indianapolis, IN' WHERE id=1")
    policy = load_filter_policy(nationwide)
    listing = today.respond(database, policy, {"action": "list"}, now=NOW)
    detail = today.respond(database, policy, {"action": "detail", "id": 1}, now=NOW)
    card = next(p for p in listing["picks"] if p["id"] == 1)
    assert card["location"] == detail["location"] == "Hybrid · Indianapolis, IN; London, UK"
    assert card["work"] == detail["work"] and card["fit"] == detail["fit"]


@pytest.mark.parametrize("label,place,city", [
    ("Remote, Atlanta, GA", "Atlanta, GA", "Atlanta"),
    ("Remote, New York, NY", "New York, NY", "New York City"),
    ("Remote, New York, NY, US", "New York, NY", "New York City"),
    ("Remote, New York, New York, US", "New York, NY", "New York City"),
    ("Remote, Washington, DC", "Washington, DC", "Washington"),
])
def test_remote_city_note_uses_current_posting_and_preserves_saved_scores(database, nationwide, label, place, city):
    demo.seed(database, now=NOW)
    policy = load_filter_policy(nationwide)
    with connect_db(database) as db:
        scores = db.execute("SELECT * FROM job_scores ORDER BY rowid").fetchall()
        db.execute("UPDATE jobs SET location=?, raw_text='Report on order trends.' WHERE id=1", (label,))
    listing = today.respond(database, policy, {"action": "list"}, now=NOW)
    card = next(p for p in listing["picks"] if p["id"] == 1)
    detail = today.respond(database, policy, {"action": "detail", "id": 1}, now=NOW)
    assert card["location"] == detail["location"] == f"Remote · {place}"
    assert detail["rules"]
    assert detail["gaps"] == [{"line": f"Listed as remote in {city}. Check whether you can live elsewhere."}]
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET raw_text='Work remotely anywhere in the United States.' WHERE id=1")
    assert not today.respond(database, policy, {"action": "detail", "id": 1}, now=NOW)["gaps"]
    with connect_db(database) as db:
        assert db.execute("SELECT * FROM job_scores ORDER BY rowid").fetchall() == scores


def test_scored_remote_city_reenters_selection_without_rescoring(database, nationwide):
    job = freehire_record(free_row("Cedar Ridge", location="Boston, MA", work_mode="remote")).job
    save_jobs(database, [job])
    save_job_score(database, 1, "fixture", score_for(job.company))
    with connect_db(database) as db:
        score = db.execute("SELECT * FROM job_scores").fetchone()
    pick, = select_daily(database, nationwide, set(), now=NOW).picks
    assert (pick.location, pick.work_mode, pick.fit, pick.work_alignment) == ("Remote · Boston, MA", "remote", 8, 8)
    with connect_db(database) as db:
        assert db.execute("SELECT * FROM job_scores").fetchall() == [score]


def test_cli_coverage_and_misses_follow_same_rule(database, nationwide, capsys):
    from jobagent.pipeline.misses import recent_misses

    rows = [free_row("Iris", location="Toronto, Canada; Omaha, NE", work_mode="hybrid"),
            free_row("Pine", location="Remote, Texas"), free_row("Elm", location="North Tower")]
    save_jobs(database, [freehire_record(r).job for r in rows])
    args = ["--data-dir", str(database.parent)]
    cfg = ["--config", str(nationwide)]
    assert main([*args, "filter", *cfg, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["eligible"] == 1
    assert report["rejected"] == {"outside_location": 1, "uncertain_location": 1}
    assert report["jobs"][0]["location"].startswith("Hybrid · Omaha, NE")
    assert main([*args, "show-job", "1", *cfg]) == 0
    assert "Hybrid · Omaha, NE" in capsys.readouterr().out
    assert main([*args, "coverage", *cfg]) == 0
    assert "1 outside · 1 uncertain" in capsys.readouterr().out
    for i in (1, 2, 3):
        save_job_score(database, i, "fixture", score_for("weak-fit"))
    misses = recent_misses(database, nationwide)
    assert "Hybrid · Omaha, NE" in misses
    assert "Pine" not in misses and "Elm" not in misses
