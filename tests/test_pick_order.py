"""Site 4p. All listings, scores, feeds and probes are local fixtures."""
from datetime import timedelta
import json

import pytest

from jobagent import today, tracking
from jobagent.db import connect_db
from jobagent.pipeline import availability, triage
from jobagent.pipeline.filters import load_filter_policy
from jobagent.pipeline.freshness import Inventory, _site, freshness
from jobagent.pipeline.markets import SEARCH_LOCATIONS
from jobagent.pipeline.misses import recent_misses
from jobagent.pipeline.selection import (
    delivery_picks, preferred_place, priority, save_delivery, select_daily, selection_pool, selection_rules,
)
from test_discovery_fallback import add_local, agent, tick
from test_nemotron import live, probabilities
from test_selection import NOW, add_score


@pytest.fixture
def config(sample_data, tmp_path):
    path = tmp_path / "order.yaml"
    path.write_text((sample_data.parent / "config.yaml").read_text())
    return path


def at(hours):
    return (NOW - timedelta(hours=hours)).isoformat()


def ids(selection):
    return [p.job_id for p in selection.picks]


def test_all_nine_levels_and_exact_cutoffs(database, config, add_score):
    # A lower probability within the higher level must still win.
    cases = [
        (.80, "Chicago, IL", 168), (.99, "Miami, FL", 1),
        (.80, "Boston, MA", 168.001), (.99, "Texas", None),
        (.50, "Remote, United States", 168), (.799, "United States", 1),
        (.50, "Boston, MA", None), (.79, "Miami, FL", 200),
        (.4999, "Seattle, WA", 1),
    ]
    for i, (match, place, hours) in reversed(list(enumerate(cases))):
        add_score(f"Data Analyst {i}", match=match, location=place, posted=at(hours) if hours else None)
    policy = load_filter_policy(config)
    with connect_db(database) as db:
        _, rows, _, _ = selection_pool(db, policy, selection_rules(config), NOW)
    assert [r["id"] for r in rows] == list(range(9, 0, -1))


@pytest.mark.parametrize("hours,points", [(24, 85), (24.001, 83), (72, 83), (72.001, 80), (168, 80)])
def test_elapsed_bonus(hours, points, config):
    policy = load_filter_policy(config)
    age = freshness(at(hours), "", "lever", NOW, policy.timezone)
    assert priority(.80, True, age, policy.order) == (1, -points)


@pytest.mark.parametrize("place,body,preferred", [
    ("Miami, FL; Seattle, WA", "", True), ("New York", "", False),
    ("California", "", False), ("United States", "Collaborate with remote teams.", False),
    ("Remote, United States", "", True), ("Miami, FL", "", False),
    ("Miami, FL; Remote, United States", "", True), ("Remote, CA", "", False),
])
def test_preferences_do_not_gate_eligibility(place, body, preferred, config):
    policy = load_filter_policy(config)
    assert policy.scope == "us" and policy.preferred_markets == SEARCH_LOCATIONS.keys()
    assert policy.location_status(place, body) in ("us_office", "us_remote")
    assert preferred_place(place, body, None, policy) is preferred


def test_validate_config_and_remove_pricing(config):
    cfg = json.loads(config.read_text())
    assert "pricing" not in config.read_text().lower()
    policy = load_filter_policy(config)
    assert policy.title_exclusions.matches("Corporate Development Pricing Analyst")
    assert not policy.title_exclusions.matches("Data Scientist, Pricing")
    for key, field, value in [("location", "preferred_markets", ["unknown"]),
                              ("selection", "order", {"minimum_match": True})]:
        broken = {**cfg, key: {**cfg[key], field: value}}
        config.write_text(json.dumps(broken))
        with pytest.raises(ValueError, match=field):
            load_filter_policy(config)


@pytest.mark.parametrize("minimum,expected", [(.50, [2, 1]), (0, [1, 2])])
def test_minimum_is_global_and_never_excludes(database, config, add_score, minimum, expected):
    cfg = json.loads(config.read_text())
    cfg["selection"]["order"]["minimum_match"] = minimum
    config.write_text(json.dumps(cfg))
    add_score("Data Analyst Spring", match=.49, location="Texas", posted=at(1))
    add_score("Data Analyst Summer", match=.50, location="Texas", posted=at(200))
    assert ids(select_daily(database, config, set(), now=NOW)) == expected


def test_confirmation_only_breaks_rounded_ties(database, config, add_score):
    add_score("Data Analyst Spring", match=.98, posted=at(72))
    add_score("Data Analyst Winter", match=.76, posted=at(1), company="Beeleave")
    add_score("Data Analyst Fall", match=.904, posted=at(1))
    add_score("Data Analyst Summer", match=.916, posted=at(30), company="Firrest")
    with connect_db(database) as db:
        for jid, host in [(2, "beeleave"), (4, "firrest")]:
            db.execute("UPDATE jobs SET url=? WHERE id=?", (f"https://{host}.example/jobs/{jid}", jid))
    assert ids(select_daily(database, config, set(), now=NOW)) == [1, 4, 3]
    with connect_db(database) as db:
        assert db.execute("SELECT status FROM company_checks WHERE job_id=4").fetchone() == ("confirmed",)
        db.execute("DELETE FROM job_scores WHERE job_id>2")
    assert ids(select_daily(database, config, set(), now=NOW)) == [1, 2]


@pytest.mark.parametrize("closed,expected", [(False, [1, 3, 4]), (True, [2, 3, 4])])
def test_company_limit_precedes_probes_and_backfills(database, config, add_score, monkeypatch, closed, expected):
    for i, name in enumerate(["Cedar Bee Inc.", "CEDAR BEE, L.L.C.", "Oak Song", "Ash Leaf"], 1):
        add_score(f"Data Analyst {i}", company=name, posted=at(i), match=1 - .01*i)
    calls = []

    def probe(url, title, stamp):
        calls.append(int(title[-1]))
        return availability.Availability("closed" if closed and title.endswith("1") else "active", "fixture", url)

    monkeypatch.setattr(availability, "probe", probe)
    assert ids(select_daily(database, config, set(), now=NOW)) == expected
    assert calls == ([1, 3, 4, 2] if closed else [1, 3, 4])


@pytest.mark.parametrize("urls", [
    ["boards.greenhouse.io/cedarbee/jobs/1", "job-boards.greenhouse.io/CedarBee/jobs/2", "boards.greenhouse.io/oaksong/jobs/3"],
    ["careers.cedarbee.example/jobs/1", "careers.cedarbee.example/jobs/2", "careers.oaksong.example/jobs/3"],
])
def test_identified_employer_aliases(database, config, add_score, urls):
    for i, url in enumerate(urls, 1):
        add_score(f"Data Analyst {i}", company="Cedar Bee" if i == 1 else f"Fictional {i}", match=.80 + .02*i)
        with connect_db(database) as db:
            db.execute("UPDATE jobs SET url=? WHERE id=?", ("https://" + url, i))
    assert ids(select_daily(database, config, set(), now=NOW)) == [3, 2]


def domain_jobs(database, add_score, host, companies):
    for i, company in enumerate(companies, 1):
        add_score(f"Data Analyst {i}", company=company, posted=at(2), match=1 - .02*i)
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET source='freehire', url=? || id", (f"https://{host}/listing/",))
        return Inventory(db)


@pytest.mark.parametrize("host,count", [
    ("recruiting.mistpay.example", 1), ("jobs.mistpay.example", 2), ("careers.mistpay.example", 5),
])
def test_vendor_and_customers_keep_separate_seats_and_dates(database, config, add_score, host, count):
    customers = ["Cedar Group", "Thorn Group", "Oak Song", "Stone Leaf", "Wind Kite"]
    inventory = domain_jobs(database, add_score, host, ["MistPay", *customers[:count]])
    assert not inventory.bulk
    assert len(set(inventory.employer.values())) == count + 1
    assert ids(select_daily(database, config, set(), now=NOW)) == [1, 2, 3][:count+1]


@pytest.mark.parametrize("label", ["Alumni", "Careers", "Jobs", "University"])
def test_generic_portal_label_cannot_own_domain(database, add_score, label):
    inventory = domain_jobs(database, add_score, f"www.{label.lower()}.example", [label, "Oak Song"])
    assert inventory.employer[1] != inventory.employer[2]


@pytest.mark.parametrize("host", ["jobs.adp.com", "careers.ultipro.com", "www.joinhandshake.com"])
def test_known_shared_hosts_supply_no_domain_evidence(host):
    assert _site(f"https://{host}/listing/123") is None


def test_shared_domain_evidence_spans_hosts(database, add_score):
    domain_jobs(database, add_score, "careers.mistpay.example", ["MistPay", "Thorn Field", "Oak Song"])
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET url='https://recruiting.mistpay.example/listing/3' WHERE id=3")
        assert len(set(Inventory(db).employer.values())) == 3


@pytest.mark.parametrize("host,other,same", [
    ("careers.cedarbee.example", "Thorn Field", True),
    ("recruiting.cedarbee.example", "Cedar Apiaries", True),
    ("recruiting.cedarbee.example", "Thorn Field", False),
    ("alumni.cedarbee.example", "Cedar Apiaries", False),
])
def test_subsidiary_needs_supporting_evidence(database, add_score, host, other, same):
    inventory = domain_jobs(database, add_score, host, ["Cedar Bee", other])
    assert (inventory.employer[1] == inventory.employer[2]) is same


def test_identified_tenant_survives_shared_domain(database, add_score):
    domain_jobs(database, add_score, "jobs.mistpay.example", ["MistPay", "Thorn Field", "Oak Song", "Wind Kite"])
    with connect_db(database) as db:
        db.executemany("INSERT INTO job_aliases(alias,job_id) VALUES (?,?)", [
            ("url:boards.greenhouse.io/mistpay/jobs/1", 1),
            ("url:job-boards.greenhouse.io/mistpay/jobs/2", 2),
        ])
        employers = Inventory(db).employer
    assert employers[1] == employers[2]
    assert len(set(employers.values())) == 3


def test_stretch_and_misses_use_main_order_and_delivery_guard(database, config, add_score):
    add_score("Data Analyst Spring", company="Rain Mist", match=.90)
    for i, name in enumerate(["Rain Mist Co", "Wind Kite", "Stone Leaf"], 2):
        add_score(f"Data Analyst {i}", company=name, fit=6, alignment=8, posted=at(i))
        assessment = dict(match={2: .49, 3: .32, 4: .43}[i], distributions={"fit": [0]*5 + [.6, .4, 0, 0, 0]})
        with connect_db(database) as db:
            db.execute("UPDATE job_scores SET assessment=? WHERE job_id=?", (json.dumps(assessment), i))
    chosen, _ = delivery_picks(database, config, now=NOW, live_at=NOW)
    assert ids(chosen) == [1] and [p.job_id for p in chosen.stretches] == [4]
    report = recent_misses(database, config, now=NOW)
    assert report.index("#2 ") < report.index("#4 ") < report.index("#3 ")
    assert save_delivery(database, chosen, NOW) == {"picks": 1, "stretches": 1}
    add_score("Data Analyst New", company="Stone Leaf", match=.99)
    assert ids(select_daily(database, config, set(), now=NOW)) == [1]


def test_replace_reservations_and_keep_delivered_rank(database, config, add_score):
    for i in range(3):
        add_score(f"Data Analyst {i}", match=.89 - .01*i, posted=at(i+1), company=f"Wind Tree {i}")
    first = select_daily(database, config, set(), now=NOW)
    assert ids(first) == [1, 2, 3]
    later = NOW + timedelta(minutes=10)
    add_score("Data Analyst Later", match=.98, posted=at(72))
    changed = select_daily(database, config, set(), now=later)
    assert [(p.rank, p.job_id) for p in changed.picks] == [(1, 4), (2, 1), (3, 2)]
    assert select_daily(database, config, set(), now=later) == changed
    with connect_db(database) as db:
        stamps = json.loads(db.execute("SELECT counts FROM runs WHERE kind='inference'").fetchone()[0])["reserved_at"]
        assert stamps == {"1": NOW.isoformat(), "2": NOW.isoformat(), "4": later.isoformat()}
        db.execute("UPDATE picks SET delivered_at=? WHERE rank=2", (later.isoformat(),))
    add_score("Data Analyst Same", match=1, posted=at(1), company="Wind Tree 0 LLC")
    add_score("Data Analyst Best", match=.99, posted=at(1))
    final = select_daily(database, config, set(), now=later)
    assert ids(final) == [6, 1, 4]
    with connect_db(database) as db:
        counts = json.loads(db.execute("SELECT counts FROM runs WHERE kind='inference'").fetchone()[0])
        assert counts["reserved_at"]["1"] == NOW.isoformat()
    assert save_delivery(database, final, later)["picks"] == 3
    cards = today.respond(database, load_filter_policy(config), {"action": "list"}, now=later)["picks"]
    assert [c["id"] for c in cards] == ids(final) and all(c["unconfirmed"] for c in cards)
    assert ids(select_daily(database, config, set(), now=later+timedelta(days=1))) == [5, 2, 3]


@pytest.mark.parametrize("count,stamp,source,bulk", [
    (4, at(2), "freehire", False), (5, at(2), "freehire", True),
    (5, "2026-12-09", "freehire", False), (5, "2026-12-09T00:00:00Z", "freehire", False),
    (5, at(2), "greenhouse", False),
])
def test_bulk_includes_filtered_rows_and_preserves_company_dates(database, config, add_score, count, stamp, source, bulk):
    for i in range(count):
        add_score(f"Data Analyst {i}", match=.90, company="Thorn Field", posted=stamp,
                  location="Seattle, WA" if not i else "Toronto, Canada")
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET source=?", (source,))
        statements = []
        db.set_trace_callback(statements.append)
        assert Inventory(db).bulk == (set(range(1, 6)) if bulk else set())
        assert len(statements) == 3
    chosen = select_daily(database, config, set(), now=NOW)
    assert ids(chosen) == [1] and ("unconfirmed" in chosen.picks[0].age_label) == bulk
    save_delivery(database, chosen, NOW)
    policy = load_filter_policy(config)
    card, = today.respond(database, policy, {"action": "list"}, now=NOW)["picks"]
    assert (card["age"] == "Posting date unconfirmed") == bulk
    job, = tracking.snapshot(database, NOW, policy.timezone)["jobs"]
    assert (job["age"] == "unknown") == bulk
    with connect_db(database) as db:
        assert db.execute("SELECT DISTINCT posted_at FROM jobs").fetchall() == [(stamp,)]


def test_sliding_two_minute_window_and_source_boundary(database, add_score):
    for i in range(7):
        add_score(f"Data Analyst {i}", company="Thorn Field", posted=(NOW-timedelta(seconds=30*i)).isoformat())
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET source='freehire' WHERE id>1")
        db.execute("UPDATE jobs SET posted_at=? WHERE id=7", ((NOW-timedelta(seconds=181)).isoformat(),))
        assert Inventory(db).bulk == {2, 3, 4, 5, 6}


def test_waiting_group_order_and_perfect_match_bound(database, live):
    for i, hours, place in [(1, 2, "Miami, FL"), (2, 202, "Boston, MA"), (3, 3, "Miami, FL"),
                            (4, 100, "Seattle, WA"), (5, 1, "Boston, MA"), (6, 71, "Chicago, IL")]:
        live.add(i, hours, location=place)
    live.answers[2] = probabilities(odds=.99)
    assert live.run().scored == 6
    assert [i for i, _, _ in live.items] == [5, 6, 4, 1, 3, 2]
    assert ids(select_daily(database, live.pipe.config, set(), now=live.at(2))) == [2, 5, 6]
    for i in (7, 8, 9):
        live.add(i)
        live.answers[i] = probabilities(odds=.97)
    live.add(10, location="Miami, FL")
    live.add(11, hours=200)
    assert live.run().scored == 3
    assert [i for i, _, _ in live.items[6:]] == [7, 8, 9]


def test_upgrade_and_interruption_protect_only_partial_batch(database, live):
    live.add(1)
    live.answers[1] = probabilities(odds=.93)
    live.run()
    for i in (2, 3):
        live.add(i)
        live.answers[i] = probabilities(odds=.99)
    with connect_db(database) as db:
        db.execute("""UPDATE runs SET counts=json_set(counts,'$.incomplete_tiers',json('[0,1,2]'))
                      WHERE kind='inference'""")
    assert live.run(limit=1).scored == 1
    assert ids(select_daily(database, live.pipe.config, set(), now=live.at(2))) == [1]
    assert live.run().scored == 1
    assert ids(select_daily(database, live.pipe.config, set(), now=live.at(2))) == [2, 3, 1]
    with connect_db(database) as db:
        counts = json.loads(db.execute("SELECT counts FROM runs WHERE kind='inference'").fetchone()[0])
        assert counts["scores"] == 3 and "incomplete_tiers" not in counts


def test_nightly_search_runs_with_three_today(agent, monkeypatch):
    pipe, events = agent
    for name in ("Wind", "Song", "Feather"):
        add_local(pipe, name, scored=True)
    monkeypatch.setattr("jobagent.scheduler.fetch_one_page", lambda *a: pytest.fail("optional page"))
    assert tick(pipe) and tick(pipe)
    assert events == ["primary"]


def test_second_looks_compete_without_a_head_start(database, config, add_score):
    from jobagent.release import release_undecided

    add_score("Data Analyst Spring", match=.91, posted=at(5))
    add_score("Data Analyst Summer", match=.92, posted=at(5))
    add_score("Data Analyst Fall", match=.98, posted=at(72))
    add_score("Data Analyst Winter", match=.81, posted=at(1))
    with connect_db(database) as db:
        db.executemany("INSERT INTO picks VALUES(?,'2026-12-08','da',?,NULL,5,'2026-12-08')", [(1, 1), (2, 2)])
    assert release_undecided(database, yes=True) == 2
    assert ids(select_daily(database, config, set(), now=NOW)) == [3, 2, 4]


def test_recruiter_tie_and_shared_board(database, config, add_score):
    for i, name in enumerate(["Juniper Bridge", "Beech Staffing", "Spruce Grove"], 1):
        add_score(f"Data Analyst {i}", match=.83, posted=at(i), company=name)
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET url='https://jobs.board.example/listing/' || id")
    assert ids(select_daily(database, config, set(), now=NOW)) == [2, 1, 3]


def test_bulk_blocks_unverified_and_moves_waiting_job_to_older_group(database, config, add_score, monkeypatch):
    for i in range(5):
        add_score(f"Data Analyst {i}", company="River Glen", posted=at(1), match=.93)
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET source='freehire'")
        db.execute("DELETE FROM job_scores WHERE job_id>1")
    queue = triage.scoring_queue(database, load_filter_policy(config), NOW)
    assert [c.job.id for c in queue[2]] == [2, 3, 4, 5]
    monkeypatch.setattr(availability, "probe", lambda url, *_: availability.Availability("unverified", "HTTP 403", url))
    assert not select_daily(database, config, set(), now=NOW).picks


def test_pre_upgrade_interrupted_group_resumes_without_losing_budget(database, live):
    live.add(1)
    live.add(2)
    assert live.run(limit=1).scored == 1
    with connect_db(database) as db:
        db.execute("""UPDATE runs SET counts=json_set(json_remove(counts,'$.incomplete_jobs'),
                      '$.incomplete_tiers',json('[0]')) WHERE kind='inference'""")
        db.execute("""INSERT INTO runs(kind,run_date,started_at,status) SELECT 'triage',?,datetime(scored_at,'-1 minute'),
                      'running' FROM job_scores""", (str(live.day),))
    assert not select_daily(database, live.pipe.config, set(), now=live.at(2)).picks
    assert live.run().scored == 1
    assert ids(select_daily(database, live.pipe.config, set(), now=live.at(2))) == [1, 2]
    with connect_db(database) as db:
        assert db.execute("SELECT json_extract(counts,'$.scores') FROM runs WHERE kind='inference'").fetchone() == (2,)


def test_all_cant_tell_stop_before_lower_totals(database, config, add_score, monkeypatch):
    for i in range(6):
        add_score(f"Data Analyst {i}", match=.99 - .02*i, posted=at(i+1))
    calls = []

    def probe(url, title, stamp):
        calls.append(title)
        return availability.Availability("unverified", "HTTP 429", url)

    monkeypatch.setattr(availability, "probe", probe)
    for _ in range(2):
        chosen, _ = delivery_picks(database, config, now=NOW, live_at=NOW)
        assert ids(chosen) == [1, 2, 3] and not any(p.outreach for p in chosen.picks)
    assert calls == [f"Data Analyst {i}" for i in range(3)]


def test_not_listed_reopens_employer_for_next_job(database, config, add_score, monkeypatch):
    from jobagent.pipeline import company_sites

    for i in (1, 2):
        add_score(f"Data Analyst {i}", company="Blue Forest", posted=at(i), match=.99 - .02*i)
    monkeypatch.setattr(company_sites, "lookup", lambda db, row, *args, **kw:
                        company_sites.MISSING if row["id"] == 1 else company_sites.UNKNOWN)
    assert ids(select_daily(database, config, set(), now=NOW)) == [2]
